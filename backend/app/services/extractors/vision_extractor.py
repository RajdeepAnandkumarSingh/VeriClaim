import asyncio
from datetime import datetime
from io import BytesIO

from google import genai
from google.genai import types
from PIL import ExifTags, Image, ImageStat, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings, get_settings
from app.schemas.extraction import (
    DamageAssessment,
    DamageSeverity,
    ExifMetadataReport,
)

_EXIF_SUB_IFD_TAG: int = 0x8769
_EXIF_DATE_FORMAT: str = "%Y:%m:%d %H:%M:%S"
_EDITING_SOFTWARE_MARKERS: tuple[str, ...] = (
    "photoshop",
    "gimp",
    "lightroom",
    "snapseed",
    "picsart",
    "canva",
    "pixelmator",
    "affinity",
    "paint.net",
    "imagemagick",
)
_KNOWN_DAMAGE_PART_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("front_bumper", "front bumper"),
    ("front bumper", "front bumper"),
    ("rear_bumper", "rear bumper"),
    ("rear bumper", "rear bumper"),
    ("bumper", "front bumper"),
    ("windshield", "windshield"),
    ("headlight", "headlight"),
    ("fender", "fender"),
    ("hood", "hood"),
    ("door", "door panel"),
    ("roof", "roof"),
    ("screen", "display screen"),
    ("water", "water damage"),
)


class _VlmDamagePayload(BaseModel):
    """Subset schema requested from Gemini Vision structured JSON output."""

    model_config = ConfigDict(frozen=True)

    damaged_parts: list[str] = Field(default_factory=list)
    severity: DamageSeverity
    incident_type: str
    visual_anomalies: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


def _decode_exif_value(value: object) -> str | None:
    """Normalize an EXIF tag value into a clean stripped string."""
    if value is None:
        return None
    if isinstance(value, bytes):
        decoded = value.decode("utf-8", errors="ignore").strip("\x00 ").strip()
        return decoded or None
    text = str(value).strip("\x00 ").strip()
    return text or None


def _parse_exif_timestamp(value: str | None) -> datetime | None:
    """Parse standard EXIF timestamp format YYYY:MM:DD HH:MM:SS."""
    if not value:
        return None
    try:
        return datetime.strptime(value[:19], _EXIF_DATE_FORMAT)
    except ValueError:
        return None


def extract_exif_report(image_bytes: bytes) -> ExifMetadataReport:
    """Inspect image EXIF metadata to flag stripped or edited timestamps."""
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            exif = img.getexif()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("Unable to decode image bytes for EXIF extraction.") from exc

    tag_map: dict[str, str] = {}
    if exif:
        for tag_id, raw_val in exif.items():
            tag_name = str(ExifTags.TAGS.get(tag_id, tag_id))
            decoded = _decode_exif_value(raw_val)
            if decoded is not None:
                tag_map[tag_name] = decoded

        try:
            sub_ifd = exif.get_ifd(_EXIF_SUB_IFD_TAG)
        except (KeyError, AttributeError, TypeError, ValueError, OSError):
            sub_ifd = {}
        for tag_id, raw_val in sub_ifd.items():
            tag_name = str(ExifTags.TAGS.get(tag_id, tag_id))
            decoded = _decode_exif_value(raw_val)
            if decoded is not None:
                tag_map[tag_name] = decoded

    has_exif = len(tag_map) > 0
    datetime_original = tag_map.get("DateTimeOriginal")
    datetime_digitized = tag_map.get("DateTimeDigitized")
    modify_date = tag_map.get("DateTime")
    software = tag_map.get("Software")
    camera_make = tag_map.get("Make")
    camera_model = tag_map.get("Model")

    has_timestamp = any(
        ts is not None for ts in (datetime_original, datetime_digitized, modify_date)
    )
    flags: list[str] = []
    is_stripped = False
    is_edited_timestamp = False

    if not has_exif:
        is_stripped = True
        flags.append("EXIF_METADATA_STRIPPED")
    elif not has_timestamp:
        is_stripped = True
        flags.append("EXIF_TIMESTAMP_MISSING")
    elif datetime_original is None:
        flags.append("DATETIME_ORIGINAL_MISSING")

    if software:
        lower_sw = software.lower()
        if any(marker in lower_sw for marker in _EDITING_SOFTWARE_MARKERS):
            is_edited_timestamp = True
            flags.append(f"EDITED_SOFTWARE_TAG:{software}")

    orig_dt = _parse_exif_timestamp(datetime_original)
    mod_dt = _parse_exif_timestamp(modify_date)
    dig_dt = _parse_exif_timestamp(datetime_digitized)

    if orig_dt is not None and mod_dt is not None:
        delta_seconds = abs((mod_dt - orig_dt).total_seconds())
        if delta_seconds > 60.0:
            is_edited_timestamp = True
            flags.append("TIMESTAMP_MODIFIED_AFTER_CAPTURE")
    if (
        orig_dt is not None
        and dig_dt is not None
        and abs((dig_dt - orig_dt).total_seconds()) > 60.0
    ):
        is_edited_timestamp = True
        flags.append("DATETIME_ORIGINAL_DIGITIZED_MISMATCH")

    return ExifMetadataReport(
        has_exif=has_exif,
        has_timestamp=has_timestamp,
        datetime_original=datetime_original,
        datetime_digitized=datetime_digitized,
        modify_date=modify_date,
        software=software,
        camera_make=camera_make,
        camera_model=camera_model,
        is_stripped=is_stripped,
        is_edited_timestamp=is_edited_timestamp,
        flags=flags,
    )


