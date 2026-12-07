"""Unit and integration tests for VeriClaim v1.1.0 multi-currency, payout, OCC, PII, and outbox upgrades."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Self
from uuid import uuid4

import aioboto3
import pymupdf
import pytest
from httpx import ASGITransport, AsyncClient

from app.api.claims import get_hitl_graph
from app.core.auth import get_current_user
from app.core.config import Settings
from app.core.database import get_db_session
from app.core.regional import (
    CURRENCY_EXPONENTS,
    REGION_PROFILES,
    build_fx_conversion_snapshot,
    format_currency_amount,
    get_region_profile,
    quantize_currency,
)
from app.main import app
from app.mcp_servers.claims_forensics_server import (
    DUPLICATE_VENDOR_INVOICE_CYPHER,
    REPEAT_ASSET_CLAIM_CYPHER,
    check_duplicate_vendor_invoice_impl,
    check_repeat_asset_claim_impl,
)
from app.mcp_servers.payout_ledger_server import (
    calculate_deterministic_payout_impl,
    compute_payout_decimal,
)
from app.models.claim import Claim, EvidenceItem, OutboxEvent, SettlementAuditRecord
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
)
from app.schemas.enums import UserRole
from app.schemas.extraction import (
    InvoiceExtraction,
    InvoiceLineItem,
    UnifiedClaimFacts,
)
from app.schemas.mcp_tools import (
    DeterministicPayoutRequest,
    DuplicateVendorInvoiceRequest,
    RepeatAssetClaimRequest,
)
from app.security.pii_redactor import redact_pii, restore_pii
from app.services.audit_pdf import build_claim_audit_packet_pdf
from app.services.extractors.document_extractor import DocumentExtractor
from app.workers.tasks import execute_claim_packet_pipeline


def test_currency_quantization_jpy_kwd_and_fx_snapshot() -> None:
    """Verify ISO 4217 0-decimal (JPY), 3-decimal (KWD), region profiles, and FX snapshots."""
    assert CURRENCY_EXPONENTS["JPY"] == 0
    assert CURRENCY_EXPONENTS["KWD"] == 3
    assert CURRENCY_EXPONENTS["USD"] == 2

    # ROUND_HALF_UP for 0-decimal JPY and 3-decimal KWD
    assert quantize_currency(Decimal("1234.5"), "JPY") == Decimal(1235)
    assert quantize_currency(Decimal("12.3455"), "KWD") == Decimal("12.346")
    assert quantize_currency(Decimal("99.995"), "USD") == Decimal("100.00")

    fx = build_fx_conversion_snapshot(
        Decimal("100.00"),
        from_currency="USD",
        to_currency="JPY",
        rate=Decimal("153.455"),
        source="ecb_reference",
    )
    assert fx.from_currency == "USD"
    assert fx.to_currency == "JPY"
    assert fx.converted_amount == Decimal(15346)
    assert format_currency_amount(fx.converted_amount, "JPY") == "JPY 15,346"
    assert format_currency_amount(Decimal("42.125"), "KWD") == "KWD 42.125"

    assert set(REGION_PROFILES.keys()) == {"US", "IN", "EU", "UK", "AE"}
    in_profile = get_region_profile("IN")
    assert in_profile.default_currency == "INR"
    assert in_profile.tax_id_label == "GSTIN"
    assert in_profile.date_order == "DMY"


def test_audit_pdf_formats_currency_and_fx_snapshot() -> None:
    """Verify Settlement Audit Packet PDF renders custom ISO 4217 currency and FX snapshot."""
    now = datetime.now(UTC)
    cid = uuid4()
    fx = build_fx_conversion_snapshot(
        Decimal("1000.00"),
        from_currency="USD",
        to_currency="KWD",
        rate=Decimal("0.3075"),
        source="cbk_rate",
    )
    claim = Claim(
        id=cid,
        domain=ClaimDomain.WARRANTY,
        status=ClaimStatus.COMPLETED,
        claimant_id="claimant-kwd@vericlaim.demo",
        policy_start_date="2026-01-01",
        currency_code="KWD",
        region_code="AE",
        fx_snapshot=fx.model_dump(mode="json"),
        asset_identifier="VIN-AE-998811",
        fraud_score=0.05,
        unified_facts=UnifiedClaimFacts(
            claim_id=cid,
            currency_code="KWD",
            region_code="AE",
            fx_snapshot=fx,
            asset_identifier="VIN-AE-998811",
            invoice_extraction=InvoiceExtraction(
                vendor_name="Gulf Tech Repair",
                grand_total=307.5,
                line_items=[
                    InvoiceLineItem(
                        description="Display module replacement",
                        quantity=1,
                        unit_price=307.5,
                        total=307.5,
                    )
                ],
            ),
        ).model_dump(mode="json"),
        payout_breakdown=calculate_deterministic_payout_impl(
            DeterministicPayoutRequest(
                claimed_amount=307.5,
                deductible=25.0,
                coverage_cap=500.0,
                depreciation_pct=0.0,
                excluded_items_total=0.0,
                currency_code="KWD",
            )
        ).model_dump(mode="json"),
        created_at=now,
        updated_at=now,
        artifacts=[],
    )

    packet = build_claim_audit_packet_pdf(claim)
    doc = pymupdf.open(stream=packet.pdf_bytes, filetype="pdf")
    full_text = "\n".join(page.get_text("text") for page in doc)
    doc.close()

    assert "KWD 307.500" in full_text
    assert "KWD 282.500" in full_text
    assert "FX Conversion Snapshot" in full_text
    assert "USD -> KWD" in full_text
    assert "VIN-AE-998811" in full_text


def test_extended_payout_sublimits_zero_dep_voluntary_and_copay() -> None:
    """Verify category sub-limits, zero_depreciation, voluntary_deductible, and copay_percent."""
    # Backward compatibility check with defaults (identical to v1.0)
    baseline = calculate_deterministic_payout_impl(
        DeterministicPayoutRequest(
            claimed_amount=1850.0,
            deductible=500.0,
            coverage_cap=25000.0,
            depreciation_pct=10.0,
            excluded_items_total=0.0,
        )
    )
    assert baseline.approved_payout == 1165.0
    assert baseline.currency_code == "USD"

    # Full v1.1.0 insurance rules:
    # Claimed 2000 (windshield 1200 capped by sub-limit 800 + bumper 800 = 1600)
    # zero_depreciation=True -> skip 25% depreciation -> stays 1600
    # deductibles = compulsory 100 + voluntary 100 = 200 -> 1400
    # copay 20% -> 1400 * 0.80 = 1120
    # cap 1000 -> clamped to 1000
    capped = compute_payout_decimal(
        claimed_amount=Decimal("2000.00"),
        deductible=Decimal("100.00"),
        voluntary_deductible=Decimal("100.00"),
        coverage_cap=Decimal("1000.00"),
        depreciation_pct=Decimal(25),
        excluded_items_total=Decimal(0),
        sub_limits={"windshield": Decimal("800.00")},
        category_amounts={"windshield": Decimal("1200.00"), "bumper": Decimal("800.00")},
        zero_depreciation=True,
        copay_percent=Decimal(20),
        currency_code="USD",
    )
    assert capped.sub_limit_reduction == 400.0
    assert capped.depreciation_amount == 0.0
    assert capped.deductible_applied == 100.0
    assert capped.voluntary_deductible_applied == 100.0
    assert capped.copay_amount == 280.0
    assert capped.cap_reduction == 120.0
    assert capped.approved_payout == 1000.0


async def test_occ_conflict_and_needs_additional_evidence_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify OCC returns 409 Conflict on stale version and allows supplemental uploads."""
    now = datetime.now(UTC)
    claim_id = uuid4()
    adjuster = UserPublic(
        id=uuid4(),
        email="adjuster@vericlaim.demo",
        role=UserRole.ADJUSTER,
        full_name="Senior Adjuster",
    )
    claimant = UserPublic(
        id=uuid4(),
        email="claimant@vericlaim.demo",
        role=UserRole.CLAIMANT,
        full_name="Demo Claimant",
        claimant_id="claimant@vericlaim.demo",
    )
    claim = Claim(
        id=claim_id,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.AWAITING_HUMAN_REVIEW,
        claimant_id="claimant@vericlaim.demo",
        currency_code="USD",
        region_code="US",
        version=2,
        fraud_score=0.35,
        payout_breakdown={"claim_id": str(claim_id), "approved_payout": 1200.0},
        investigation_report={},
        created_at=now,
        updated_at=now,
        artifacts=[],
    )
    audits: list[SettlementAuditRecord] = []
    outbox: list[OutboxEvent] = []

    class _SessionStub:
        async def scalar(self, _stmt: object) -> Claim | None:
            return claim

        def add(self, obj: object) -> None:
            if isinstance(obj, SettlementAuditRecord):
                audits.append(obj)
            elif isinstance(obj, OutboxEvent):
                outbox.append(obj)

        async def commit(self) -> None:
            claim.updated_at = datetime.now(UTC)

        async def rollback(self) -> None:
            return None

    class _EmptyGraph:
        async def aget_state(self, _cfg: object) -> SimpleNamespace:
            return SimpleNamespace(values={}, next=())

    class _FakeS3Client:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def put_object(self, **_kwargs: object) -> dict[str, object]:
            return {}

    monkeypatch.setattr(aioboto3.Session, "client", lambda *_a, **_kw: _FakeS3Client())
    import app.api.claims as claims_api

    monkeypatch.setattr(
        claims_api.process_claim_packet,
        "delay",
        lambda cid: SimpleNamespace(id=f"reprocess-{cid}"),
    )

    session_stub = _SessionStub()

    def _bind(val: object) -> Callable[[], object]:
        return lambda: val

    # 1. Stale expected_version -> 409 Conflict
    offline_settings = Settings(_env_file=None, inline_background_worker=False)
    app.dependency_overrides[get_current_user] = _bind(adjuster)
    app.dependency_overrides[get_db_session] = _bind(session_stub)
    app.dependency_overrides[get_hitl_graph] = _bind(_EmptyGraph())
    from app.core.config import get_settings

    app.dependency_overrides[get_settings] = _bind(offline_settings)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            stale_resp = await client.post(
                f"/api/v1/claims/{claim_id}/review",
                json={
                    "decision": "APPROVED",
                    "reviewer_notes": "Concurrent edit check",
                    "expected_version": 1,
                },
            )
            assert stale_resp.status_code == 409
            assert "modified by another adjuster" in stale_resp.json()["detail"]

            # 2. Matching expected_version=2 with NEEDS_ADDITIONAL_EVIDENCE -> 200 & version=3
            needs_resp = await client.post(
                f"/api/v1/claims/{claim_id}/review",
                json={
                    "decision": "NEEDS_ADDITIONAL_EVIDENCE",
                    "requested_evidence_notes": "Upload clearer rear-bumper photo and itemized receipt.",
                    "expected_version": 2,
                },
            )
            assert needs_resp.status_code == 200, needs_resp.text
            assert claim.status == ClaimStatus.NEEDS_ADDITIONAL_EVIDENCE
            assert claim.version == 3
            assert "rear-bumper photo" in (claim.requested_evidence_notes or "")

        # 3. Claimant uploads supplemental evidence -> returns PENDING & version=4
        app.dependency_overrides[get_current_user] = _bind(claimant)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            upload_resp = await client.post(
                f"/api/v1/claims/{claim_id}/evidence",
                files={"invoice_bill": ("supplement.pdf", b"%PDF-1.4 supplemental receipt", "application/pdf")},
            )
            assert upload_resp.status_code == 200, upload_resp.text
            status_payload = ClaimStatusResponse.model_validate(upload_resp.json())
            assert status_payload.status == ClaimStatus.PENDING
            assert status_payload.version == 4
            assert any(ev.event_type == "SUPPLEMENTAL_EVIDENCE_UPLOADED" for ev in outbox)
    finally:
        app.dependency_overrides.clear()


