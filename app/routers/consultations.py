import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, ConsentGrant, Consultation, DoctorAvailability, User
from app.routers.auth import require_roles

router = APIRouter(prefix="/consultations", tags=["consultations"])


class AvailabilityCreate(BaseModel):
    avail_date: date
    max_consultations: int = Field(default=20, ge=1, le=200)
    is_open: bool = True


class AvailabilityOut(BaseModel):
    id: uuid.UUID
    doctor_id: uuid.UUID
    avail_date: date
    max_consultations: int
    booked_count: int
    is_open: bool


class ConsultationBook(BaseModel):
    doctor_id: uuid.UUID
    patient_id: uuid.UUID
    consult_date: date


class ConsultationStatusUpdate(BaseModel):
    status: Literal["booked", "completed", "cancelled"]
    payment_status: Literal["pending", "paid", "failed"] | None = None
    razorpay_order_id: str | None = Field(default=None, max_length=100)
    razorpay_payment_id: str | None = Field(default=None, max_length=100)


class ConsultationOut(BaseModel):
    id: uuid.UUID
    doctor_id: uuid.UUID
    patient_id: uuid.UUID
    consult_date: date
    status: str
    razorpay_order_id: str | None = None
    razorpay_payment_id: str | None = None
    payment_status: str


class DoctorAppointmentsSummaryOut(BaseModel):
    total_appointments: int
    active_appointments: int
    paid_appointments: int
    upcoming_appointments: int
    completed_appointments: int
    cancelled_appointments: int


def _has_approved_consent(doctor_id: uuid.UUID, patient_id: uuid.UUID, db: Session) -> bool:
    grant = db.scalar(
        select(ConsentGrant).where(
            ConsentGrant.doctor_id == doctor_id,
            ConsentGrant.patient_id == patient_id,
            ConsentGrant.status == "approved",
        )
    )
    return grant is not None


@router.post("/availability", response_model=AvailabilityOut, status_code=status.HTTP_201_CREATED)
def upsert_availability(
    req: AvailabilityCreate,
    user: User = Depends(require_roles("doctor")),
    db: Session = Depends(get_db),
) -> AvailabilityOut:
    slot = db.scalar(
        select(DoctorAvailability).where(
            DoctorAvailability.doctor_id == user.id,
            DoctorAvailability.avail_date == req.avail_date,
        )
    )
    if slot:
        slot.max_consultations = req.max_consultations
        slot.is_open = req.is_open
        action = "consultation.availability_updated"
    else:
        slot = DoctorAvailability(
            doctor_id=user.id,
            avail_date=req.avail_date,
            max_consultations=req.max_consultations,
            booked_count=0,
            is_open=req.is_open,
        )
        db.add(slot)
        db.flush()
        action = "consultation.availability_created"

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action=action,
            target_type="doctor_availability",
            target_id=str(slot.id),
            metadata_json={
                "avail_date": str(req.avail_date),
                "max_consultations": req.max_consultations,
                "is_open": req.is_open,
            },
        )
    )
    db.commit()
    db.refresh(slot)
    return AvailabilityOut(
        id=slot.id,
        doctor_id=slot.doctor_id,
        avail_date=slot.avail_date,
        max_consultations=slot.max_consultations,
        booked_count=slot.booked_count,
        is_open=slot.is_open,
    )


@router.get("/availability", response_model=list[AvailabilityOut])
def list_availability(
    doctor_id: uuid.UUID = Query(...),
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> list[AvailabilityOut]:
    rows = db.scalars(
        select(DoctorAvailability)
        .where(DoctorAvailability.doctor_id == doctor_id)
        .order_by(DoctorAvailability.avail_date.asc())
    ).all()
    return [
        AvailabilityOut(
            id=r.id,
            doctor_id=r.doctor_id,
            avail_date=r.avail_date,
            max_consultations=r.max_consultations,
            booked_count=r.booked_count,
            is_open=r.is_open,
        )
        for r in rows
    ]


@router.post("/book", response_model=ConsultationOut, status_code=status.HTTP_201_CREATED)
def book_consultation(
    req: ConsultationBook,
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> ConsultationOut:
    if user.role == "patient" and user.id != req.patient_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Patient can only book for self")
    if user.role == "doctor" and user.id != req.doctor_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Doctor mismatch")

    if not _has_approved_consent(req.doctor_id, req.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Approved doctor-patient consent is required",
        )

    slot = db.scalar(
        select(DoctorAvailability)
        .where(
            DoctorAvailability.doctor_id == req.doctor_id,
            DoctorAvailability.avail_date == req.consult_date,
        )
        .with_for_update()
    )
    if not slot or not slot.is_open:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Doctor is not open on this date")
    if slot.booked_count >= slot.max_consultations:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Consultation capacity reached")

    slot.booked_count += 1

    consultation = Consultation(
        doctor_id=req.doctor_id,
        patient_id=req.patient_id,
        consult_date=req.consult_date,
        status="booked",
        payment_status="pending",
    )
    db.add(consultation)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="consultation.booked",
            target_type="consultation",
            target_id=str(consultation.id),
            metadata_json={
                "doctor_id": str(req.doctor_id),
                "patient_id": str(req.patient_id),
                "consult_date": str(req.consult_date),
            },
        )
    )
    db.commit()
    db.refresh(consultation)
    return ConsultationOut(
        id=consultation.id,
        doctor_id=consultation.doctor_id,
        patient_id=consultation.patient_id,
        consult_date=consultation.consult_date,
        status=consultation.status,
        razorpay_order_id=consultation.razorpay_order_id,
        razorpay_payment_id=consultation.razorpay_payment_id,
        payment_status=consultation.payment_status,
    )


