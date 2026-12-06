from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pymupdf
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.auth import create_access_token
from app.core.config import Settings, get_settings
from app.core.database import get_db_session
from app.main import app
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.auth import UserPublic
from app.schemas.claim import ClaimDomain, ClaimStatus
from app.schemas.enums import UserRole
from app.services.audit_pdf import build_claim_audit_packet_pdf


def _sample_claim(*, claimant_id: str = "claimant-demo-01") -> Claim:
    now = datetime.now(timezone.utc)
    claim_id = uuid4()
    return Claim(
        id=claim_id,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.COMPLETED,
        claimant_id=claimant_id,
        policy_start_date="2026-01-01",
        fraud_score=0.72,
        unified_facts={
            "damage_assessment": {
                "damaged_parts": ["front bumper"],
                "severity": "MODERATE",
                "incident_type": "collision",
                "visual_anomalies": ["EXIF_METADATA_STRIPPED"],
                "confidence": 0.91,
                "exif_report": {
                    "has_exif": False,
                    "has_timestamp": False,
                    "is_stripped": True,
                    "is_edited_timestamp": False,
                    "flags": ["EXIF_METADATA_STRIPPED"],
                },
            },
            "invoice_extraction": {
                "vendor_name": "Metro Auto Body",
                "invoice_date": "2026-11-14",
                "line_items": [
                    {
                        "description": "Front Bumper Repair",
                        "quantity": 1.0,
                        "unit_price": 1800.0,
                        "total": 1800.0,
                    }
                ],
                "grand_total": 1800.0,
            },
            "voice_transcript": {
                "transcript_text": "My front bumper was hit in a parking lot.",
                "claimed_incident_date": "2026-11-12",
                "claimed_damaged_parts": ["front bumper"],
                "incident_summary": "Front bumper parking collision.",
            },
            "policy_hits": [
                {
                    "clause_id": "POL-1",
                    "policy_id": "POL-AUTO-01",
                    "page_number": 2,
                    "section_title": "Section 2 Collision Coverage",
                    "clause_text": "Covers physical impact damage up to $25,000 after $500 deductible.",
                    "coverage_limit": 25000.0,
                    "relevance_score": 0.94,
                    "is_exclusion": False,
                }
            ],
        },
        contradiction_report={
            "claim_id": str(claim_id),
            "contradictions": [
                {
                    "contradiction_type": "EVIDENCE_QUALITY_WARNING",
                    "severity": "LOW",
                    "severity_score": 0.0,
                    "title": "Evidence quality warning: missing EXIF metadata",
                    "description": "Missing EXIF metadata is an evidence-quality warning.",
                    "modalities": ["DAMAGE_PHOTO"],
                    "evidence": {},
                },
                {
                    "contradiction_type": "PROMPT_INJECTION",
                    "severity": "CRITICAL",
                    "severity_score": 0.0,
                    "title": "Security review flag: OWASP LLM01 prompt injection detected",
                    "description": "OWASP LLM01 flagged suspicious instruction override text.",
                    "modalities": ["INVOICE_BILL"],
                    "evidence": {},
                },
            ],
            "overall_severity_score": 0.72,
            "is_flagged": True,
            "security_risk_flag": True,
            "security_flags": ["OWASP_LLM01_DETECTED"],
            "graph_fraud_report": {
                "claim_id": str(claim_id),
                "duplicate_photo_matches": [],
                "collusion_signals": [
                    {
                        "entity_type": "vendor_name",
                        "identifier": "Metro Auto Body",
                        "related_claim_ids": ["c-1", "c-2"],
                        "claim_count": 3,
                        "distinct_claimant_count": 3,
                    }
                ],
            },
            "summary": "Flagged for audit.",
        },
        payout_breakdown={
            "claimed_amount": 1800.0,
            "excluded_items_total": 0.0,
            "eligible_after_exclusions": 1800.0,
            "depreciation_pct": 0.0,
            "depreciation_amount": 0.0,
            "after_depreciation": 1800.0,
            "deductible_applied": 500.0,
            "after_deductible": 1300.0,
            "coverage_cap": 25000.0,
            "cap_reduction": 0.0,
            "approved_payout": 1300.0,
        },
        investigation_report={
            "claim_id": str(claim_id),
            "domain": "AUTO",
            "decision_status": "HUMAN_APPROVED",
            "approved_payout": 1300.0,
            "fraud_score": 0.72,
            "retrieval_confidence": 0.94,
            "requires_human_review": True,
            "human_decision": "APPROVED",
            "security_risk_flag": True,
            "security_flags": ["OWASP_LLM01_DETECTED"],
            "audit_trail": [
                {
                    "node": "direct_adjuster_review",
                    "action": "record_provisional_settlement",
                    "timestamp": now.isoformat(),
                    "details": {
                        "reviewer_id": "adjuster@vericlaim.demo",
                        "notes": "Verified repair invoice and approved payout.",
                    },
                }
            ],
            "summary": "Approved by adjuster.",
            "generated_at": now.isoformat(),
        },
        artifacts=[],
        created_at=now,
        updated_at=now,
    )