def _deterministic_local_analysis(
    image_bytes: bytes,
    *,
    filename: str,
    exif_report: ExifMetadataReport,
) -> DamageAssessment:
    """Compute a deterministic offline damage assessment for testing without VLM keys."""
    with Image.open(BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        stats = ImageStat.Stat(rgb)
        mean_stddev = sum(stats.stddev) / max(len(stats.stddev), 1)

    lower_name = filename.lower()
    detected_parts: list[str] = []
    for needle, canonical in _KNOWN_DAMAGE_PART_KEYWORDS:
        if needle in lower_name and canonical not in detected_parts:
            detected_parts.append(canonical)
    if not detected_parts:
        detected_parts = ["front bumper"]

    if mean_stddev >= 45.0 or "severe" in lower_name:
        severity = DamageSeverity.SEVERE
        confidence = 0.84
    elif mean_stddev >= 15.0 or "moderate" in lower_name:
        severity = DamageSeverity.MODERATE
        confidence = 0.78
    else:
        severity = DamageSeverity.MINOR
        confidence = 0.72

    anomalies = list(exif_report.flags)
    if exif_report.is_stripped and "EXIF metadata stripped" not in anomalies:
        anomalies.append("EXIF metadata stripped")

    incident_type = (
        "collision_impact"
        if any(part in {"front bumper", "rear bumper", "fender", "hood", "headlight"} for part in detected_parts)
        else "physical_damage"
    )
    return DamageAssessment(
        damaged_parts=detected_parts,
        severity=severity,
        incident_type=incident_type,
        visual_anomalies=anomalies,
        confidence=confidence,
        exif_report=exif_report,
        extraction_source="local_fallback",
    )


class VisionExtractor:
    """Multimodal vision extractor combining Gemini Vision and EXIF forensics."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def extract(
        self,
        image_bytes: bytes,
        *,
        filename: str = "damage_photo.jpg",
        content_type: str = "image/jpeg",
        force_mock: bool = False,
    ) -> DamageAssessment:
        """Analyze a DAMAGE_PHOTO artifact with EXIF forensics and VLM or local fallback."""
        exif_report = await asyncio.to_thread(extract_exif_report, image_bytes)

        if force_mock or not self._settings.gemini_api_key.strip():
            return await asyncio.to_thread(
                _deterministic_local_analysis,
                image_bytes,
                filename=filename,
                exif_report=exif_report,
            )

        client = genai.Client(api_key=self._settings.gemini_api_key)
        prompt = (
            "Analyze this insurance claim damage photograph. Identify all visibly "
            "damaged parts, classify severity (NONE, MINOR, MODERATE, SEVERE, TOTAL_LOSS), "
            "determine incident_type, list any visual anomalies (e.g. photoshop edits, "
            "weather mismatch, staged damage), and provide confidence in [0.0, 1.0]."
        )
        response = await client.aio.models.generate_content(
            model=self._settings.gemini_vision_model,
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=content_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=_VlmDamagePayload,
                temperature=0.0,
            ),
        )
        if not response.text:
            raise ValueError("Gemini Vision API returned an empty response.")

        payload = _VlmDamagePayload.model_validate_json(response.text)
        combined_anomalies = list(dict.fromkeys([*payload.visual_anomalies, *exif_report.flags]))
        return DamageAssessment(
            damaged_parts=payload.damaged_parts,
            severity=payload.severity,
            incident_type=payload.incident_type,
            visual_anomalies=combined_anomalies,
            confidence=payload.confidence,
            exif_report=exif_report,
            extraction_source="gemini_vision",
        )
