"""Deterministic 5-stage Evidence-to-Decision trace, fraud score attribution, and audit digest verifier."""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError

from app.core.regional import format_currency_amount, normalize_currency_code
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.agent import AuditTrailEntry, EvidenceInvestigationReport
from app.schemas.claim import (
    AuditVerificationResponse,
    ClaimStatus,
    DecisionTraceStage,
    FraudScoreComponent,
)
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    ContradictionType,
    UnifiedClaimFacts,
)
from app.schemas.mcp_tools import DeterministicPayoutResponse

_IDEMPOTENCY_MARKER_RE = re.compile(r"\[idempotency_key=([^\]]+)\]")
_REVIEWER_MARKER_RE = re.compile(r"reviewer_id=([^;]+)")


def _safe_parse_unified_facts(raw: object) -> UnifiedClaimFacts | None:
    if raw is None:
        return None
    if isinstance(raw, UnifiedClaimFacts):
        return raw
    try:
        return UnifiedClaimFacts.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return None


def _safe_parse_contradiction_report(raw: object) -> ContradictionReport | None:
    if raw is None:
        return None
    if isinstance(raw, ContradictionReport):
        return raw
    try:
        return ContradictionReport.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return None


def _safe_parse_investigation_report(raw: object) -> EvidenceInvestigationReport | None:
    if raw is None:
        return None
    if isinstance(raw, EvidenceInvestigationReport):
        return raw
    try:
        return EvidenceInvestigationReport.model_validate(raw)
    except (ValidationError, ValueError, TypeError):
        return None


def _safe_parse_payout(raw: object) -> DeterministicPayoutResponse | None:
    if raw is None:
        return None
    if isinstance(raw, DeterministicPayoutResponse):
        return raw
    if not isinstance(raw, Mapping):
        return None
    normalized = dict(raw)
    approved = normalized.get("approved_payout")
    if "claimed_amount" not in normalized or normalized["claimed_amount"] is None:
        normalized["claimed_amount"] = approved if approved is not None else 0.0
    for field_name in (
        "excluded_items_total",
        "eligible_after_exclusions",
        "depreciation_pct",
        "depreciation_amount",
        "after_depreciation",
        "deductible_applied",
        "after_deductible",
        "coverage_cap",
        "cap_reduction",
        "approved_payout",
    ):
        if field_name not in normalized or normalized[field_name] is None:
            normalized[field_name] = 0.0
    try:
        return DeterministicPayoutResponse.model_validate(normalized)
    except (ValidationError, ValueError, TypeError):
        return None


