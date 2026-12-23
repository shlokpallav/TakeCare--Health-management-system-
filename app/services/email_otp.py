from datetime import datetime, timedelta
import hashlib
import hmac
import json
import os
import secrets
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


def _send_via_brevo(to_email: str, subject: str, body: str, from_email: str) -> None:
    api_key = (os.getenv("BREVO_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("BREVO_API_KEY not configured")

    sender_name = (os.getenv("BREVO_SENDER_NAME") or "TakeCare").strip()
    payload = json.dumps(
        {
            "sender": {"name": sender_name, "email": from_email},
            "to": [{"email": to_email}],
            "subject": subject,
            "textContent": body,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=payload,
        headers={
            "api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp_body = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"Brevo API error ({resp.status}): {resp_body}")
            print(f"[BREVO OTP SENT] to={to_email} status={resp.status}")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(f"[BREVO OTP ERROR] to={to_email} status={exc.code} body={err_body}")
        raise RuntimeError(f"Brevo API error ({exc.code}): {err_body}") from exc
    except Exception as exc:
        print(f"[BREVO OTP ERROR] to={to_email} err={exc}")
        raise RuntimeError(f"Brevo API error: {exc}") from exc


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
        or os.getenv("BREVO_SENDER_EMAIL")
        or "onboarding@resend.dev"
    ).strip()

    if (os.getenv("BREVO_API_KEY") or "").strip():
        _send_via_brevo(to_email=to_email, subject=subject, body=body, from_email=from_email)
    else:
        _send_via_resend(to_email=to_email, subject=subject, body=body, from_email=from_email)