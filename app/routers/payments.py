import json
import os
import uuid
from decimal import Decimal, ROUND_HALF_UP

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, Consultation, DoctorPayout, Payment, User, WebhookEvent
from app.routers.auth import require_roles
from app.services.razorpay_service import (
    create_razorpay_order,
    verify_checkout_signature,
    verify_webhook_signature,
)

try:
    from app.models import DoctorProfile  # type: ignore
except ImportError:  # pragma: no cover
    DoctorProfile = None  # type: ignore

router = APIRouter(prefix="/payments/razorpay", tags=["payments"])


class CreateOrderRequest(BaseModel):
    consultation_id: uuid.UUID
    amount_paise: int | None = None  # Optional fallback only if DB fee is absent


class VerifyPaymentRequest(BaseModel):
    consultation_id: uuid.UUID
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def _resolve_amount_paise(db: Session, consultation: Consultation, fallback_paise: int | None) -> int:
    # 1. Check DoctorProfile fee columns if present
    if DoctorProfile is not None:
        profile = db.scalar(
            select(DoctorProfile).where(DoctorProfile.user_id == consultation.doctor_id)
        )
        if profile is not None:
            for attr in ("consultation_fee_paise", "fee_paise"):
                val = getattr(profile, attr, None)
                if val is not None and int(val) >= 100:
                    return int(val)
            for attr in ("consultation_fee_inr", "consultation_fee", "fee_inr", "fee"):
                val = getattr(profile, attr, None)
                if val is not None:
                    paise = int((Decimal(str(val)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                    if paise >= 100:
                        return paise

    # 2. Check Consultation fee columns if present
    for attr in ("fee_paise", "amount_paise"):
        val = getattr(consultation, attr, None)
        if val is not None and int(val) >= 100:
            return int(val)
    for attr in ("fee_inr", "consultation_fee"):
        val = getattr(consultation, attr, None)
        if val is not None:
            paise = int((Decimal(str(val)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if paise >= 100:
                return paise

    # 3. Fallback (dev/unconfigured profile)
    if fallback_paise is not None and fallback_paise >= 100:
        return int(fallback_paise)

    return 50000


def _compute_split(amount_paise: int) -> tuple[int, int]:
    fee_pct = int(os.getenv("PLATFORM_FEE_PERCENT", "10"))
    fee_pct = max(0, min(fee_pct, 100))
    platform_fee = (amount_paise * fee_pct) // 100
    net_doctor = amount_paise - platform_fee
    return platform_fee, net_doctor


def _mark_payment_paid(db: Session, consultation: Consultation, payment: Payment, rzp_payment_id: str) -> None:
    if payment.status == "captured" and consultation.payment_status == "paid":
        return

    payment.status = "captured"
    payment.razorpay_payment_id = rzp_payment_id

    consultation.payment_status = "paid"
    consultation.status = "booked"
    consultation.razorpay_payment_id = rzp_payment_id

    platform_fee, net_doctor = _compute_split(payment.amount_paise)

    existing_payout = db.scalar(select(DoctorPayout).where(DoctorPayout.payment_id == payment.id))
    if not existing_payout:
        db.add(
            DoctorPayout(
                payment_id=payment.id,
                doctor_id=payment.doctor_id,
                gross_paise=payment.amount_paise,
                platform_fee_paise=platform_fee,
                net_paise=net_doctor,
                status="pending_settlement",
            )
        )

    db.add(
        AuditLog(
            actor_user_id=consultation.patient_id,
            action="payment.captured",
            target_type="consultation",
            target_id=str(consultation.id),
            metadata_json={
                "razorpay_order_id": payment.razorpay_order_id,
                "razorpay_payment_id": rzp_payment_id,
                "amount_paise": payment.amount_paise,
                "platform_fee_paise": platform_fee,
                "doctor_net_paise": net_doctor,
            },
        )
    )


@router.post("/order")
def create_order(
    req: CreateOrderRequest,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
) -> dict:
    consultation = db.get(Consultation, req.consultation_id)
    if not consultation or consultation.patient_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consultation not found")

    if consultation.payment_status == "paid":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Consultation is already paid")

    amount_paise = _resolve_amount_paise(db, consultation, req.amount_paise)
    if amount_paise < 100:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid amount")

    order = create_razorpay_order(
        amount_paise=amount_paise,
        receipt=f"tc_{str(consultation.id).replace('-', '')[:24]}",
        notes={
            "consultation_id": str(consultation.id),
            "patient_id": str(consultation.patient_id),
            "doctor_id": str(consultation.doctor_id),
        },
    )

    payment = db.scalar(select(Payment).where(Payment.consultation_id == consultation.id))
    if not payment:
        payment = Payment(
            consultation_id=consultation.id,
            patient_id=consultation.patient_id,
            doctor_id=consultation.doctor_id,
            razorpay_order_id=order["id"],
            amount_paise=amount_paise,
            status="created",
        )
        db.add(payment)
    else:
        payment.razorpay_order_id = order["id"]
        payment.amount_paise = amount_paise
        payment.status = "created"

    consultation.razorpay_order_id = order["id"]
    consultation.payment_status = "pending"
    db.commit()

    platform_fee, net_doctor = _compute_split(amount_paise)
    return {
        "order_id": order["id"],
        "amount_paise": amount_paise,
        "platform_fee_paise": platform_fee,
        "doctor_net_paise": net_doctor,
        "currency": "INR",
        "key_id": os.getenv("RAZORPAY_KEY_ID", ""),
        "consultation_id": str(consultation.id),
    }


@router.post("/verify")
def verify_payment(
    req: VerifyPaymentRequest,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
) -> dict:
    consultation = db.get(Consultation, req.consultation_id)
    if not consultation or consultation.patient_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consultation not found")

    if not verify_checkout_signature(
        req.razorpay_order_id,
        req.razorpay_payment_id,
        req.razorpay_signature,
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Razorpay signature")

    payment = db.scalar(
        select(Payment).where(
            Payment.razorpay_order_id == req.razorpay_order_id,
            Payment.consultation_id == consultation.id,
        )
    )
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment order not found")

    _mark_payment_paid(db, consultation, payment, req.razorpay_payment_id)
    db.commit()

    return {
        "verified": True,
        "consultation_id": str(consultation.id),
        "status": consultation.status,
        "payment_status": consultation.payment_status,
        "razorpay_payment_id": req.razorpay_payment_id,
    }


@router.post("/webhook")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
    x_razorpay_event_id: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict:
    raw_body = await request.body()
    if not verify_webhook_signature(raw_body, x_razorpay_signature or ""):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook signature")

    payload = json.loads(raw_body.decode("utf-8"))
    event_type = payload.get("event", "")
    event_id = (
        x_razorpay_event_id
        or payload.get("payload", {}).get("payment", {}).get("entity", {}).get("id", "")
    )

    if event_id:
        seen = db.scalar(
            select(WebhookEvent).where(
                WebhookEvent.provider == "razorpay",
                WebhookEvent.event_id == event_id,
            )
        )
        if seen:
            return {"status": "duplicate_ignored"}
        db.add(WebhookEvent(provider="razorpay", event_id=event_id, event_type=event_type))

    if event_type in ("payment.captured", "order.paid"):
        entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        order_id = entity.get("order_id")
        payment_id = entity.get("id")
        if order_id and payment_id:
            payment = db.scalar(select(Payment).where(Payment.razorpay_order_id == order_id))
            if payment:
                consultation = db.get(Consultation, payment.consultation_id)
                if consultation:
                    _mark_payment_paid(db, consultation, payment, payment_id)

    db.commit()
    return {"status": "ok"}