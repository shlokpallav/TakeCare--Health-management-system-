import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, ConsentGrant, FamilyLink, Reminder, Report, User
from app.routers.auth import require_roles

router = APIRouter(prefix="/reminders", tags=["reminders"])


class ReminderCreate(BaseModel):
    patient_id: uuid.UUID
    source_report_id: uuid.UUID | None = None
    reminder_type: Literal["medicine", "appointment"] = "medicine"
    title: str = Field(min_length=1, max_length=160)
    schedule_time: str = Field(min_length=1, max_length=32)  # e.g. "08:00,21:00"
    start_date: date
    end_date: date | None = None


class ReminderToggle(BaseModel):
    is_active: bool


class ReminderOut(BaseModel):
    id: uuid.UUID
    patient_id: uuid.UUID
    source_report_id: uuid.UUID | None = None
    reminder_type: str
    title: str
    schedule_time: str
    start_date: date
    end_date: date | None = None
    is_active: bool


def _can_access_patient(user: User, patient_id: uuid.UUID, db: Session) -> bool:
    if user.role == "patient":
        return user.id == patient_id
    if user.role == "doctor":
        grant = db.scalar(
            select(ConsentGrant).where(
                ConsentGrant.doctor_id == user.id,
                ConsentGrant.patient_id == patient_id,
                ConsentGrant.status == "approved",
            )
        )
        return grant is not None
    if user.role == "family":
        link = db.scalar(
            select(FamilyLink).where(
                FamilyLink.family_user_id == user.id,
                FamilyLink.patient_id == patient_id,
                FamilyLink.status == "approved",
            )
        )
        return link is not None
    return False


def _to_out(r: Reminder) -> ReminderOut:
    return ReminderOut(
        id=r.id,
        patient_id=r.patient_id,
        source_report_id=r.source_report_id,
        reminder_type=r.reminder_type,
        title=r.title,
        schedule_time=r.schedule_time,
        start_date=r.start_date,
        end_date=r.end_date,
        is_active=r.is_active,
    )


@router.post("", response_model=ReminderOut, status_code=status.HTTP_201_CREATED)
def create_reminder(
    req: ReminderCreate,
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> ReminderOut:
    if not _can_access_patient(user, req.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    if req.source_report_id is not None:
        report = db.get(Report, req.source_report_id)
        if not report or report.patient_id != req.patient_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Source report not found for this patient",
            )

    if req.end_date is not None and req.end_date < req.start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end_date cannot be earlier than start_date",
        )

    reminder = Reminder(
        patient_id=req.patient_id,
        source_report_id=req.source_report_id,
        reminder_type=req.reminder_type,
        title=req.title.strip(),
        schedule_time=req.schedule_time.strip(),
        start_date=req.start_date,
        end_date=req.end_date,
        is_active=True,
    )
    db.add(reminder)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="reminder.created",
            target_type="reminder",
            target_id=str(reminder.id),
            metadata_json={
                "patient_id": str(req.patient_id),
                "reminder_type": req.reminder_type,
                "source_report_id": str(req.source_report_id) if req.source_report_id else None,
            },
        )
    )
    db.commit()
    db.refresh(reminder)
    return _to_out(reminder)


@router.get("", response_model=list[ReminderOut])
def list_reminders(
    patient_id: uuid.UUID = Query(...),
    active_only: bool = Query(default=False),
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> list[ReminderOut]:
    if not _can_access_patient(user, patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    stmt = select(Reminder).where(Reminder.patient_id == patient_id)
    if active_only:
        stmt = stmt.where(Reminder.is_active.is_(True))
    rows = db.scalars(stmt.order_by(Reminder.start_date.desc())).all()
    return [_to_out(r) for r in rows]


@router.patch("/{reminder_id}/toggle", response_model=ReminderOut)
def toggle_reminder(
    reminder_id: uuid.UUID,
    req: ReminderToggle,
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> ReminderOut:
    reminder = db.get(Reminder, reminder_id)
    if not reminder:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found")
    if not _can_access_patient(user, reminder.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    reminder.is_active = req.is_active
    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="reminder.toggled",
            target_type="reminder",
            target_id=str(reminder.id),
            metadata_json={"is_active": req.is_active},
        )
    )
    db.commit()
    db.refresh(reminder)
    return _to_out(reminder)