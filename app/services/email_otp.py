import hashlib
import json
import os
import secrets
import smtplib
import urllib.error
import urllib.request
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
    ttl_minutes = os.getenv("EMAIL_OTP_EXPIRE_MINUTES", "10")
    subject = "Your TakeCare Email Verification OTP"
    text_body = (
        f"Hello ({role}),\n\n"
        f"Your TakeCare verification OTP is: {code}\n"
        f"It expires in {ttl_minutes} minutes.\n\n"
        f"If you did not request this, ignore this email."
    )

    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    sender = os.getenv("SMTP_FROM", "onboarding@resend.dev").strip()

    if resend_key:
        payload = {
            "from": sender,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
        }
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
                "User-Agent": "TakeCare-OTP/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
                print(f"[RESEND OTP SENT] status={resp.status} to={to_email} body={body}")
                if 200 <= resp.status < 300:
                    return
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")
            print(f"[RESEND OTP ERROR] status={exc.code} to={to_email} detail={detail}")
            raise RuntimeError(f"Resend API error ({exc.code}): {detail}") from exc
        except Exception as exc:
            print(f"[RESEND OTP ERROR] to={to_email} err={exc}")
            raise RuntimeError(f"Resend API request failed: {exc}") from exc

    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        print(f"[DEV SMTP OTP] role={role} to={to_email} otp={code}")
        return

    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER")
    password = os.getenv("SMTP_PASSWORD")
    use_tls = os.getenv("SMTP_USE_TLS", "true").lower() == "true"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender or user or "noreply@takecare.local"
    msg["To"] = to_email
    msg.set_content(text_body)

    with smtplib.SMTP(host, port, timeout=15) as server:
        if use_tls:
            server.starttls()
        if user and password:
            server.login(user, password)
        server.send_message(msg)