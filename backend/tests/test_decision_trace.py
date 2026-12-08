"""Tests for 5-stage Evidence-to-Decision trace, fraud score attribution, and SHA-256 audit verification."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

import pymupdf
from httpx import ASGITransport, AsyncClient

from app.api.claims import _build_decision_trace, _build_fraud_score_breakdown
from app.core.auth import get_current_user
from app.core.database import get_db_session
from app.main import app
from app.models.claim import Claim, EvidenceItem, SettlementAuditRecord
from app.schemas.agent import (
    AuditTrailEntry,
    EvidenceInvestigationReport,
    PolicyCitation,
)
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    ArtifactType,
    AuditVerificationResponse,
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
)
from app.schemas.enums import UserRole
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    ContradictionSeverity,
    ContradictionType,
    DamageAssessment,
    DamageSeverity,
    DuplicatePhotoMatch,
    ExifMetadataReport,
    GraphFraudReport,
    InvoiceExtraction,
    InvoiceLineItem,
    PolicyClauseHit,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.schemas.mcp_tools import (
    DeterministicPayoutResponse,
    ProvisionalSettlementResponse,
)
from app.services.audit_pdf import build_claim_audit_packet_pdf

_EXPECTED_STAGE_KEYS = [
    "UPLOADED_EVIDENCE",
    "EXTRACTED_INFORMATION",
    "VERIFICATION_CONTRADICTIONS",
    "RECOMMENDED_DECISION",
    "HUMAN_ADJUSTER_DECISION",
]


def _make_pending_claim() -> Claim:
    now = datetime.now(UTC)
    cid = uuid4()
    return Claim(
        id=cid,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.PENDING,
        claimant_id="claimant@vericlaim.demo",
        policy_start_date="2026-01-01",
        currency_code="USD",
        region_code="US",
        version=1,
        created_at=now,
        updated_at=now,
        artifacts=[
            EvidenceItem(
                id=uuid4(),
                claim_id=cid,
                artifact_type=ArtifactType.DAMAGE_PHOTO,
                original_filename="bumper.jpg",
                content_type="image/jpeg",
                size_bytes=2048,
                bucket="vericlaim-evidence",
                object_key="claims/trace/bumper.jpg",
                sha256_checksum="a" * 64,
                perceptual_hash="f0f0f0f0f0f0f0f0",
                created_at=now,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=cid,
                artifact_type=ArtifactType.INVOICE_BILL,
                original_filename="invoice.pdf",
                content_type="application/pdf",
                size_bytes=4096,
                bucket="vericlaim-evidence",
                object_key="claims/trace/invoice.pdf",
                sha256_checksum="b" * 64,
                perceptual_hash=None,
                created_at=now,
            ),
        ],
    )


def _make_resolved_claim_with_signals() -> tuple[Claim, SettlementAuditRecord]:
    now = datetime.now(UTC)
    cid = uuid4()
    audit_id = uuid4()
    findings = [
        ContradictionFinding(
            contradiction_type=ContradictionType.VISUAL_INVOICE_MISMATCH,
            severity=ContradictionSeverity.HIGH,
            severity_score=0.85,
            title="Visual damage conflicts with billed transmission assembly",
            description="Photo shows minor bumper scuff while invoice bills transmission rebuild.",
            modalities=["DAMAGE_PHOTO", "INVOICE_BILL"],
        ),
        ContradictionFinding(
            contradiction_type=ContradictionType.DUPLICATE_VENDOR_INVOICE,
            severity=ContradictionSeverity.HIGH,
            severity_score=0.88,
            title="Duplicate vendor invoice number across claims",
            description="Vendor invoice GST-99:INV-100 appears on multiple claims.",
            modalities=["INVOICE_BILL", "EVIDENCE_GRAPH"],
        ),
        ContradictionFinding(
            contradiction_type=ContradictionType.EARLY_POLICY_INCEPTION_CLAIM,
            severity=ContradictionSeverity.MEDIUM,
            severity_score=0.55,
            title="Claim filed within 30 days of policy inception",
            description="Claim filed 12 days after policy start date.",
            modalities=["POLICY_PDF"],
        ),
        ContradictionFinding(
            contradiction_type=ContradictionType.EVIDENCE_QUALITY_WARNING,
            severity=ContradictionSeverity.LOW,
            severity_score=0.0,
            title="Evidence quality warning: missing EXIF metadata",
            description="Stripped EXIF is an evidence quality warning, not fraud proof.",
            modalities=["DAMAGE_PHOTO"],
        ),
        ContradictionFinding(
            contradiction_type=ContradictionType.PROMPT_INJECTION,
            severity=ContradictionSeverity.CRITICAL,
            severity_score=0.0,
            title="Security review flag: OWASP LLM01 prompt injection detected",
            description="Malicious instruction isolated from fraud score.",
            modalities=["INVOICE_BILL"],
        ),
    ]
    fraud_score = 0.96
    payout = DeterministicPayoutResponse(
        claimed_amount=1850.0,
        excluded_items_total=0.0,
        eligible_after_exclusions=1850.0,
        depreciation_pct=0.0,
        depreciation_amount=0.0,
        after_depreciation=1850.0,
        deductible_applied=500.0,
        after_deductible=1350.0,
        coverage_cap=25000.0,
        cap_reduction=0.0,
        approved_payout=1350.0,
        currency_code="USD",
    )
    facts = UnifiedClaimFacts(
        claim_id=cid,
        currency_code="USD",
        region_code="US",
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MINOR,
            incident_type="collision",
            confidence=0.92,
            exif_report=ExifMetadataReport(
                has_exif=False,
                has_timestamp=False,
                is_stripped=True,
                is_edited_timestamp=False,
            ),
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Metro Auto Repair",
            invoice_number="INV-100",
            grand_total=1850.0,
            line_items=[
                InvoiceLineItem(
                    description="Front bumper repair",
                    quantity=1,
                    unit_price=1850.0,
                    total=1850.0,
                )
            ],
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="Low-speed parking scrape on front bumper.",
            claimed_incident_date="2026-11-12",
            claimed_damaged_parts=["front bumper"],
            incident_summary="Front bumper parking scrape.",
        ),
        policy_hits=[
            PolicyClauseHit(
                clause_id="clause-1",
                policy_id="POL-TRACE-1",
                page_number=2,
                section_title="Collision Coverage",
                clause_text="Covers bumper collision up to $25,000 minus $500 deductible.",
                coverage_limit=25000.0,
                relevance_score=0.94,
            )
        ],
    )
    graph_report = GraphFraudReport(
        claim_id=str(cid),
        duplicate_photo_matches=[
            DuplicatePhotoMatch(
                matched_claim_id="prior-claim-1",
                current_phash="aaaa",
                matched_phash="aaaa",
                hamming_distance=0,
            )
        ],
    )
    contradiction_report = ContradictionReport(
        claim_id=cid,
        contradictions=findings,
        overall_severity_score=fraud_score,
        is_flagged=True,
        security_risk_flag=True,
        security_flags=["OWASP_LLM01_DETECTED"],
        graph_fraud_report=graph_report,
        summary="Flagged for mismatch, duplicate invoice, and OWASP LLM01 security guard.",
    )

    idem_key = f"{cid}:finalize_settlement"
    audit_notes = (
        f"Decision=HUMAN_APPROVED; reviewer_id=adjuster@vericlaim.demo "
        f"[idempotency_key={idem_key}]"
    )
    canonical = f"{idem_key}|{cid}|1350.00|HUMAN_APPROVED|{audit_notes}"
    record_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    audit_record = SettlementAuditRecord(
        id=audit_id,
        claim_id=cid,
        approved_amount=1350.0,
        status="HUMAN_APPROVED",
        audit_notes=audit_notes,
        record_hash=record_hash,
        created_at=now,
    )
    investigation_report = EvidenceInvestigationReport(
        claim_id=cid,
        domain=ClaimDomain.AUTO,
        decision_status="HUMAN_APPROVED",
        approved_payout=1350.0,
        fraud_score=fraud_score,
        retrieval_confidence=0.94,
        requires_human_review=True,
        human_decision="APPROVED",
        security_risk_flag=True,
        security_flags=["OWASP_LLM01_DETECTED"],
        policy_citations=[
            PolicyCitation(
                clause_id="clause-1",
                policy_id="POL-TRACE-1",
                page_number=2,
                section_title="Collision Coverage",
                relevance_score=0.94,
                coverage_limit=25000.0,
            )
        ],
        contradictions=findings,
        payout_breakdown=payout,
        settlement_audit=ProvisionalSettlementResponse(
            audit_id=audit_id,
            claim_id=cid,
            approved_amount=1350.0,
            status="HUMAN_APPROVED",
            audit_notes=audit_notes,
            record_hash=record_hash,
            recorded_at=now,
        ),
        audit_trail=[
            AuditTrailEntry(
                node="hitl_gate_node",
                action="human_review_resumed",
                timestamp=now,
                details={"reviewer_id": "adjuster@vericlaim.demo"},
            )
        ],
        summary="Resolved by adjuster.",
        generated_at=now,
    )
    claim = Claim(
        id=cid,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.COMPLETED,
        claimant_id="claimant@vericlaim.demo",
        policy_start_date="2026-11-01",
        currency_code="USD",
        region_code="US",
        version=2,
        unified_facts=facts.model_dump(mode="json"),
        contradiction_report=contradiction_report.model_dump(mode="json"),
        fraud_score=fraud_score,
        payout_breakdown=payout.model_dump(mode="json"),
        investigation_report=investigation_report.model_dump(mode="json"),
        created_at=now,
        updated_at=now,
        artifacts=[],
    )
    return claim, audit_record


def test_five_stage_decision_trace_pending_and_resolved() -> None:
    """Verify all 5 trace stages are ordered properly for both pending and resolved claims."""
    pending_claim = _make_pending_claim()
    pending_trace = _build_decision_trace(pending_claim)
    assert [s.stage_number for s in pending_trace] == [1, 2, 3, 4, 5]
    assert [s.stage_key for s in pending_trace] == _EXPECTED_STAGE_KEYS
    assert pending_trace[0].status == "COMPLETED"
    assert all(s.status == "PENDING" for s in pending_trace[1:])

    resolved_claim, audit_record = _make_resolved_claim_with_signals()
    resolved_trace = _build_decision_trace(resolved_claim)
    assert [s.stage_number for s in resolved_trace] == [1, 2, 3, 4, 5]
    assert [s.stage_key for s in resolved_trace] == _EXPECTED_STAGE_KEYS
    assert resolved_trace[2].status == "FLAGGED"
    assert resolved_trace[3].status == "FLAGGED"
    assert resolved_trace[4].status == "COMPLETED"
    assert any("adjuster@vericlaim.demo" in h for h in resolved_trace[4].highlights)

    # Audit PDF also embeds the 5-Stage Evidence-to-Decision Lineage summary
    packet = build_claim_audit_packet_pdf(resolved_claim, audit_records=[audit_record])
    doc = pymupdf.open(stream=packet.pdf_bytes, filetype="pdf")
    pdf_text = "\n".join(p.get_text("text") for p in doc)
    doc.close()
    assert "5-STAGE EVIDENCE-TO-DECISION LINEAGE" in pdf_text
    assert "Uploaded Evidence" in pdf_text
    assert "Human Adjuster Decision" in pdf_text


def test_fraud_score_breakdown_attribution_and_zero_weight_isolation() -> None:
    """Verify fraud_score_breakdown sums to fraud_score while EXIF and Prompt Injection remain 0.0."""
    resolved_claim, _ = _make_resolved_claim_with_signals()
    breakdown = _build_fraud_score_breakdown(resolved_claim)

    assert round(sum(comp.weight_delta for comp in breakdown), 4) == 0.96

    quality_items = [c for c in breakdown if c.category == "EVIDENCE_QUALITY"]
    security_items = [c for c in breakdown if c.category == "SECURITY_GUARD"]
    actuarial_items = [c for c in breakdown if c.category == "ACTUARIAL_RISK"]

    assert len(quality_items) == 1
    assert quality_items[0].weight_delta == 0.0
    assert len(security_items) == 1
    assert security_items[0].weight_delta == 0.0
    assert any(c.weight_delta > 0.0 for c in actuarial_items)


async def test_verify_audit_endpoint_and_claim_status_response_trace() -> None:
    """Verify GET /{claim_id} includes trace/breakdown and /verify-audit verifies SHA-256."""
    resolved_claim, audit_record = _make_resolved_claim_with_signals()
    owner = UserPublic(
        id=uuid4(),
        email="claimant@vericlaim.demo",
        role=UserRole.CLAIMANT,
        full_name="Owner Claimant",
        claimant_id="claimant@vericlaim.demo",
    )
    other_claimant = UserPublic(
        id=uuid4(),
        email="other@vericlaim.demo",
        role=UserRole.CLAIMANT,
        full_name="Other Claimant",
        claimant_id="other@vericlaim.demo",
    )

    class _ScalarIter:
        def __init__(self, rows: list[SettlementAuditRecord]) -> None:
            self._rows = rows

        def __iter__(self):
            return iter(self._rows)

    class _FakeDbSession:
        def __init__(self, records: list[SettlementAuditRecord]) -> None:
            self._records = records

        async def scalar(self, _stmt: object) -> Claim | None:
            return resolved_claim

        async def scalars(self, _stmt: object) -> _ScalarIter:
            return _ScalarIter(self._records)

    def _bind(val: object) -> Callable[[], object]:
        return lambda: val

    app.dependency_overrides[get_current_user] = _bind(owner)
    app.dependency_overrides[get_db_session] = _bind(_FakeDbSession([audit_record]))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. GET /api/v1/claims/{claim_id} returns 5-stage trace & fraud attribution
            claim_resp = await client.get(f"/api/v1/claims/{resolved_claim.id}")
            assert claim_resp.status_code == 200, claim_resp.text
            status_data = ClaimStatusResponse.model_validate(claim_resp.json())
            assert [s.stage_key for s in status_data.decision_trace] == _EXPECTED_STAGE_KEYS
            assert round(sum(c.weight_delta for c in status_data.fraud_score_breakdown), 4) == 0.96

            # 2. GET /api/v1/claims/{claim_id}/verify-audit -> verified: True & 64-char hex digest
            verify_resp = await client.get(f"/api/v1/claims/{resolved_claim.id}/verify-audit")
            assert verify_resp.status_code == 200, verify_resp.text
            verified = AuditVerificationResponse.model_validate(verify_resp.json())
            assert verified.claim_id == str(resolved_claim.id)
            assert verified.verified is True
            assert verified.algorithm == "SHA-256"
            assert len(verified.sha256_digest) == 64
            assert all(ch in "0123456789abcdef" for ch in verified.sha256_digest)

            # 3. Other claimant gets 403 Forbidden
            app.dependency_overrides[get_current_user] = _bind(other_claimant)
            forbidden_resp = await client.get(f"/api/v1/claims/{resolved_claim.id}/verify-audit")
            assert forbidden_resp.status_code == 403

            # 4. Tampered audit record flips verified to False
            tampered_record = SettlementAuditRecord(
                id=audit_record.id,
                claim_id=audit_record.claim_id,
                approved_amount=99999.0,
                status=audit_record.status,
                audit_notes=audit_record.audit_notes,
                record_hash=audit_record.record_hash,
                created_at=audit_record.created_at,
            )
            app.dependency_overrides[get_current_user] = _bind(owner)
            app.dependency_overrides[get_db_session] = _bind(_FakeDbSession([tampered_record]))
            tampered_resp = await client.get(f"/api/v1/claims/{resolved_claim.id}/verify-audit")
            assert tampered_resp.status_code == 200
            tampered_result = AuditVerificationResponse.model_validate(tampered_resp.json())
            assert tampered_result.verified is False
    finally:
        app.dependency_overrides.clear()