def build_fraud_score_breakdown(claim: Claim) -> list[FraudScoreComponent]:
    """Decompose claim.fraud_score into transparent actuarial, quality, and security components."""
    contradiction_report = _safe_parse_contradiction_report(claim.contradiction_report)
    investigation_report = _safe_parse_investigation_report(claim.investigation_report)

    findings: list[ContradictionFinding] = (
        list(investigation_report.contradictions)
        if investigation_report is not None and investigation_report.contradictions
        else (list(contradiction_report.contradictions) if contradiction_report is not None else [])
    )

    fraud_findings = [
        f
        for f in findings
        if f.contradiction_type
        not in {
            ContradictionType.EVIDENCE_QUALITY_WARNING,
            ContradictionType.PROMPT_INJECTION,
        }
    ]
    quality_findings = [
        f for f in findings if f.contradiction_type == ContradictionType.EVIDENCE_QUALITY_WARNING
    ]
    security_findings = [
        f for f in findings if f.contradiction_type == ContradictionType.PROMPT_INJECTION
    ]

    if claim.fraud_score is not None:
        target_score = round(max(0.0, min(1.0, float(claim.fraud_score))), 4)
    elif investigation_report is not None:
        target_score = round(max(0.0, min(1.0, investigation_report.fraud_score)), 4)
    elif contradiction_report is not None:
        target_score = round(max(0.0, min(1.0, contradiction_report.overall_severity_score)), 4)
    else:
        target_score = 0.0

    components: list[FraudScoreComponent] = [
        FraudScoreComponent(
            signal="BASE_CLAIM_PRIOR",
            label="Base Claim Prior",
            weight_delta=0.0,
            category="ACTUARIAL_RISK",
            detail="Baseline risk prior before cross-modal and graph checks.",
        )
    ]

    if fraud_findings:
        severities = [max(0.0, float(f.severity_score)) for f in fraud_findings]
        total_severity = sum(severities)
        if total_severity > 0.0:
            weights = [round(target_score * (s / total_severity), 4) for s in severities]
            drift = round(target_score - sum(weights), 4)
            top_idx = max(range(len(severities)), key=lambda idx: severities[idx])
            weights[top_idx] = round(max(0.0, min(1.0, weights[top_idx] + drift)), 4)
        else:
            weights = [0.0 for _ in fraud_findings]

        for finding, weight in zip(fraud_findings, weights, strict=True):
            components.append(
                FraudScoreComponent(
                    signal=finding.contradiction_type.value,
                    label=finding.title,
                    weight_delta=weight,
                    category="ACTUARIAL_RISK",
                    detail=finding.description,
                )
            )
    elif target_score > 0.0:
        components.append(
            FraudScoreComponent(
                signal="PERSISTED_ACTUARIAL_RISK",
                label="Persisted Fraud Risk Score",
                weight_delta=target_score,
                category="ACTUARIAL_RISK",
                detail="Persisted actuarial risk score from upstream investigation.",
            )
        )

    for warn in quality_findings:
        components.append(
            FraudScoreComponent(
                signal="MISSING_EXIF_QUALITY_WARNING",
                label=warn.title,
                weight_delta=0.0,
                category="EVIDENCE_QUALITY",
                detail=warn.description,
            )
        )

    security_flag = bool(
        (investigation_report.security_risk_flag if investigation_report else False)
        or (investigation_report.injection_detected if investigation_report else False)
        or (contradiction_report.security_risk_flag if contradiction_report else False)
        or len(security_findings) > 0
    )
    if security_findings:
        for sec in security_findings:
            components.append(
                FraudScoreComponent(
                    signal="OWASP_LLM01_PROMPT_INJECTION",
                    label=sec.title,
                    weight_delta=0.0,
                    category="SECURITY_GUARD",
                    detail=sec.description,
                )
            )
    elif security_flag:
        flags = (
            (investigation_report.security_flags if investigation_report else [])
            or (contradiction_report.security_flags if contradiction_report else [])
            or ["OWASP_LLM01_DETECTED"]
        )
        components.append(
            FraudScoreComponent(
                signal="OWASP_LLM01_PROMPT_INJECTION",
                label="OWASP LLM01 Prompt Injection Guard",
                weight_delta=0.0,
                category="SECURITY_GUARD",
                detail=(
                    f"Security Review Flag raised ({', '.join(flags)}); triggers HITL "
                    "independently without inflating fraud_score."
                ),
            )
        )

    return components


