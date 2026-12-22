import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, ConsentGrant, FamilyLink, Report, User
from app.routers.auth import require_roles
from app.services.report_extractor import extract_lab_report_json

router = APIRouter(prefix="/reports", tags=["reports"])

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "./uploads/reports"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
ALLOWED_MIME_TYPES = set(MIME_TO_EXT.keys())
MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB


class DraftReportCreate(BaseModel):
    patient_id: uuid.UUID
    file_url: str = Field(min_length=1)
    source_type: Literal["upload", "manual", "lab_sync"] = "upload"
    ai_raw_json: dict[str, Any] = Field(default_factory=dict)


class VerifyReportRequest(BaseModel):
    final_json: dict[str, Any]
    decision: Literal["verified", "rejected"] = "verified"
    notes: str | None = None


class ReportOut(BaseModel):
    id: uuid.UUID
    patient_id: uuid.UUID
    uploaded_by_user_id: uuid.UUID
    file_url: str
    source_type: str
    status: str
    ai_raw_json: dict[str, Any] | None = None
    final_json: dict[str, Any] | None = None
    verified_by_user_id: uuid.UUID | None = None
    verified_at: datetime | None = None
    created_at: datetime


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


def _to_out(report: Report) -> ReportOut:
    return ReportOut(
        id=report.id,
        patient_id=report.patient_id,
        uploaded_by_user_id=report.uploaded_by_user_id,
        file_url=report.file_url,
        source_type=report.source_type,
        status=report.status,
        ai_raw_json=report.ai_raw_json,
        final_json=report.final_json,
        verified_by_user_id=report.verified_by_user_id,
        verified_at=report.verified_at,
        created_at=report.created_at,
    )


def _flatten_numeric(data: dict[str, Any], prefix: str = "") -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in data.items():
        key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[key] = float(v)
        elif isinstance(v, dict):
            out.update(_flatten_numeric(v, key))
    return out


def _normalize_wbc_pair(
    base_val: float | None,
    target_val: float | None,
) -> tuple[float | None, float | None, bool]:
    if base_val is None or target_val is None:
        return base_val, target_val, False
    b, t = float(base_val), float(target_val)
    if b < 100 and t >= 1000:
        return b, round(t / 1000.0, 2), True
    if t < 100 and b >= 1000:
        return round(b / 1000.0, 2), t, True
    return b, t, False


@router.post("/upload", response_model=ReportOut, status_code=status.HTTP_201_CREATED)
async def upload_report_with_vision(
    patient_id: uuid.UUID = Form(...),
    file: UploadFile = File(...),
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> ReportOut:
    if not _can_access_patient(user, patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only JPEG, PNG, or WEBP images are allowed",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty")
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="File exceeds 10 MB limit",
        )

    ext = MIME_TO_EXT[content_type]
    stored_name = f"{uuid.uuid4()}{ext}"
    (UPLOAD_DIR / stored_name).write_bytes(content)

    try:
        extracted = extract_lab_report_json(content, content_type)
    except Exception as exc:
        extracted = {"extraction_error": str(exc)}

    report = Report(
        patient_id=patient_id,
        uploaded_by_user_id=user.id,
        file_url=f"/uploads/reports/{stored_name}",
        source_type="upload",
        status="draft_review",
        ai_raw_json=extracted,
    )
    db.add(report)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="report.uploaded_vision",
            target_type="report",
            target_id=str(report.id),
            metadata_json={
                "patient_id": str(patient_id),
                "file": stored_name,
                "model_used": extracted.get("_model_used"),
            },
        )
    )
    db.commit()
    db.refresh(report)
    return _to_out(report)


@router.post("/draft", response_model=ReportOut, status_code=status.HTTP_201_CREATED)
def create_draft_report(
    req: DraftReportCreate,
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> ReportOut:
    if not _can_access_patient(user, req.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    report = Report(
        patient_id=req.patient_id,
        uploaded_by_user_id=user.id,
        file_url=req.file_url.strip(),
        source_type=req.source_type,
        status="draft_review",
        ai_raw_json=req.ai_raw_json,
    )
    db.add(report)
    db.flush()

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="report.draft_created",
            target_type="report",
            target_id=str(report.id),
            metadata_json={
                "patient_id": str(req.patient_id),
                "source_type": req.source_type,
                "status": "draft_review",
            },
        )
    )
    db.commit()
    db.refresh(report)
    return _to_out(report)


