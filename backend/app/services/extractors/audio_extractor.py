import asyncio
import os
import re
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from faster_whisper import WhisperModel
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


class _LlmVoiceSummaryPayload(BaseModel):
    """Structured claim facts extracted from a voice note transcript."""

    model_config = ConfigDict(frozen=True)

    claimed_incident_date: str | None = None
    claimed_damaged_parts: list[str] = Field(default_factory=list)
    incident_summary: str


def _normalize_spoken_date(text: str) -> str | None:
    """Extract and normalize an incident date mentioned in transcript text."""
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
    """Deterministically extract claimed date, parts, and summary from transcript text."""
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
    model: WhisperModel,
    audio_bytes: bytes,
    suffix: str,
) -> tuple[str, str | None]:
    """Run local CPU-friendly faster-whisper transcription on a temporary audio file."""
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
    """Local faster-whisper transcriber and structured voice-claim extractor."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        model_factory: Callable[[str, str, str], WhisperModel] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._model_factory = model_factory
        self._model: WhisperModel | None = None

    def _get_model(self) -> WhisperModel:
        if self._model is None:
            if self._model_factory is not None:
                self._model = self._model_factory(
                    self._settings.whisper_model_size,
                    self._settings.whisper_device,
                    self._settings.whisper_compute_type,
                )
            else:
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
        """Transcribe VOICE_NOTE audio and extract structured incident assertions."""
        suffix = Path(filename).suffix or ".wav"
        language: str | None = "en"

        if force_mock:
            transcript_text = (
                mock_transcript
                or "My front bumper and left headlight were damaged on 2026-11-12 during a parking collision."
            )
            source = "local_fallback"
        else:
            model = await asyncio.to_thread(self._get_model)
            transcript_text, language = await asyncio.to_thread(
                _transcribe_file_sync,
                model,
                audio_bytes,
                suffix,
            )
            source = "faster_whisper"

        if not force_mock and self._settings.gemini_api_key.strip() and transcript_text:
            client = genai.Client(api_key=self._settings.gemini_api_key)
            response = await client.aio.models.generate_content(
                model=self._settings.gemini_text_model,
                contents=(
                    "Extract claimed_incident_date (YYYY-MM-DD if stated), "
                    "claimed_damaged_parts, and a concise incident_summary from this "
                    f"claimant voice transcript:\n\n{transcript_text}"
                ),
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=_LlmVoiceSummaryPayload,
                    temperature=0.0,
                ),
            )
            if response.text:
                structured = _LlmVoiceSummaryPayload.model_validate_json(response.text)
                return VoiceTranscript(
                    transcript_text=transcript_text,
                    claimed_incident_date=structured.claimed_incident_date,
                    claimed_damaged_parts=structured.claimed_damaged_parts,
                    incident_summary=structured.incident_summary,
                    language=language,
                    extraction_source=source,
                )

        structured = _extract_transcript_claims_locally(transcript_text)
        return VoiceTranscript(
            transcript_text=transcript_text,
            claimed_incident_date=structured.claimed_incident_date,
            claimed_damaged_parts=structured.claimed_damaged_parts,
            incident_summary=structured.incident_summary,
            language=language,
            extraction_source=source,
        )
