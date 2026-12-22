import json
import os
from typing import Any

from google import genai
from google.genai import types

_PROMPT = (
    "You are a medical lab report OCR/JSON extractor. "
    "Extract biomarkers as snake_case numeric values where possible "
    "(e.g., hemoglobin_g_dl, wbc_count, platelets). "
    "Include 'notes' (string) and 'confidence' (float 0 to 1). "
    "Return ONLY valid JSON."
)


def _call_model(client: genai.Client, model: str, image_bytes: bytes, mime_type: str) -> dict[str, Any]:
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
        data = parsed if isinstance(parsed, dict) else {"raw_extraction": parsed}
    except json.JSONDecodeError:
        data = {"raw_text": raw, "confidence": 0.0}
    data["_model_used"] = model
    return data


def extract_lab_report_json(image_bytes: bytes, mime_type: str) -> dict[str, Any]:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    primary_model = os.getenv("GEMINI_VISION_MODEL", "gemini-2.5-flash-lite")
    fallback_model = os.getenv("GEMINI_VISION_FALLBACK_MODEL", "gemini-2.5-flash")

    client = genai.Client(api_key=api_key)
    result = _call_model(client, primary_model, image_bytes, mime_type)

    confidence = result.get("confidence")
    needs_fallback = (
        "raw_text" in result
        or (isinstance(confidence, (int, float)) and confidence < 0.7)
    )
    if needs_fallback and fallback_model and fallback_model != primary_model:
        try:
            fallback_result = _call_model(client, fallback_model, image_bytes, mime_type)
            fallback_result["_fallback_from"] = primary_model
            return fallback_result
        except Exception:
            pass

    return result