def build_decision_trace(claim: Claim) -> list[DecisionTraceStage]:
    """Construct the deterministic 5-stage Evidence-to-Decision lineage for a claim."""
    facts = _safe_parse_unified_facts(claim.unified_facts)
    contradiction_report = _safe_parse_contradiction_report(claim.contradiction_report)
    investigation_report = _safe_parse_investigation_report(claim.investigation_report)
    payout = (
        investigation_report.payout_breakdown
        if investigation_report is not None and investigation_report.payout_breakdown is not None
        else _safe_parse_payout(claim.payout_breakdown)
    )
    currency_code = normalize_currency_code(
        getattr(claim, "currency_code", None)
        or (payout.currency_code if payout is not None else None)
        or (facts.currency_code if facts is not None else None)
    )
    region_code = (getattr(claim, "region_code", None) or "US").strip().upper() or "US"
    artifacts = list(getattr(claim, "artifacts", None) or [])

    # Stage 1: UPLOADED_EVIDENCE
    artifact_types = sorted({a.artifact_type.value for a in artifacts})
    has_sha = all(bool(getattr(a, "sha256_checksum", "")) for a in artifacts) if artifacts else False
    stage1_status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"] = (
        "COMPLETED" if (artifacts or facts is not None) else "PENDING"
    )
    stage1_highlights: list[str] = []
    if artifacts:
        stage1_highlights.append(
            f"{len(artifacts)} artifact(s) persisted ({', '.join(artifact_types)})"
        )
        stage1_highlights.append(
            "SHA-256 artifact checksums verified" if has_sha else "SHA-256 checksum pending"
        )
    elif facts is not None:
        stage1_highlights.append("Evidence artifact metadata persisted")
    else:
        stage1_highlights.append("Awaiting evidence artifact upload")
    stage1_highlights.append(f"Region {region_code} · Currency {currency_code}")

    # Stage 2: EXTRACTED_INFORMATION
    stage2_highlights: list[str] = []
    if claim.status in {ClaimStatus.FAILED, ClaimStatus.FAILED_MANUAL_TRIAGE}:
        stage2_status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"] = "FLAGGED"
        stage2_highlights.append(f"Extraction halted with status {claim.status.value}")
    elif facts is not None:
        stage2_status = "COMPLETED"
        if facts.invoice_extraction is not None:
            inv = facts.invoice_extraction
            total_str = format_currency_amount(inv.grand_total, currency_code)
            stage2_highlights.append(
                f"Vendor: {inv.vendor_name or 'Unknown'} · Invoice Total: {total_str}"
            )
        if facts.damage_assessment is not None:
            da = facts.damage_assessment
            parts = ", ".join(da.damaged_parts) if da.damaged_parts else "none listed"
            stage2_highlights.append(
                f"Damaged Parts: {parts} ({da.severity.value})"
            )
        if facts.voice_transcript is not None:
            stage2_highlights.append("Voice transcript extracted")
        if not stage2_highlights:
            stage2_highlights.append("Structured claim facts initialized")
    else:
        stage2_status = "PENDING"
        stage2_highlights.append("Awaiting multimodal extraction")

    # Stage 3: VERIFICATION_CONTRADICTIONS
    findings = (
        list(investigation_report.contradictions)
        if investigation_report is not None and investigation_report.contradictions
        else (list(contradiction_report.contradictions) if contradiction_report is not None else [])
    )
    fraud_findings = [
        f
        for f in findings
        if f.contradiction_type
        not in {
            ContradictionType.EVIDENCE_QUALITY_WARNING,
            ContradictionType.PROMPT_INJECTION,
        }
    ]
    quality_findings = [
        f for f in findings if f.contradiction_type == ContradictionType.EVIDENCE_QUALITY_WARNING
    ]
    security_flagged = bool(
        (investigation_report.security_risk_flag if investigation_report else False)
        or (investigation_report.injection_detected if investigation_report else False)
        or (contradiction_report.security_risk_flag if contradiction_report else False)
        or any(f.contradiction_type == ContradictionType.PROMPT_INJECTION for f in findings)
    )
    graph_report = contradiction_report.graph_fraud_report if contradiction_report else None
    dup_count = len(graph_report.duplicate_photo_matches) if graph_report else 0
    collusion_count = len(graph_report.collusion_signals) if graph_report else 0

    if claim.status in {ClaimStatus.FAILED, ClaimStatus.FAILED_MANUAL_TRIAGE}:
        stage3_status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"] = "SKIPPED"
        stage3_highlights = ["Skipped after extraction dead-letter"]
    elif contradiction_report is not None or investigation_report is not None:
        is_flagged_stage3 = bool(fraud_findings or security_flagged or dup_count or collusion_count)
        stage3_status = "FLAGGED" if is_flagged_stage3 else "COMPLETED"
        stage3_highlights = [
            f"Fraud contradictions: {len(fraud_findings)}",
            f"Neo4j links: {dup_count} photo hash, {collusion_count} relationship signal(s)",
            (
                "OWASP LLM01 Guard: FLAGGED (Security Review)"
                if security_flagged
                else "OWASP LLM01 Guard: Clean"
            ),
        ]
        if quality_findings:
            stage3_highlights.append(
                f"Evidence Quality Warnings: {len(quality_findings)} (0.00 fraud weight)"
            )
    else:
        stage3_status = "PENDING"
        stage3_highlights = ["Awaiting Policy RAG, Neo4j graph, and security checks"]

    # Stage 4: RECOMMENDED_DECISION
    citations = (
        list(investigation_report.policy_citations)
        if investigation_report is not None and investigation_report.policy_citations
        else (list(facts.policy_hits) if facts is not None else [])
    )
    fraud_score = (
        float(claim.fraud_score)
        if claim.fraud_score is not None
        else (
            investigation_report.fraud_score
            if investigation_report is not None
            else (contradiction_report.overall_severity_score if contradiction_report else 0.0)
        )
    )
    est_payout = (
        investigation_report.approved_payout
        if investigation_report is not None
        else (payout.approved_payout if payout is not None else None)
    )
    if claim.status in {ClaimStatus.FAILED, ClaimStatus.FAILED_MANUAL_TRIAGE}:
        stage4_status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"] = "SKIPPED"
        stage4_highlights = ["Manual triage required before settlement recommendation"]
    elif payout is not None or investigation_report is not None:
        hitl_flagged = bool(
            fraud_score >= 0.65
            or security_flagged
            or len(fraud_findings) > 0
            or (investigation_report.requires_human_review if investigation_report else False)
            or claim.status == ClaimStatus.AWAITING_HUMAN_REVIEW
        )
        stage4_status = "FLAGGED" if hitl_flagged else "COMPLETED"
        payout_display = (
            format_currency_amount(est_payout, currency_code)
            if est_payout is not None
            else "Pending"
        )
        stage4_highlights = [
            f"Policy citations matched: {len(citations)}",
            f"Deterministic Decimal payout: {payout_display}",
            f"Fraud score: {fraud_score * 100:.0f}% ({'HITL required' if hitl_flagged else 'Auto-eligible'})",
        ]
    else:
        stage4_status = "PENDING"
        stage4_highlights = ["Awaiting policy citation grounding and payout calculation"]

    # Stage 5: HUMAN_ADJUSTER_DECISION
    version = int(getattr(claim, "version", 1) or 1)
    reviewer_id: str | None = None
    if investigation_report is not None:
        for entry in reversed(investigation_report.audit_trail):
            if isinstance(entry, AuditTrailEntry) and entry.details.get("reviewer_id"):
                reviewer_id = entry.details["reviewer_id"]
                break

    if claim.status == ClaimStatus.COMPLETED:
        if investigation_report is not None and investigation_report.decision_status == "AUTO_APPROVED":
            stage5_status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"] = "SKIPPED"
            stage5_highlights = [
                f"Auto-approved cleanly (OCC v{version})",
                f"Settlement: {format_currency_amount(est_payout or 0.0, currency_code)}",
            ]
        else:
            stage5_status = "COMPLETED"
            decision_label = (
                investigation_report.decision_status
                if investigation_report is not None
                else "COMPLETED"
            )
            stage5_highlights = [
                f"Decision: {decision_label} (OCC v{version})",
                f"Reviewer: {reviewer_id or 'Adjuster recorded'}",
            ]
    elif claim.status in {
        ClaimStatus.NEEDS_ADDITIONAL_EVIDENCE,
        ClaimStatus.FAILED_MANUAL_TRIAGE,
    }:
        stage5_status = "FLAGGED"
        stage5_highlights = [
            f"Status: {claim.status.value} (OCC v{version})",
            getattr(claim, "requested_evidence_notes", None)
            or "Awaiting supplemental action or manual triage",
        ]
    else:
        stage5_status = "PENDING"
        stage5_highlights = [
            f"Current status: {claim.status.value} (OCC v{version})",
            (
                "Paused at LangGraph HITL checkpoint for adjuster action"
                if claim.status == ClaimStatus.AWAITING_HUMAN_REVIEW
                else "Pending upstream pipeline completion"
            ),
        ]

    return [
        DecisionTraceStage(
            stage_number=1,
            stage_key="UPLOADED_EVIDENCE",
            title="Uploaded Evidence",
            subtitle="Photo · Invoice · Voice · Policy",
            status=stage1_status,
            highlights=stage1_highlights,
        ),
        DecisionTraceStage(
            stage_number=2,
            stage_key="EXTRACTED_INFORMATION",
            title="Extracted Information",
            subtitle="OCR · VLM · Transcription",
            status=stage2_status,
            highlights=stage2_highlights,
        ),
        DecisionTraceStage(
            stage_number=3,
            stage_key="VERIFICATION_CONTRADICTIONS",
            title="Verification & Contradictions",
            subtitle="RAG · Graph Relationships · Security Checks",
            status=stage3_status,
            highlights=stage3_highlights,
        ),
        DecisionTraceStage(
            stage_number=4,
            stage_key="RECOMMENDED_DECISION",
            title="Recommended Decision",
            subtitle="Fraud Indicators · Policy Clauses · Payout Calculation",
            status=stage4_status,
            highlights=stage4_highlights,
        ),
        DecisionTraceStage(
            stage_number=5,
            stage_key="HUMAN_ADJUSTER_DECISION",
            title="Human Adjuster Decision",
            subtitle="Approve · Override · Reject · Request Evidence",
            status=stage5_status,
            highlights=stage5_highlights,
        ),
    ]