async def test_pii_redactor_masks_before_llm_and_preserves_postgres_payload() -> None:
    """Verify PII/PHI is masked prior to external LLM prompts without altering raw_text."""
    sensitive_text = (
        "Claimant Email: jane.doe@example.com\n"
        "Phone: +1-555-234-5678\n"
        "SSN: 123-45-6789\n"
        "Aadhaar: 2345 6789 0123\n"
        "PAN: ABCDE1234F\n"
        "Passport No: P9876543\n"
        "Line item: Bumper replacement $850.00"
    )
    res = redact_pii(sensitive_text)
    assert "jane.doe@example.com" not in res.redacted_text
    assert "+1-555-234-5678" not in res.redacted_text
    assert "123-45-6789" not in res.redacted_text
    assert "2345 6789 0123" not in res.redacted_text
    assert "ABCDE1234F" not in res.redacted_text
    assert "P9876543" not in res.redacted_text
    assert "[EMAIL_1]" in res.redacted_text
    assert "[PHONE_1]" in res.redacted_text
    assert "[GOV_ID_1]" in res.redacted_text
    assert res.redaction_count >= 6
    assert restore_pii(res.redacted_text, res.placeholder_map) == sensitive_text

    # Test DocumentExtractor.extract_invoice intercepts prompt content sent to Gemini client
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((40, 50), "Vendor: Apex Auto Care")
    page.insert_text((40, 70), "Contact: +1-555-234-5678 | Email: jane.doe@example.com")
    page.insert_text((40, 90), "Patient SSN: 123-45-6789 | PAN: ABCDE1234F")
    page.insert_text((40, 110), "Invoice Number: INV-2026-991")
    page.insert_text((40, 130), "Grand Total: $850.00")
    pdf_bytes = doc.tobytes()
    doc.close()

    captured_prompts: list[str] = []

    class _FakeModels:
        async def generate_content(self, **kwargs: object) -> SimpleNamespace:
            captured_prompts.append(str(kwargs.get("contents", "")))
            return SimpleNamespace(
                text='{"vendor_name":"Apex Auto Care","vendor_phone":"[PHONE_1]",'
                '"vendor_gst_or_tax_id":"27APEX1234","invoice_date":"2026-11-12",'
                '"line_items":[{"description":"Bumper Repair","quantity":1,"unit_price":850.0,"total":850.0}],'
                '"grand_total":850.0}'
            )

    class _FakeGenaiClient:
        def __init__(self, **_kwargs: object) -> None:
            self.aio = SimpleNamespace(models=_FakeModels())

    import app.services.extractors.document_extractor as doc_mod

    original_client = doc_mod.genai.Client
    doc_mod.genai.Client = _FakeGenaiClient  # type: ignore[misc]
    try:
        extractor = DocumentExtractor(settings=Settings(_env_file=None, gemini_api_key="test-key"))
        extracted = await extractor.extract_invoice(pdf_bytes)
    finally:
        doc_mod.genai.Client = original_client  # type: ignore[misc]

    assert len(captured_prompts) == 1
    sent_prompt = captured_prompts[0]
    assert "jane.doe@example.com" not in sent_prompt
    assert "+1-555-234-5678" not in sent_prompt
    assert "123-45-6789" not in sent_prompt
    assert "ABCDE1234F" not in sent_prompt
    assert "[EMAIL_1]" in sent_prompt
    assert "[PHONE_1]" in sent_prompt
    # Unmasked records are retained for PostgreSQL storage
    assert "jane.doe@example.com" in extracted.raw_text
    assert extracted.vendor_phone == "+1-555-234-5678"
    assert extracted.invoice_number == "INV-2026-991"


