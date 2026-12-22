import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, ConsentGrant, DoctorProfile, User
from app.routers.auth import get_current_user, require_roles

router = APIRouter(prefix="/consent", tags=["consent"])


class LinkRequest(BaseModel):
    doctor_code: str


class ConsentDecisionRequest(BaseModel):
    grant_id: uuid.UUID
    decision: Literal["approved", "revoked"]


class ContactToggleRequest(BaseModel):
    allow_patient_call: bool
    allow_patient_message: bool


class ConsentGrantOut(BaseModel):
    id: uuid.UUID
    doctor_id: uuid.UUID
    doctor_code: str
    patient_id: uuid.UUID
    status: str
    otp_verified_at: datetime | None = None


@router.post("/request-link", response_model=ConsentGrantOut, status_code=status.HTTP_201_CREATED)
def request_doctor_link(
    req: LinkRequest,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
) -> ConsentGrantOut:
    code = req.doctor_code.strip().upper()
    doctor_profile = db.scalar(select(DoctorProfile).where(DoctorProfile.doctor_code == code))
    if not doctor_profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Doctor code not found")

    existing = db.scalar(
        select(ConsentGrant).where(
            ConsentGrant.doctor_id == doctor_profile.user_id,
            ConsentGrant.patient_id == user.id,
        )
    )
    if existing:
        existing.status = "pending"
        grant = existing
    else:
        grant = ConsentGrant(
            doctor_id=doctor_profile.user_id,
            patient_id=user.id,
            status="pending",
        )
        db.add(grant)

    db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="consent.request_link",
            target_type="consent_grant",
            target_id=str(grant.id),
            metadata_json={"doctor_code": code},
        )
    )
    db.commit()
    db.refresh(grant)

    return ConsentGrantOut(
        id=grant.id,
        doctor_id=grant.doctor_id,
        doctor_code=doctor_profile.doctor_code,
        patient_id=grant.patient_id,
        status=grant.status,
        otp_verified_at=grant.otp_verified_at,
    )


@router.post("/decide", response_model=ConsentGrantOut)
def decide_consent(
    req: ConsentDecisionRequest,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
) -> ConsentGrantOut:
    grant = db.get(ConsentGrant, req.grant_id)
    if not grant or grant.patient_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Consent grant not found")

    grant.status = req.decision
    if req.decision == "approved":
        grant.otp_verified_at = datetime.now(timezone.utc).replace(tzinfo=None)

    doctor_profile = db.get(DoctorProfile, grant.doctor_id)
    db.add(
        AuditLog(
            actor_user_id=user.id,
            action=f"consent.{req.decision}",
            target_type="consent_grant",
            target_id=str(grant.id),
            metadata_json={"doctor_id": str(grant.doctor_id)},
        )
    )
    db.commit()
    db.refresh(grant)

    return ConsentGrantOut(
        id=grant.id,
        doctor_id=grant.doctor_id,
        doctor_code=doctor_profile.doctor_code if doctor_profile else "",
        patient_id=grant.patient_id,
        status=grant.status,
        otp_verified_at=grant.otp_verified_at,
    )


@router.put("/doctor/contact-toggles")
def update_contact_toggles(
    req: ContactToggleRequest,
    user: User = Depends(require_roles("doctor")),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    profile = db.get(DoctorProfile, user.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Doctor profile not found")

    profile.allow_patient_call = req.allow_patient_call
    profile.allow_patient_message = req.allow_patient_message

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="doctor.contact_toggles_updated",
            target_type="doctor_profile",
            target_id=str(user.id),
            metadata_json={
                "allow_patient_call": req.allow_patient_call,
                "allow_patient_message": req.allow_patient_message,
            },
        )
    )
    db.commit()
    return {
        "allow_patient_call": profile.allow_patient_call,
        "allow_patient_message": profile.allow_patient_message,
    }


@router.get("/doctor/{doctor_id}/contact")
def get_doctor_contact(
    doctor_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    grant = db.scalar(
        select(ConsentGrant).where(
            ConsentGrant.doctor_id == doctor_id,
            ConsentGrant.patient_id == user.id,
            ConsentGrant.status == "approved",
        )
    )
    if not grant:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Approved consent required")

    doctor_user = db.get(User, doctor_id)
    profile = db.get(DoctorProfile, doctor_id)
    if not doctor_user or not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Doctor not found")

    phone_unlocked = profile.allow_patient_call or profile.allow_patient_message
    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="consent.contact_checked",
            target_type="doctor_profile",
            target_id=str(doctor_id),
            metadata_json={"unlocked": phone_unlocked},
        )
    )
    db.commit()

    return {
        "doctor_id": str(doctor_id),
        "allow_patient_call": profile.allow_patient_call,
        "allow_patient_message": profile.allow_patient_message,
        "phone": doctor_user.phone if phone_unlocked else None,
    }