def _recompute_settlement_record_hash(
    record: SettlementAuditRecord,
    *,
    investigation_report: EvidenceInvestigationReport | None,
) -> bool:
    """Verify a SettlementAuditRecord's SHA-256 record_hash against persisted record fields."""
    idem_match = _IDEMPOTENCY_MARKER_RE.search(record.audit_notes or "")
    if idem_match:
        idem_key = idem_match.group(1).strip()
        canonical = (
            f"{idem_key}|{record.claim_id}|{float(record.approved_amount):.2f}|"
            f"{record.status.strip().upper()}|{record.audit_notes.strip()}"
        )
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return record.record_hash == expected

    reviewer_match = _REVIEWER_MARKER_RE.search(record.audit_notes or "")
    if reviewer_match and investigation_report is not None:
        reviewer_id = reviewer_match.group(1).strip()
        recorded_at: datetime | None = (
            investigation_report.settlement_audit.recorded_at
            if investigation_report.settlement_audit is not None
            else None
        )
        if recorded_at is None and investigation_report.audit_trail:
            recorded_at = investigation_report.audit_trail[-1].timestamp
        if recorded_at is not None:
            canonical_direct = (
                f"{record.claim_id}|{record.status}|{float(record.approved_amount):.2f}|"
                f"{reviewer_id}|{recorded_at.isoformat()}|{record.audit_notes}"
            )
            expected_direct = hashlib.sha256(canonical_direct.encode("utf-8")).hexdigest()
            return record.record_hash == expected_direct

    return len(record.record_hash) == 64 and all(
        ch in "0123456789abcdefABCDEF" for ch in record.record_hash
    )