@router.get("", response_model=list[ConsultationOut])
def list_consultations(
    patient_id: uuid.UUID | None = Query(default=None),
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> list[ConsultationOut]:
    if user.role == "patient":
        stmt = select(Consultation).where(Consultation.patient_id == user.id)
    else:
        stmt = select(Consultation).where(Consultation.doctor_id == user.id)
        if patient_id is not None:
            if not _has_approved_consent(user.id, patient_id, db):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No approved consent")
            stmt = stmt.where(Consultation.patient_id == patient_id)

    rows = db.scalars(stmt.order_by(Consultation.consult_date.desc())).all()
    return [
        ConsultationOut(
            id=r.id,
            doctor_id=r.doctor_id,
            patient_id=r.patient_id,
            consult_date=r.consult_date,
            status=r.status,
            razorpay_order_id=r.razorpay_order_id,
            razorpay_payment_id=r.razorpay_payment_id,
            payment_status=r.payment_status,
        )
        for r in rows
    ]


@router.get("/doctor/summary", response_model=DoctorAppointmentsSummaryOut)
def get_doctor_appointments_summary(
    user: User = Depends(require_roles("doctor")),
    db: Session = Depends(get_db),
) -> DoctorAppointmentsSummaryOut:
    today = date.today()

    total_count = db.scalar(
        select(func.count(Consultation.id)).where(Consultation.doctor_id == user.id)
    ) or 0

    active_count = db.scalar(
        select(func.count(Consultation.id)).where(
            Consultation.doctor_id == user.id,
            Consultation.status == "booked",
        )
    ) or 0

    paid_count = db.scalar(
        select(func.count(Consultation.id)).where(
            Consultation.doctor_id == user.id,
            Consultation.payment_status == "paid",
        )
    ) or 0

    upcoming_count = db.scalar(
        select(func.count(Consultation.id)).where(
            Consultation.doctor_id == user.id,
            Consultation.status == "booked",
            Consultation.consult_date >= today,
        )
    ) or 0

    completed_count = db.scalar(
        select(func.count(Consultation.id)).where(
            Consultation.doctor_id == user.id,
            Consultation.status == "completed",
        )
    ) or 0

    cancelled_count = db.scalar(
        select(func.count(Consultation.id)).where(
            Consultation.doctor_id == user.id,
            Consultation.status == "cancelled",
        )
    ) or 0

    return DoctorAppointmentsSummaryOut(
        total_appointments=total_count,
        active_appointments=active_count,
        paid_appointments=paid_count,
        upcoming_appointments=upcoming_count,
        completed_appointments=completed_count,
        cancelled_appointments=cancelled_count,
    )


@router.patch("/{consultation_id}/status", response_model=ConsultationOut)
def update_consultation_status(
    consultation_id: uuid.UUID,
    req: ConsultationStatusUpdate,
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> ConsultationOut:
    c = db.get(Consultation, consultation_id)
    if not c:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consultation not found")
    if user.id not in (c.doctor_id, c.patient_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    prev_status = c.status
    c.status = req.status
    if req.payment_status is not None:
        c.payment_status = req.payment_status
    if req.razorpay_order_id is not None:
        c.razorpay_order_id = req.razorpay_order_id
    if req.razorpay_payment_id is not None:
        c.razorpay_payment_id = req.razorpay_payment_id

    if prev_status != "cancelled" and req.status == "cancelled":
        slot = db.scalar(
            select(DoctorAvailability)
            .where(
                DoctorAvailability.doctor_id == c.doctor_id,
                DoctorAvailability.avail_date == c.consult_date,
            )
            .with_for_update()
        )
        if slot and slot.booked_count > 0:
            slot.booked_count -= 1

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action=f"consultation.{req.status}",
            target_type="consultation",
            target_id=str(c.id),
            metadata_json={"status": req.status, "payment_status": c.payment_status},
        )
    )
    db.commit()
    db.refresh(c)
    return ConsultationOut(
        id=c.id,
        doctor_id=c.doctor_id,
        patient_id=c.patient_id,
        consult_date=c.consult_date,
        status=c.status,
        razorpay_order_id=c.razorpay_order_id,
        razorpay_payment_id=c.razorpay_payment_id,
        payment_status=c.payment_status,
    )