async def test_neo4j_duplicate_vendor_invoice_and_repeat_asset_claim() -> None:
    """Verify idempotent Neo4j checks for DUPLICATE_VENDOR_INVOICE and REPEAT_ASSET_CLAIM."""

    class _FakeResult:
        def __init__(self, rows: list[dict[str, object]]) -> None:
            self._rows = rows

        async def data(self) -> list[dict[str, object]]:
            return self._rows

    class _FakeTx:
        async def run(
            self,
            query: str,
            _params: dict[str, object] | None = None,
        ) -> _FakeResult:
            if query == DUPLICATE_VENDOR_INVOICE_CYPHER:
                return _FakeResult([{"matched_claim_id": "claim-prev-inv-01"}])
            if query == REPEAT_ASSET_CLAIM_CYPHER:
                return _FakeResult([{"prior_claim_id": "claim-prev-vin-01"}])
            raise AssertionError(f"Unexpected Cypher: {query}")

    class _FakeSession:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute_read(self, fn: Callable[[_FakeTx], object]) -> object:
            return await fn(_FakeTx())  # type: ignore[misc]

    driver = SimpleNamespace(session=lambda: _FakeSession(), close=lambda: None)

    inv_resp = await check_duplicate_vendor_invoice_impl(
        DuplicateVendorInvoiceRequest(
            exclude_claim_id="claim-curr-01",
            invoice_number="INV-9001",
            vendor_tax_id="GST-888",
        ),
        driver=driver,  # type: ignore[arg-type]
    )
    assert inv_resp.is_duplicate_found is True
    assert inv_resp.matched_claim_ids == ["claim-prev-inv-01"]

    asset_resp = await check_repeat_asset_claim_impl(
        RepeatAssetClaimRequest(
            exclude_claim_id="claim-curr-01",
            asset_identifier="1HGCM82633A004352",
        ),
        driver=driver,  # type: ignore[arg-type]
    )
    assert asset_resp.is_repeat_asset_found is True
    assert asset_resp.prior_claim_ids == ["claim-prev-vin-01"]