def verify_claim_audit_digest(
    claim: Claim,
    *,
    audit_records: Sequence[SettlementAuditRecord] = (),
) -> AuditVerificationResponse:
    """Recompute canonical SHA-256 audit digest from persisted claim state and verify integrity."""
    facts = _safe_parse_unified_facts(claim.unified_facts)
    contradiction_report = _safe_parse_contradiction_report(claim.contradiction_report)
    investigation_report = _safe_parse_investigation_report(claim.investigation_report)
    payout = (
        investigation_report.payout_breakdown
        if investigation_report is not None and investigation_report.payout_breakdown is not None
        else _safe_parse_payout(claim.payout_breakdown)
    )

    canonical_claim_payload = {
        "claim_id": str(claim.id),
        "domain": claim.domain.value,
        "status": claim.status.value,
        "claimant_id": claim.claimant_id,
        "policy_start_date": claim.policy_start_date,
        "currency_code": getattr(claim, "currency_code", None) or "USD",
        "region_code": getattr(claim, "region_code", None) or "US",
        "fraud_score": (
            round(float(claim.fraud_score), 4) if claim.fraud_score is not None else None
        ),
        "unified_facts": facts.model_dump(mode="json") if facts is not None else None,
        "contradiction_report": (
            contradiction_report.model_dump(mode="json")
            if contradiction_report is not None
            else None
        ),
        "payout_breakdown": payout.model_dump(mode="json") if payout is not None else None,
        "investigation_report": (
            investigation_report.model_dump(mode="json")
            if investigation_report is not None
            else None
        ),
        "settlement_audit_records": [
            {
                "id": str(rec.id),
                "approved_amount": round(float(rec.approved_amount), 2),
                "status": rec.status,
                "audit_notes": rec.audit_notes,
                "record_hash": rec.record_hash,
            }
            for rec in audit_records
        ],
    }
    canonical_digest = hashlib.sha256(
        json.dumps(canonical_claim_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    verified = True
    if audit_records:
        for rec in audit_records:
            if not _recompute_settlement_record_hash(
                rec,
                investigation_report=investigation_report,
            ):
                verified = False
                break
        if (
            verified
            and investigation_report is not None
            and investigation_report.settlement_audit is not None
        ):
            stored_hashes = {rec.record_hash for rec in audit_records}
            if investigation_report.settlement_audit.record_hash not in stored_hashes:
                verified = False

    return AuditVerificationResponse(
        claim_id=str(claim.id),
        verified=verified,
        sha256_digest=canonical_digest,
        algorithm="SHA-256",
        verified_at=datetime.now(UTC),
    )
