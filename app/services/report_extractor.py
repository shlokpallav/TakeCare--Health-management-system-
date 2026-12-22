import json
import os
from typing import Any

from google import genai
from google.genai import types

_PROMPT = (
    "You are a medical lab report OCR/JSON extractor. "
    "Transcribe visible values only; do not diagnose. "
    "Extract biomarkers as snake_case numeric values where possible "
    "(e.g., hemoglobin_g_dl, wbc_count, platelets). "
    "Include 'notes' (string) and 'confidence' (float between 0.0 and 1.0). "
    "Return ONLY valid JSON."
)


def _normalize_confidence(value: Any) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, score))


def _call_model(
    client: genai.Client,
    model: str,
    image_bytes: bytes,
    mime_type: str,
) -> dict[str, Any]:
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            _PROMPT,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    raw = (response.text or "").strip()
    try:
        parsed = json.loads(raw)
        data = dict(parsed) if isinstance(parsed, dict) else {"raw_extraction": parsed}
    except json.JSONDecodeError:
        data = {"raw_text": raw, "confidence": 0.0}

    data["confidence"] = _normalize_confidence(data.get("confidence", 0.0 if "raw_text" in data else 0.75))
    data["_model_used"] = model
    return data


def extract_lab_report_json(image_bytes: bytes, mime_type: str) -> dict[str, Any]:
    if not image_bytes:
        raise ValueError("Empty report file bytes")

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    safe_mime = (mime_type or "").strip() or "application/pdf"
    primary_model = (os.getenv("GEMINI_VISION_MODEL") or "gemini-2.5-flash-lite").strip()
    fallback_model = (os.getenv("GEMINI_VISION_FALLBACK_MODEL") or "gemini-2.5-flash").strip()

    client = genai.Client(api_key=api_key)
    result = _call_model(client, primary_model, image_bytes, safe_mime)

    needs_fallback = "raw_text" in result or result["confidence"] < 0.7
    if needs_fallback and fallback_model and fallback_model != primary_model:
        try:
            fallback_result = _call_model(client, fallback_model, image_bytes, safe_mime)
            fallback_result["_fallback_from"] = primary_model
            if fallback_result["confidence"] >= result["confidence"] and "raw_text" not in fallback_result:
                return fallback_result
            result["_fallback_attempted"] = fallback_model
        except Exception as exc:
            result["_fallback_error"] = str(exc)

    return result