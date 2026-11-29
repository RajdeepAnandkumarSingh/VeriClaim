from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pymupdf
from PIL import ExifTags, Image

from app.core.config import Settings
from app.schemas.extraction import (
    DamageSeverity,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.services.extractors import (
    AudioExtractor,
    DocumentExtractor,
    VisionExtractor,
    extract_exif_report,
)


def _make_jpeg_bytes(
    *,
    with_exif: bool = False,
    software: str | None = None,
    datetime_original: str = "2026:11:12 14:30:00",
    modify_date: str = "2026:11:12 14:30:00",
    color: tuple[int, int, int] = (40, 90, 160),
    noise_stripe: bool = False,
) -> bytes:
    """Create an in-memory JPEG with optional IFD0 + Exif Sub-IFD metadata."""
    img = Image.new("RGB", (64, 64), color=color)
    if noise_stripe:
        for x in range(0, 64, 2):
            for y in range(64):
                img.putpixel((x, y), (255, 255, 255) if (x + y) % 4 == 0 else (10, 10, 10))

    buf = BytesIO()
    if with_exif:
        exif = Image.Exif()
        exif[ExifTags.Base.Make] = "Canon"
        exif[ExifTags.Base.Model] = "EOS R6"
        exif[ExifTags.Base.DateTime] = modify_date
        if software is not None:
            exif[ExifTags.Base.Software] = software
        sub_ifd = exif.get_ifd(0x8769)
        sub_ifd[ExifTags.Base.DateTimeOriginal] = datetime_original
        sub_ifd[ExifTags.Base.DateTimeDigitized] = datetime_original
        img.save(buf, format="JPEG", exif=exif.tobytes())
    else:
        img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_invoice_pdf_bytes() -> bytes:
    """Create a real PDF with bordered table cells for pdfplumber + PyMuPDF."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)

    page.insert_text((40, 50), "Vendor: Apex Auto Body Works", fontsize=12)
    page.insert_text((40, 70), "Phone: +1-555-019-2834", fontsize=10)
    page.insert_text((40, 88), "GSTIN: 27AABCU9603R1ZM", fontsize=10)
    page.insert_text((40, 106), "Invoice Date: 2026-11-15", fontsize=10)

    col_x = [40, 260, 340, 440, 540]
    row_y = [140, 168, 196, 224]
    rows = [
        ["Description", "Qty", "Unit Price", "Total"],
        ["Front Bumper Replacement", "1", "$450.00", "$450.00"],
        ["Headlight Assembly", "2", "$175.00", "$350.00"],
    ]

    for y in row_y:
        page.draw_line((col_x[0], y), (col_x[-1], y))
    for x in col_x:
        page.draw_line((x, row_y[0]), (x, row_y[-1]))

    for r_idx, row in enumerate(rows):
        text_y = row_y[r_idx] + 19
        for c_idx, cell in enumerate(row):
            page.insert_text((col_x[c_idx] + 6, text_y), cell, fontsize=10)

    page.insert_text((40, 260), "Grand Total: $800.00", fontsize=12)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_policy_pdf_bytes() -> bytes:
    """Create a sample POLICY_PDF document for clause extraction."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((40, 50), "Policy Number: AUTO-POL-7788", fontsize=12)
    page.insert_text(
        (40, 90),
        "Section 1 Collision Coverage\nMaximum limit of $25,000 for front bumper and body repair.",
        fontsize=10,
    )
    page.insert_text(
        (40, 150),
        "Section 2 Wear and Tear Exclusion\nPre-existing rust or mechanical wear is excluded and not covered.",
        fontsize=10,
    )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_exif_extraction_flags_stripped_clean_and_edited() -> None:
    """Verify EXIF inspector flags stripped metadata and edited timestamps/software."""
    stripped_bytes = _make_jpeg_bytes(with_exif=False)
    stripped_report = extract_exif_report(stripped_bytes)
    assert stripped_report.has_exif is False
    assert stripped_report.is_stripped is True
    assert "EXIF_METADATA_STRIPPED" in stripped_report.flags

    clean_bytes = _make_jpeg_bytes(
        with_exif=True,
        software="Camera Firmware 1.4",
        datetime_original="2026:11:12 14:30:00",
        modify_date="2026:11:12 14:30:00",
    )
    clean_report = extract_exif_report(clean_bytes)
    assert clean_report.has_exif is True
    assert clean_report.has_timestamp is True
    assert clean_report.is_stripped is False
    assert clean_report.is_edited_timestamp is False
    assert clean_report.camera_make == "Canon"
    assert clean_report.flags == []

    edited_bytes = _make_jpeg_bytes(
        with_exif=True,
        software="Adobe Photoshop 25.0",
        datetime_original="2026:11:10 09:00:00",
        modify_date="2026:11:14 18:45:00",
    )
    edited_report = extract_exif_report(edited_bytes)
    assert edited_report.has_exif is True
    assert edited_report.is_edited_timestamp is True
    assert "EDITED_SOFTWARE_TAG:Adobe Photoshop 25.0" in edited_report.flags
    assert "TIMESTAMP_MODIFIED_AFTER_CAPTURE" in edited_report.flags


@pytest.mark.asyncio
async def test_vision_extractor_offline_fallback() -> None:
    """Verify VisionExtractor runs deterministically without GEMINI_API_KEY."""
    settings = Settings(_env_file=None, gemini_api_key="")
    extractor = VisionExtractor(settings=settings)
    image_bytes = _make_jpeg_bytes(with_exif=False, noise_stripe=True)

    assessment = await extractor.extract(
        image_bytes,
        filename="front_bumper_headlight_severe.jpg",
        content_type="image/jpeg",
    )

    assert assessment.extraction_source == "local_fallback"
    assert "front bumper" in assessment.damaged_parts
    assert "headlight" in assessment.damaged_parts
    assert assessment.severity == DamageSeverity.SEVERE
    assert 0.0 <= assessment.confidence <= 1.0
    assert assessment.exif_report is not None
    assert assessment.exif_report.is_stripped is True
    assert "EXIF_METADATA_STRIPPED" in assessment.visual_anomalies


@pytest.mark.asyncio
async def test_document_extractor_invoice_table_and_policy() -> None:
    """Verify PyMuPDF + pdfplumber invoice table parsing and policy clause extraction."""
    settings = Settings(_env_file=None, gemini_api_key="")
    extractor = DocumentExtractor(settings=settings)

    invoice_pdf = _make_invoice_pdf_bytes()
    invoice = await extractor.extract_invoice(invoice_pdf, force_mock=True)

    assert invoice.extraction_source == "local_parser"
    assert invoice.vendor_name == "Apex Auto Body Works"
    assert invoice.vendor_phone == "+1-555-019-2834"
    assert invoice.vendor_gst_or_tax_id == "27AABCU9603R1ZM"
    assert invoice.invoice_date == "2026-11-15"
    assert len(invoice.line_items) == 2
    assert invoice.line_items[0].description == "Front Bumper Replacement"
    assert invoice.line_items[0].quantity == 1.0
    assert invoice.line_items[0].unit_price == 450.0
    assert invoice.line_items[0].total == 450.0
    assert invoice.line_items[1].description == "Headlight Assembly"
    assert invoice.line_items[1].quantity == 2.0
    assert invoice.line_items[1].unit_price == 175.0
    assert invoice.line_items[1].total == 350.0
    assert invoice.grand_total == 800.0

    policy_pdf = _make_policy_pdf_bytes()
    policy = await extractor.extract_policy(policy_pdf)
    assert policy.policy_number == "AUTO-POL-7788"
    assert policy.page_count == 1
    assert len(policy.clauses) >= 2
    assert any(not c.is_exclusion and c.coverage_limit == 25000.0 for c in policy.clauses)
    assert any(c.is_exclusion for c in policy.clauses)


@pytest.mark.asyncio
async def test_audio_extractor_and_unified_claim_facts() -> None:
    """Verify AudioExtractor transcription parsing and UnifiedClaimFacts assembly."""

    class _FakeWhisperModel:
        def transcribe(
            self,
            _audio_path: str,
            beam_size: int = 1,
            vad_filter: bool = True,
        ) -> tuple[list[SimpleNamespace], SimpleNamespace]:
            assert beam_size == 1
            assert vad_filter is True
            segments = [
                SimpleNamespace(
                    text="On 2026-11-12 my front bumper and headlight were damaged in a rear-end stop."
                )
            ]
            info = SimpleNamespace(language="en")
            return segments, info

    settings = Settings(_env_file=None, gemini_api_key="")
    audio_extractor = AudioExtractor(
        settings=settings,
        model_factory=lambda _size, _dev, _comp: _FakeWhisperModel(),  # type: ignore[arg-type,return-value]
    )
    transcript: VoiceTranscript = await audio_extractor.extract(
        b"RIFF\x24\x00\x00\x00WAVEfmt ",
        filename="claimant_note.wav",
    )

    assert transcript.extraction_source == "faster_whisper"
    assert transcript.claimed_incident_date == "2026-11-12"
    assert "front bumper" in transcript.claimed_damaged_parts
    assert "headlight" in transcript.claimed_damaged_parts
    assert "front bumper" in transcript.incident_summary.lower()

    vision = VisionExtractor(settings=settings)
    docs = DocumentExtractor(settings=settings)
    damage = await vision.extract(
        _make_jpeg_bytes(with_exif=True),
        filename="front_bumper.jpg",
    )
    invoice = await docs.extract_invoice(_make_invoice_pdf_bytes(), force_mock=True)
    policy = await docs.extract_policy(_make_policy_pdf_bytes())

    unified = UnifiedClaimFacts(
        claim_id=uuid4(),
        damage_assessment=damage,
        invoice_extraction=invoice,
        voice_transcript=transcript,
        policy_hits=policy.clauses,
    )
    assert unified.damage_assessment is not None
    assert unified.invoice_extraction is not None
    assert unified.voice_transcript is not None
    assert len(unified.policy_hits) == len(policy.clauses)
