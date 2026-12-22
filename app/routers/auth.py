import secrets
import uuid
from typing import Literal
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, DoctorProfile, PatientProfile, User
from app.security import create_access_token, decode_access_token, hash_password, verify_password
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditLog, EmailOTP, User
from app.services.email_otp import generate_otp_code, hash_otp, otp_expiry, send_otp_email
router = APIRouter(prefix="/auth", tags=["auth"])
bearer_scheme = HTTPBearer(auto_error=False)

RoleType = Literal["doctor", "patient", "family"]


class RegisterRequest(BaseModel):
    role: RoleType
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    phone: str | None = None
    # Optional minimal profile fields on signup
    full_name: str | None = None
    reg_number: str | None = None
    specialization: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    user_id: str
    doctor_code: str | None = None


def _generate_unique_doctor_code(db: Session) -> str:
    while True:
        code = f"DOC-{secrets.token_hex(3).upper()}"
        exists = db.scalar(select(DoctorProfile.user_id).where(DoctorProfile.doctor_code == code))
        if not exists:
            return code


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")

    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
    return user


def require_roles(*allowed_roles: RoleType):
    def _checker(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed_roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient role permissions")
        return user

    return _checker


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def register(req: RegisterRequest, db: Session = Depends(get_db)) -> TokenResponse:
    existing = db.scalar(select(User).where(User.email == req.email.lower()))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    user = User(
        role=req.role,
        email=req.email.lower(),
        phone=req.phone,
        password_hash=hash_password(req.password),
        is_verified=False,
        is_active=True,
    )
    db.add(user)
    db.flush()  # user.id generate karne ke liye

    doctor_code: str | None = None
    if req.role == "doctor":
        doctor_code = _generate_unique_doctor_code(db)
        db.add(
            DoctorProfile(
                user_id=user.id,
                full_name=req.full_name or req.email.split("@")[0],
                doctor_code=doctor_code,
                reg_number=req.reg_number or "PENDING-KYC",
                specialization=req.specialization or "General Physician",
            )
        )
    elif req.role == "patient":
        db.add(
            PatientProfile(
                user_id=user.id,
                first_name=req.first_name or req.email.split("@")[0],
                last_name=req.last_name or "",
            )
        )

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="auth.register",
            target_type="user",
            target_id=str(user.id),
            metadata_json={"role": req.role},
        )
    )
    db.commit()
    db.refresh(user)

    token = create_access_token(user.id, user.role)
    return TokenResponse(
        access_token=token,
        role=user.role,
        user_id=str(user.id),
        doctor_code=doctor_code,
    )


@router.post("/login", response_model=TokenResponse)
def login(req: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    user = db.scalar(select(User).where(User.email == req.email.lower()))
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account disabled")

    doctor_code: str | None = None
    if user.role == "doctor":
        doc = db.get(DoctorProfile, user.id)
        doctor_code = doc.doctor_code if doc else None

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="auth.login",
            target_type="user",
            target_id=str(user.id),
            metadata_json={"role": user.role},
        )
    )
    db.commit()

    token = create_access_token(user.id, user.role)
    return TokenResponse(
        access_token=token,
        role=user.role,
        user_id=str(user.id),
        doctor_code=doctor_code,
    )


@router.get("/me")
def me(user: User = Depends(get_current_user)) -> dict[str, str]:
    return {
        "user_id": str(user.id),
        "role": user.role,
        "email": user.email or "",
    }
    
class VerifyOTPRequest(BaseModel):
    email: EmailStr
    otp: str = Field(min_length=6, max_length=6)


class ResendOTPRequest(BaseModel):
    email: EmailStr


def _issue_and_send_otp(user: User, db: Session) -> None:
    if not user.email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email required for OTP")

    code = generate_otp_code()
    record = EmailOTP(
        user_id=user.id,
        code_hash=hash_otp(user.email, code),
        expires_at=otp_expiry(10),
    )
    db.add(record)
    db.flush()

    send_otp_email(to_email=user.email, code=code, role=user.role)


@router.post("/verify-otp", status_code=status.HTTP_200_OK)
def verify_email_otp(req: VerifyOTPRequest, db: Session = Depends(get_db)) -> dict:
    email_norm = req.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email_norm))
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if user.is_verified:
        return {"message": "Email already verified", "is_verified": True}

    now = datetime.utcnow()
    otp_row = db.scalar(
        select(EmailOTP)
        .where(
            EmailOTP.user_id == user.id,
            EmailOTP.consumed_at.is_(None),
            EmailOTP.expires_at >= now,
        )
        .order_by(EmailOTP.created_at.desc())
    )
    if not otp_row:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OTP expired or invalid")

    if otp_row.attempts >= 5:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many OTP attempts")

    if hash_otp(email_norm, req.otp) != otp_row.code_hash:
        otp_row.attempts += 1
        db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OTP")

    otp_row.consumed_at = now
    user.is_verified = True

    db.add(
        AuditLog(
            actor_user_id=user.id,
            action="auth.email_otp_verified",
            target_type="user",
            target_id=str(user.id),
            metadata_json={"email": email_norm, "role": user.role},
        )
    )
    db.commit()
    return {"message": "Email verified successfully", "is_verified": True}


@router.post("/resend-otp", status_code=status.HTTP_200_OK)
def resend_email_otp(req: ResendOTPRequest, db: Session = Depends(get_db)) -> dict:
    email_norm = req.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email_norm))
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.is_verified:
        return {"message": "Email already verified", "is_verified": True}

    _issue_and_send_otp(user, db)
    db.commit()
    return {"message": "OTP sent to email"}