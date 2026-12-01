from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

import httpx

from app.config import Settings, get_settings

_TTS_CACHE: dict[str, str] = {}
_GCP_CREDS: Any = None


def _get_gcp_bearer_token() -> str:
    global _GCP_CREDS
    import google.auth
    import google.auth.transport.requests

    if _GCP_CREDS is None:
        _GCP_CREDS, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
    if not _GCP_CREDS.valid or _GCP_CREDS.expired or not _GCP_CREDS.token:
        _GCP_CREDS.refresh(google.auth.transport.requests.Request())
    return str(_GCP_CREDS.token)


def clean_for_english_tts(text: str) -> str:
    s = re.sub(r"[*`•📋✅⚠️🛑🎙️📅💳🚚📦]", "", text or "")
    s = re.sub(r"#(DLV|SUP)-(\d+)", r"\1 \2", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


async def synthesize_english_tts_b64(text: str, settings: Settings | None = None) -> str:
    cleaned = clean_for_english_tts(text)
    if not cleaned:
        return ""
    key = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]
    if key in _TTS_CACHE:
        return _TTS_CACHE[key]

    cfg = settings or get_settings()
    if not cfg.VERTEX_USE_ADC or not cfg.VERTEX_PROJECT_ID.strip():
        return ""
    try:
        token = await asyncio.to_thread(_get_gcp_bearer_token)
        async with httpx.AsyncClient(timeout=8.0) as client:
            for voice_name in ("en-US-Journey-D", "en-US-Neural2-D"):
                resp = await client.post(
                    "https://texttospeech.googleapis.com/v1/text:synthesize",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "x-goog-user-project": cfg.VERTEX_PROJECT_ID,
                        "Content-Type": "application/json",
                    },
                    json={
                        "input": {"text": cleaned[:1400]},
                        "voice": {"languageCode": "en-US", "name": voice_name},
                        "audioConfig": {"audioEncoding": "MP3"},
                    },
                )
                if resp.is_success:
                    b64 = str(resp.json().get("audioContent") or "")
                    if b64:
                        if len(_TTS_CACHE) < 128:
                            _TTS_CACHE[key] = b64
                        return b64
    except Exception:
        return ""
    return ""
