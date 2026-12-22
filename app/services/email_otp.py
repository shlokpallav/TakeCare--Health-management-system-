import hashlib
import os
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage


def generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(email: str, code: str) -> str:
    secret = os.getenv("OTP_SECRET", os.getenv("JWT_SECRET", "takecare-otp-secret"))
    payload = f"{email.strip().lower()}:{code}:{secret}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def otp_expiry(minutes: int = 10) -> datetime:
    ttl = int(os.getenv("EMAIL_OTP_EXPIRE_MINUTES", str(minutes)))
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=ttl)


def send_otp_email(to_email: str, code: str, role: str) -> None:
    host = os.getenv("SMTP_HOST")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    sender = os.getenv("SMTP_FROM", user or "noreply@takecare.local")
    use_tls = os.getenv("SMTP_USE_TLS", "true").lower() == "true"

    msg = EmailMessage()
    msg["Subject"] = "Your TakeCare Email Verification OTP"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(
        f"Hello ({role}),\n\n"
        f"Your TakeCare verification OTP is: {code}\n"
        f"It expires in {os.getenv('EMAIL_OTP_EXPIRE_MINUTES', '10')} minutes.\n\n"
        f"If you did not request this, ignore this email."
    )

    if not host:
        print(f"[DEV SMTP OTP] role={role} to={to_email} otp={code}")
        return

    with smtplib.SMTP(host, port, timeout=15) as server:
        if use_tls:
            server.starttls()
        if user and password:
            server.login(user, password)
        server.send_message(msg)