def test_build_claim_audit_packet_pdf_renders_sections_and_sha256() -> None:
    """Verify PyMuPDF renders all audit sections and produces a tamper-evident SHA-256 hash."""
    claim = _sample_claim()
    packet = build_claim_audit_packet_pdf(claim)

    assert packet.filename == f"vericlaim-audit-{str(claim.id)[:8]}.pdf"
    assert len(packet.sha256_hash) == 64
    assert packet.pdf_bytes.startswith(b"%PDF")

    doc = pymupdf.open(stream=packet.pdf_bytes, filetype="pdf")
    full_text = "\n".join(page.get_text() for page in doc)
    doc.close()

    assert str(claim.id) in full_text
    assert "Metro Auto Body" in full_text
    assert "Section 2 Collision Coverage" in full_text
    assert "OWASP_LLM01_DETECTED" in full_text
    assert "HIGH_VENDOR_VELOCITY" in full_text or "Metro Auto Body across 3 claims" in full_text
    assert "HUMAN_APPROVED" in full_text
    assert "adjuster@vericlaim.demo" in full_text
    assert packet.sha256_hash in full_text

    # Mutating approved_payout changes the cryptographic hash
    tampered = _sample_claim()
    tampered.id = claim.id
    tampered.investigation_report = {
        **(claim.investigation_report or {}),
        "approved_payout": 9999.0,
    }
    tampered_packet = build_claim_audit_packet_pdf(tampered)
    assert tampered_packet.sha256_hash != packet.sha256_hash


@pytest.mark.asyncio
async def test_audit_packet_endpoint_enforces_jwt_and_rbac() -> None:
    """Verify GET /api/v1/claims/{claim_id}/audit-packet enforces JWT auth, RBAC, and PDF headers."""
    claim = _sample_claim(claimant_id="claimant-demo-01")
    settings = Settings(jwt_secret_key="test-audit-pdf-secret-key-at-least-32-bytes")

    class _SessionStub:
        async def scalar(self, _stmt: object) -> Claim | None:
            compiled = str(_stmt)
            if str(claim.id) in compiled or "claims" in compiled.lower():
                return claim
            return None

        async def scalars(self, _stmt: object) -> list[SettlementAuditRecord]:
            return []

    class _NotFoundSessionStub:
        async def scalar(self, _stmt: object) -> Claim | None:
            return None

    async def _override_db() -> AsyncIterator[_SessionStub]:
        yield _SessionStub()

    own_claimant = UserPublic(
        id=uuid4(),
        email="claimant@vericlaim.demo",
        full_name="Demo Claimant",
        role=UserRole.CLAIMANT,
        claimant_id="claimant-demo-01",
    )
    other_claimant = UserPublic(
        id=uuid4(),
        email="other@example.com",
        full_name="Other Claimant",
        role=UserRole.CLAIMANT,
        claimant_id="other-claimant",
    )
    adjuster = UserPublic(
        id=uuid4(),
        email="adjuster@vericlaim.demo",
        full_name="Demo Adjuster",
        role=UserRole.ADJUSTER,
        claimant_id=None,
    )

    own_token = create_access_token(own_claimant, settings=settings)
    other_token = create_access_token(other_claimant, settings=settings)
    adjuster_token = create_access_token(adjuster, settings=settings)

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Unauthenticated -> 401
            unauth = await client.get(f"/api/v1/claims/{claim.id}/audit-packet")
            assert unauth.status_code == 401

            # 2. Other claimant -> 403 Forbidden
            forbidden = await client.get(
                f"/api/v1/claims/{claim.id}/audit-packet",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            assert forbidden.status_code == 403

            # 3. Owning claimant -> 200 PDF
            own_resp = await client.get(
                f"/api/v1/claims/{claim.id}/audit-packet",
                headers={"Authorization": f"Bearer {own_token}"},
            )
            assert own_resp.status_code == 200
            assert own_resp.headers["content-type"] == "application/pdf"
            assert (
                f'filename="vericlaim-audit-{str(claim.id)[:8]}.pdf"'
                in own_resp.headers["content-disposition"]
            )
            assert own_resp.content.startswith(b"%PDF")
            assert len(own_resp.headers.get("x-audit-payload-sha256", "")) == 64

            # 4. Adjuster -> 200 PDF
            adj_resp = await client.get(
                f"/api/v1/claims/{claim.id}/audit-packet",
                headers={"Authorization": f"Bearer {adjuster_token}"},
            )
            assert adj_resp.status_code == 200
            assert adj_resp.content.startswith(b"%PDF")

            # 5. Missing claim -> 404
            async def _override_missing() -> AsyncIterator[_NotFoundSessionStub]:
                yield _NotFoundSessionStub()

            app.dependency_overrides[get_db_session] = _override_missing
            missing = await client.get(
                f"/api/v1/claims/{uuid4()}/audit-packet",
                headers={"Authorization": f"Bearer {adjuster_token}"},
            )
            assert missing.status_code == 404
    finally:
        app.dependency_overrides.clear()
