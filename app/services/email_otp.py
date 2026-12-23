from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import secrets
import smtplib
from email.message import EmailMessage
import urllib.error
import urllib.request


def generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def otp_expiry(minutes: int = 10) -> datetime:
    return datetime.utcnow() + timedelta(minutes=minutes)


def _otp_secret() -> bytes:
    secret = (
        os.getenv("JWT_SECRET")
        or os.getenv("JWT_SECRET_KEY")
        or "dev-otp-secret"
    ).strip()
    return secret.encode("utf-8")


def hash_otp(email: str, code: str) -> str:
    msg = f"{email.strip().lower()}:{code.strip()}".encode("utf-8")
    return hmac.new(_otp_secret(), msg, hashlib.sha256).hexdigest()


def _send_via_smtp(to_email: str, subject: str, body: str, from_email: str) -> None:
    host = (os.getenv("SMTP_HOST") or "").strip()
    port = int((os.getenv("SMTP_PORT") or "587").strip())
    username = (os.getenv("SMTP_USER") or "").strip()
    password = (os.getenv("SMTP_PASSWORD") or "").strip()
    use_tls = (os.getenv("SMTP_TLS") or "true").strip().lower() in {"1", "true", "yes"}

    if not host or not username or not password:
        raise RuntimeError("SMTP configuration incomplete (SMTP_HOST, SMTP_USER, SMTP_PASSWORD required)")

    msg = EmailMessage()
    msg["From"] = from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as server:
                server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.ehlo()
                if use_tls:
                    server.starttls()
                    server.ehlo()
                server.login(username, password)
                server.send_message(msg)
        print(f"[SMTP OTP SENT] to={to_email}")
    except Exception as exc:
        print(f"[SMTP OTP ERROR] to={to_email} err={exc}")
        raise RuntimeError(f"SMTP OTP error: {exc}") from exc


def _send_via_resend(to_email: str, subject: str, body: str, from_email: str) -> None:
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY not configured")

    payload = json.dumps(
        {
            "from": from_email,
            "to": [to_email],
            "subject": subject,
            "text": body,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "TakeCare-OTP/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"Resend API error ({resp.status}): {resp_body}")
            print(f"[RESEND OTP SENT] to={to_email} status={resp.status}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"[RESEND OTP ERROR] to={to_email} status={exc.code} body={err_body}")
        raise RuntimeError(f"Resend API error ({exc.code}): {err_body}") from exc
    except Exception as exc:
        print(f"[RESEND OTP ERROR] to={to_email} err={exc}")
        raise RuntimeError(f"Resend API error: {exc}") from exc


def send_otp_email(to_email: str, code: str, role: str = "user") -> None:
    subject = "TakeCare Email Verification OTP"
    body = (
        f"Hello,\n\n"
        f"Your TakeCare ({role}) verification OTP is: {code}\n"
        f"This code is valid for 10 minutes.\n\n"
        f"If you did not request this, please ignore this email."
    )
    from_email = (
        os.getenv("SMTP_FROM")
        or os.getenv("SMTP_USER")
        or "onboarding@resend.dev"
    ).strip()

    smtp_host = (os.getenv("SMTP_HOST") or "").strip()
    if smtp_host:
        _send_via_smtp(to_email=to_email, subject=subject, body=body, from_email=from_email)
    else:
        _send_via_resend(to_email=to_email, subject=subject, body=body, from_email=from_email)