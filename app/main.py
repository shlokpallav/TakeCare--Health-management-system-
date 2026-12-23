import os
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db

JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY")
if not JWT_SECRET_KEY:
    raise RuntimeError("JWT_SECRET_KEY is missing in environment or .env")

app = FastAPI(
    title="TakeCare API",
    version="0.1.0",
    description="Consent-gated health records, care coordination, and consultation backend.",
)


@app.get("/health")
def health_check(db: Session = Depends(get_db)) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok", "service": "takecare", "database": "neon-connected"}

from app.routers.auth import router as auth_router

app.include_router(auth_router)

from app.routers.consent import router as consent_router

app.include_router(consent_router)

from app.routers.reports import router as reports_router

app.include_router(reports_router)

from app.routers.reminders import router as reminders_router

app.include_router(reminders_router)

from app.routers.consultations import router as consultations_router

app.include_router(consultations_router)

from app.routers.payments import router as payments_router

app.include_router(payments_router)

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5500",
        "http://localhost:5500",
        "http://127.0.0.1:3000",
        "http://localhost:3000",
        "https://takecare-health-management-system-f.vercel.app",
        "null",  # direct file:// open ke liye sirf local dev mein
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)