async def test_poison_pill_extraction_routes_to_failed_manual_triage_and_outbox() -> None:
    """Verify all-modality extraction failures transition to FAILED_MANUAL_TRIAGE + DEAD_LETTER outbox."""
    from app.schemas.enums import ArtifactType

    now = datetime.now(UTC)
    claim_id = uuid4()
    claim = Claim(
        id=claim_id,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.PENDING,
        claimant_id="claimant-poison@vericlaim.demo",
        created_at=now,
        updated_at=now,
        artifacts=[
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.DAMAGE_PHOTO,
                object_key="claims/poison/bad.jpg",
                original_filename="bad.jpg",
                content_type="image/jpeg",
                size_bytes=128,
                bucket="vericlaim-evidence",
                perceptual_hash=None,
                sha256_checksum="a" * 64,
                created_at=now,
            )
        ],
    )
    outbox_rows: list[OutboxEvent] = []

    class _FakeDbSession:
        async def scalar(self, _stmt: object) -> Claim | None:
            return claim

        def add(self, obj: object) -> None:
            if isinstance(obj, OutboxEvent):
                outbox_rows.append(obj)

        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_FakeDbSession]:
        yield _FakeDbSession()  # type: ignore[misc]

    class _BadStorage:
        async def get_object_bytes(self, _key: str) -> bytes:
            raise RuntimeError("Corrupt unreadable poison-pill artifact")

    result = await execute_claim_packet_pipeline(
        str(claim_id),
        session_scope_factory=_fake_scope,  # type: ignore[arg-type]
        storage_service=_BadStorage(),  # type: ignore[arg-type]
        strict_mode=False,
    )

    assert result.status == ClaimStatus.FAILED_MANUAL_TRIAGE
    assert claim.status == ClaimStatus.FAILED_MANUAL_TRIAGE
    assert any(
        ev.event_type == "POISON_PILL_EXTRACTION" and ev.status == "DEAD_LETTER"
        for ev in outbox_rows
    )