@router.get("", response_model=list[ReportOut])
def list_reports(
    patient_id: uuid.UUID = Query(...),
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> list[ReportOut]:
    if not _can_access_patient(user, patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    rows = db.scalars(
        select(Report)
        .where(Report.patient_id == patient_id)
        .order_by(Report.created_at.desc())
    ).all()
    return [_to_out(r) for r in rows]


@router.get("/compare")
def compare_reports(
    patient_id: uuid.UUID = Query(...),
    base_report_id: uuid.UUID = Query(...),
    target_report_id: uuid.UUID = Query(...),
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not _can_access_patient(user, patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    base = db.get(Report, base_report_id)
    target = db.get(Report, target_report_id)
    if not base or not target or base.patient_id != patient_id or target.patient_id != patient_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or both reports not found for this patient",
        )

    base_data = base.final_json or base.ai_raw_json or {}
    target_data = target.final_json or target.ai_raw_json or {}

    base_nums = _flatten_numeric(base_data)
    target_nums = _flatten_numeric(target_data)
    all_keys = sorted(set(base_nums.keys()) | set(target_nums.keys()))

    deltas: dict[str, Any] = {}
    for key in all_keys:
        b_val = base_nums.get(key)
        t_val = target_nums.get(key)
        unit_normalized = False
        if key.endswith(".wbc") or key == "wbc":
            b_val, t_val, unit_normalized = _normalize_wbc_pair(b_val, t_val)

        entry: dict[str, Any] = {"base": b_val, "target": t_val}
        if unit_normalized:
            entry["unit_normalized"] = True
            entry["normalized_unit"] = "x10E3/uL"
        if b_val is not None and t_val is not None:
            diff = round(t_val - b_val, 4)
            pct = round((diff / b_val) * 100, 2) if b_val != 0 else None
            entry.update({"diff": diff, "pct_change": pct, "changed": diff != 0})
        else:
            entry.update({"changed": True})
        deltas[key] = entry

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="report.compared",
            target_type="report",
            target_id=str(target.id),
            metadata_json={
                "patient_id": str(patient_id),
                "base_report_id": str(base.id),
                "target_report_id": str(target.id),
            },
        )
    )
    db.commit()

    return {
        "patient_id": str(patient_id),
        "base_report": {"id": str(base.id), "status": base.status, "created_at": base.created_at},
        "target_report": {"id": str(target.id), "status": target.status, "created_at": target.created_at},
        "comparison": deltas,
    }


@router.get("/{report_id}", response_model=ReportOut)
def get_report(
    report_id: uuid.UUID,
    user: User = Depends(require_roles("patient", "doctor", "family")),
    db: Session = Depends(get_db),
) -> ReportOut:
    report = db.get(Report, report_id)
    if not report:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    if not _can_access_patient(user, report.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )
    return _to_out(report)


@router.post("/{report_id}/verify", response_model=ReportOut)
def verify_report(
    report_id: uuid.UUID,
    req: VerifyReportRequest,
    user: User = Depends(require_roles("patient", "doctor")),
    db: Session = Depends(get_db),
) -> ReportOut:
    report = db.get(Report, report_id)
    if not report:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    if not _can_access_patient(user, report.patient_id, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No approved consent or access",
        )

    report.final_json = req.final_json
    report.status = req.decision
    report.verified_by_user_id = user.id
    report.verified_at = datetime.now(timezone.utc).replace(tzinfo=None)

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action=f"report.{req.decision}",
            target_type="report",
            target_id=str(report.id),
            metadata_json={"notes": req.notes or "", "status": req.decision},
        )
    )
    db.commit()
    db.refresh(report)
    return _to_out(report)