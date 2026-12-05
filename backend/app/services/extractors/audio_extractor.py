import asyncio
import os
import re
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings, get_settings
from app.schemas.extraction import VoiceTranscript

_ISO_OR_SLASH_DATE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b"
)
_MONTH_DATE = re.compile(
    r"\b((?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{1,2},?\s+\d{4})\b",
    re.IGNORECASE,
)
_KNOWN_CLAIM_PARTS: tuple[str, ...] = (
    "front bumper",
    "rear bumper",
    "bumper",
    "windshield",
    "headlight",
    "taillight",
    "fender",
    "hood",
    "door",
    "mirror",
    "radiator",
    "roof",
    "screen",
    "battery",
)
_AUDIO_MIME_TYPES: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}


class _LlmVoiceSummaryPayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    claimed_incident_date: str | None = None
    claimed_damaged_parts: list[str] = Field(default_factory=list)
    incident_summary: str


class _LlmDirectAudioPayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    transcript_text: str
    language: str | None = "en"
    claimed_incident_date: str | None = None
    claimed_damaged_parts: list[str] = Field(default_factory=list)
    incident_summary: str


def _normalize_spoken_date(text: str) -> str | None:
    iso_match = _ISO_OR_SLASH_DATE.search(text)
    if iso_match:
        raw = iso_match.group(1)
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return raw

    month_match = _MONTH_DATE.search(text)
    if month_match:
        raw_month = month_match.group(1).replace(",", "")
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(raw_month, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return month_match.group(1)
    return None


def _extract_transcript_claims_locally(transcript_text: str) -> _LlmVoiceSummaryPayload:
    lowered = transcript_text.lower()
    parts: list[str] = []
    for part in _KNOWN_CLAIM_PARTS:
        if part in lowered:
            if part == "bumper" and ("front bumper" in parts or "rear bumper" in parts):
                continue
            if part not in parts:
                parts.append(part)

    cleaned = " ".join(transcript_text.split())
    summary = cleaned[:240] + ("..." if len(cleaned) > 240 else "")
    if not summary:
        summary = "No spoken incident description detected."

    return _LlmVoiceSummaryPayload(
        claimed_incident_date=_normalize_spoken_date(transcript_text),
        claimed_damaged_parts=parts,
        incident_summary=summary,
    )


def _transcribe_file_sync(
    model: Any,
    audio_bytes: bytes,
    suffix: str,
) -> tuple[str, str | None]:
    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(audio_bytes)
        segments, info = model.transcribe(tmp_path, beam_size=1, vad_filter=True)
        transcript_parts = [seg.text.strip() for seg in segments if seg.text.strip()]
        transcript_text = " ".join(transcript_parts).strip()
        language = getattr(info, "language", None)
        return transcript_text, language
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


class AudioExtractor:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        model_factory: Callable[[str, str, str], Any] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._model_factory = model_factory
        self._model: Any = None

    def _get_model(self) -> Any:
        if self._model is None:
            if self._model_factory is not None:
                self._model = self._model_factory(
                    self._settings.whisper_model_size,
                    self._settings.whisper_device,
                    self._settings.whisper_compute_type,
                )
            else:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self._settings.whisper_model_size,
                    device=self._settings.whisper_device,
                    compute_type=self._settings.whisper_compute_type,
                )
        return self._model

    async def extract(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice_note.wav",
        force_mock: bool = False,
        mock_transcript: str | None = None,
    ) -> VoiceTranscript:
        suffix = Path(filename).suffix.lower() or ".wav"
        language: str | None = "en"

        if force_mock:
            transcript_text = (
                mock_transcript
                or "My front bumper and left headlight were damaged on 2026-11-12 during a parking collision."
            )
            source = "local_fallback"
        elif self._settings.gemini_api_key.strip() and self._model_factory is None:
            mime_type = _AUDIO_MIME_TYPES.get(suffix, "audio/wav")
            client = genai.Client(api_key=self._settings.gemini_api_key)
            response = await client.aio.models.generate_content(
                model=self._settings.gemini_text_model,
                contents=[
                    types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                    (
                        "Transcribe this insurance claimant voice note verbatim into transcript_text, "
                        "detect the ISO language code, extract claimed_incident_date (YYYY-MM-DD if stated), "
                        "list claimed_damaged_parts, and write a concise incident_summary."
                    ),
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=_LlmDirectAudioPayload,
                    temperature=0.0,
                ),
            )
            if not response.text:
                raise ValueError("Gemini Audio API returned an empty response.")

            payload = _LlmDirectAudioPayload.model_validate_json(response.text)
            return VoiceTranscript(
                transcript_text=payload.transcript_text,
                claimed_incident_date=payload.claimed_incident_date,
                claimed_damaged_parts=payload.claimed_damaged_parts,
                incident_summary=payload.incident_summary,
                language=payload.language,
                extraction_source="gemini_audio",
            )
        else:
            model = await asyncio.to_thread(self._get_model)
            transcript_text, language = await asyncio.to_thread(
                _transcribe_file_sync,
                model,
                audio_bytes,
                suffix,
            )
            source = "faster_whisper"

        structured = _extract_transcript_claims_locally(transcript_text)
        return VoiceTranscript(
            transcript_text=transcript_text,
            claimed_incident_date=structured.claimed_incident_date,
            claimed_damaged_parts=structured.claimed_damaged_parts,
            incident_summary=structured.incident_summary,
            language=language,
            extraction_source=source,
        )