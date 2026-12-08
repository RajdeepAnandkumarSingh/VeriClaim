"""Cryptographically hashed Settlement Audit Packet PDF generator using PyMuPDF."""

import hashlib
import json
import textwrap
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import pymupdf
from pydantic import BaseModel, ConfigDict, ValidationError

from app.core.regional import (
    FXConversionSnapshot,
    format_currency_amount,
    get_region_profile,
    normalize_currency_code,
)
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.agent import (
    AuditTrailEntry,
    EvidenceInvestigationReport,
    PolicyCitation,
)
from app.schemas.claim import ClaimStatus
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    ContradictionType,
    PolicyClauseHit,
    UnifiedClaimFacts,
)
from app.schemas.mcp_tools import DeterministicPayoutResponse
from app.services.decision_trace import build_decision_trace


class GeneratedAuditPacket(BaseModel):
    """Pydantic v2 output contract for a generated settlement audit PDF."""

    model_config = ConfigDict(frozen=True)

    filename: str
    sha256_hash: str
    pdf_bytes: bytes
    generated_at: datetime


def _ascii_safe(text: str) -> str:
    """Normalize Unicode punctuation/currency symbols for built-in PDF Type1 fonts."""
    normalized = (
        text.replace("\u20b9", "INR ")
        .replace("\u20ac", "EUR ")
        .replace("\u00a3", "GBP ")
        .replace("\u2014", "--")
        .replace("\u2013", "-")
        .replace("\u00b7", "-")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return normalized.encode("latin-1", errors="replace").decode("latin-1")


def _parse_payout(raw: Mapping[str, object] | None) -> DeterministicPayoutResponse | None:
    if raw is None:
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


class _PdfLayoutWriter:
    """Simple multi-page A4 writer for structured VeriClaim audit packets."""

    _PAGE_W = 595.0
    _PAGE_H = 842.0
    _MARGIN_X = 42.0
    _TOP_Y = 48.0
    _BOTTOM_Y = 792.0

    def __init__(self) -> None:
        self._doc = pymupdf.open()
        self._page = self._doc.new_page(width=self._PAGE_W, height=self._PAGE_H)
        self._y = self._TOP_Y

    def _ensure_space(self, needed: float) -> None:
        if self._y + needed > self._BOTTOM_Y:
            self._page = self._doc.new_page(width=self._PAGE_W, height=self._PAGE_H)
            self._y = self._TOP_Y

    def add_banner(self, title: str, subtitle: str) -> None:
        self._page.draw_rect(
            pymupdf.Rect(0, 0, self._PAGE_W, 4.0),
            color=None,
            fill=(0.388, 0.357, 1.0),
        )
        self._page.insert_text(
            (self._MARGIN_X, self._y),
            _ascii_safe(title),
            fontname="hebo",
            fontsize=15,
            color=(0.039, 0.145, 0.251),
        )
        self._y += 18
        self._page.insert_text(
            (self._MARGIN_X, self._y),
            _ascii_safe(subtitle),
            fontname="helv",
            fontsize=9,
            color=(0.412, 0.451, 0.525),
        )
        self._y += 14
        self.add_rule()

    def add_rule(self) -> None:
        self._ensure_space(10)
        self._page.draw_line(
            (self._MARGIN_X, self._y),
            (self._PAGE_W - self._MARGIN_X, self._y),
            color=(0.89, 0.91, 0.933),
            width=0.8,
        )
        self._y += 12

    def add_section_heading(self, heading: str) -> None:
        self._ensure_space(28)
        self._y += 4
        self._page.insert_text(
            (self._MARGIN_X, self._y),
            _ascii_safe(heading.upper()),
            fontname="hebo",
            fontsize=10,
            color=(0.388, 0.357, 1.0),
        )
        self._y += 14

    def add_kv(self, label: str, value: str) -> None:
        line = f"{label}: {value}"
        self.add_wrapped(line, fontname="helv", fontsize=9.5, indent=0)

    def add_wrapped(
        self,
        text: str,
        *,
        fontname: str = "helv",
        fontsize: float = 9.0,
        indent: float = 0.0,
        color: tuple[float, float, float] = (0.06, 0.15, 0.25),
        max_chars: int = 92,
    ) -> None:
        safe = _ascii_safe(text)
        lines: list[str] = []
        for raw_line in safe.splitlines() or [""]:
            wrapped = textwrap.wrap(
                raw_line,
                width=max(24, max_chars - int(indent / 5)),
                break_long_words=True,
                break_on_hyphens=False,
            )
            lines.extend(wrapped or [""])

        line_height = fontsize + 4.0
        for line in lines:
            self._ensure_space(line_height)
            self._page.insert_text(
                (self._MARGIN_X + indent, self._y),
                line,
                fontname=fontname,
                fontsize=fontsize,
                color=color,
            )
            self._y += line_height

    def to_bytes(self) -> bytes:
        try:
            total_pages = len(self._doc)
            for idx, page in enumerate(self._doc, start=1):
                page.insert_text(
                    (self._PAGE_W - 96, self._PAGE_H - 22),
                    f"Page {idx} of {total_pages}",
                    fontname="helv",
                    fontsize=8,
                    color=(0.45, 0.50, 0.56),
                )
            return bytes(self._doc.tobytes(deflate=True))
        finally:
            self._doc.close()


def build_claim_audit_packet_pdf(
    claim: Claim,
    *,
    audit_records: Sequence[SettlementAuditRecord] = (),
) -> GeneratedAuditPacket:
    """Render a tamper-evident Settlement Audit Packet PDF for the given Claim."""
    generated_at = datetime.now(UTC)

    facts = (
        UnifiedClaimFacts.model_validate(claim.unified_facts)
        if claim.unified_facts is not None
        else None
    )
    contradiction_report = (
        ContradictionReport.model_validate(claim.contradiction_report)
        if claim.contradiction_report is not None
        else None
    )
    investigation_report = (
        EvidenceInvestigationReport.model_validate(claim.investigation_report)
        if claim.investigation_report is not None
        else None
    )
    payout = (
        investigation_report.payout_breakdown
        if investigation_report and investigation_report.payout_breakdown is not None
        else _parse_payout(claim.payout_breakdown)
    )

    all_findings: list[ContradictionFinding] = (
        list(investigation_report.contradictions)
        if investigation_report and investigation_report.contradictions
        else (list(contradiction_report.contradictions) if contradiction_report else [])
    )
    security_findings = [
        f for f in all_findings if f.contradiction_type == ContradictionType.PROMPT_INJECTION
    ]
    quality_warnings = [
        f
        for f in all_findings
        if f.contradiction_type == ContradictionType.EVIDENCE_QUALITY_WARNING
    ]
    fraud_contradictions = [
        f
        for f in all_findings
        if f.contradiction_type
        not in {
            ContradictionType.PROMPT_INJECTION,
            ContradictionType.EVIDENCE_QUALITY_WARNING,
        }
    ]

    fraud_score = (
        float(claim.fraud_score)
        if claim.fraud_score is not None
        else (
            investigation_report.fraud_score
            if investigation_report is not None
            else (
                contradiction_report.overall_severity_score
                if contradiction_report is not None
                else 0.0
            )
        )
    )
    security_risk_flag = bool(
        (investigation_report.security_risk_flag if investigation_report else False)
        or (investigation_report.injection_detected if investigation_report else False)
        or (contradiction_report.security_risk_flag if contradiction_report else False)
        or len(security_findings) > 0
    )
    security_flags = list(
        (investigation_report.security_flags if investigation_report else [])
        or (contradiction_report.security_flags if contradiction_report else [])
        or (["OWASP_LLM01_DETECTED"] if security_risk_flag else [])
    )

    citations: list[PolicyCitation | PolicyClauseHit] = (
        list(investigation_report.policy_citations)
        if investigation_report and investigation_report.policy_citations
        else (list(facts.policy_hits) if facts else [])
    )

    # Extract HITL reviewer details from audit trail or SettlementAuditRecord
    reviewer_id = "Pending / Automated"
    reviewer_notes = "None"
    decision_label = (
        investigation_report.decision_status
        if investigation_report is not None
        else ("PENDING_HUMAN_REVIEW" if claim.status == ClaimStatus.AWAITING_HUMAN_REVIEW else claim.status.value)
    )
    if decision_label == "REJECTED":
        decision_label = "HUMAN_REJECTED"

    if investigation_report is not None:
        for entry in reversed(investigation_report.audit_trail):
            if isinstance(entry, AuditTrailEntry) and entry.details.get("reviewer_id"):
                reviewer_id = entry.details["reviewer_id"]
                if entry.details.get("notes"):
                    reviewer_notes = entry.details["notes"]
                break
    if audit_records:
        latest_record = audit_records[-1]
        if reviewer_notes == "None" and latest_record.audit_notes:
            reviewer_notes = latest_record.audit_notes

    final_or_est_payout = (
        investigation_report.approved_payout
        if investigation_report is not None
        else (payout.approved_payout if payout is not None else 0.0)
    )

    currency_code = normalize_currency_code(
        getattr(claim, "currency_code", None)
        or (payout.currency_code if payout is not None else None)
        or (facts.currency_code if facts is not None else None)
    )
    region_profile = get_region_profile(
        getattr(claim, "region_code", None)
        or (facts.region_code if facts is not None else None)
    )
    raw_fx = getattr(claim, "fx_snapshot", None)
    fx_snapshot: FXConversionSnapshot | None = None
    if raw_fx is not None:
        try:
            fx_snapshot = (
                raw_fx
                if isinstance(raw_fx, FXConversionSnapshot)
                else FXConversionSnapshot.model_validate(raw_fx)
            )
        except (ValidationError, ValueError, TypeError):
            fx_snapshot = None
    elif facts is not None and facts.fx_snapshot is not None:
        fx_snapshot = facts.fx_snapshot

    canonical_payload = {
        "claim_id": str(claim.id),
        "domain": claim.domain.value,
        "status": claim.status.value,
        "claimant_id": claim.claimant_id,
        "policy_start_date": claim.policy_start_date,
        "currency_code": currency_code,
        "region_code": region_profile.region_code,
        "fx_snapshot": fx_snapshot.model_dump(mode="json") if fx_snapshot else None,
        "fraud_score": round(fraud_score, 4),
        "security_risk_flag": security_risk_flag,
        "security_flags": security_flags,
        "decision_status": decision_label,
        "approved_payout": round(final_or_est_payout, 3),
        "reviewer_id": reviewer_id,
        "reviewer_notes": reviewer_notes,
        "contradictions": [f.model_dump(mode="json") for f in all_findings],
        "payout_breakdown": payout.model_dump(mode="json") if payout else None,
        "generated_at": generated_at.isoformat(),
    }
    canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
    sha256_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    writer = _PdfLayoutWriter()
    writer.add_banner(
        "VeriClaim Settlement Audit Packet",
        f"Tamper-Evident Multimodal Verification Report  |  Generated {generated_at.strftime('%Y-%m-%d %H:%M:%S UTC')}",
    )

    # 1. Claim Header
    writer.add_section_heading("1. Claim Header")
    writer.add_kv("Claim ID", str(claim.id))
    writer.add_kv("Domain", claim.domain.value)
    writer.add_kv("Lifecycle Status", claim.status.value)
    writer.add_kv("Claimant ID", claim.claimant_id or "Unassigned")
    writer.add_kv("Policy Start Date", claim.policy_start_date or "N/A")
    writer.add_kv(
        "Region / Currency",
        f"{region_profile.region_code} ({region_profile.tax_id_label}, {region_profile.date_order}) / {currency_code}",
    )
    if getattr(claim, "asset_identifier", None):
        writer.add_kv("Asset Identifier", str(claim.asset_identifier))
    writer.add_kv("Generated (UTC)", generated_at.isoformat())
    writer.add_rule()

    # 2. Evidence & Extraction Summary
    writer.add_section_heading("2. Evidence & Extraction Summary")
    if facts and facts.damage_assessment:
        da = facts.damage_assessment
        parts = ", ".join(da.damaged_parts) if da.damaged_parts else "None detected"
        exif_str = (
            da.exif_report.datetime_original
            if da.exif_report and da.exif_report.datetime_original
            else "Missing / Stripped (Evidence Quality Warning)"
        )
        writer.add_kv(
            "Visual Damage",
            f"Parts: {parts} | Severity: {da.severity.value} | Confidence: {da.confidence:.2f} | EXIF: {exif_str}",
        )
    else:
        writer.add_kv("Visual Damage", "Not available")

    if facts and facts.invoice_extraction:
        inv = facts.invoice_extraction
        writer.add_kv(
            "Invoice Vendor & Date",
            f"{inv.vendor_name or 'Unknown'} | Date: {inv.invoice_date or 'N/A'} | "
            f"Grand Total: {format_currency_amount(inv.grand_total, currency_code)}",
        )
        for item in inv.line_items:
            writer.add_wrapped(
                f"- {item.description} (qty {item.quantity:g} x "
                f"{format_currency_amount(item.unit_price, currency_code)} = "
                f"{format_currency_amount(item.total, currency_code)})",
                indent=12,
                fontsize=8.5,
            )
    else:
        writer.add_kv("Invoice Extraction", "Not available")

    if facts and facts.voice_transcript:
        vt = facts.voice_transcript
        writer.add_kv("Voice Incident Date", vt.claimed_incident_date or "N/A")
        writer.add_wrapped(f"Voice Transcript: {vt.transcript_text}", indent=8, fontsize=8.5)
    else:
        writer.add_kv("Voice Statement", "Not available")
    writer.add_rule()

    # 3. Policy Clause Citations
    writer.add_section_heading("3. Policy Clause Citations")
    if citations:
        for cite in citations:
            page_no = cite.page_number if cite.page_number is not None else "?"
            excl = " [EXCLUSION]" if cite.is_exclusion else ""
            snippet = getattr(cite, "clause_text", "")
            writer.add_wrapped(
                f"- Page {page_no} | {cite.section_title}{excl} (relevance {cite.relevance_score:.2f})",
                fontname="hebo",
                fontsize=8.5,
                indent=6,
            )
            if snippet:
                writer.add_wrapped(snippet[:320], indent=14, fontsize=8.5)
    else:
        writer.add_wrapped("No policy clause citations recorded.", fontsize=9.0)
    writer.add_rule()

    # 4. Risk & Security Audit
    writer.add_section_heading("4. Risk & Security Audit")
    writer.add_kv("Fraud Risk Score", f"{fraud_score * 100:.0f}% ({fraud_score:.4f})")
    writer.add_kv(
        "Security Review Flag (OWASP LLM01)",
        ", ".join(security_flags) if security_risk_flag else "None",
    )

    if fraud_contradictions:
        writer.add_wrapped("Cross-Modal Contradictions:", fontname="hebo", fontsize=9.0)
        for finding in fraud_contradictions:
            writer.add_wrapped(
                f"- [{finding.severity.value}] {finding.title}: {finding.description}",
                indent=10,
                fontsize=8.5,
            )
    else:
        writer.add_wrapped("Cross-Modal Contradictions: None detected.", fontsize=9.0)

    if quality_warnings:
        writer.add_wrapped("Evidence Quality Warnings:", fontname="hebo", fontsize=9.0)
        for warn in quality_warnings:
            writer.add_wrapped(
                f"- [{warn.severity.value}] {warn.title}: {warn.description}",
                indent=10,
                fontsize=8.5,
            )

    if security_findings:
        writer.add_wrapped("Security Findings (OWASP LLM01):", fontname="hebo", fontsize=9.0)
        for sec in security_findings:
            writer.add_wrapped(
                f"- {sec.title}: {sec.description}",
                indent=10,
                fontsize=8.5,
            )

    graph_report = contradiction_report.graph_fraud_report if contradiction_report else None
    if graph_report and (graph_report.duplicate_photo_matches or graph_report.collusion_signals):
        writer.add_wrapped("Neo4j Relationship Risk Indicators:", fontname="hebo", fontsize=9.0)
        for dup in graph_report.duplicate_photo_matches:
            writer.add_wrapped(
                f"- Duplicate Photo Hash: matches claim {dup.matched_claim_id} (Hamming distance {dup.hamming_distance})",
                indent=10,
                fontsize=8.5,
            )
        for sig in graph_report.collusion_signals:
            writer.add_wrapped(
                f"- Relationship Risk Indicator ({sig.entity_type}): {sig.identifier} across {sig.claim_count} claims",
                indent=10,
                fontsize=8.5,
            )
    else:
        writer.add_wrapped("Neo4j Relationship Risk Indicators: None detected.", fontsize=9.0)
    writer.add_rule()

    # 5. Deterministic Payout Breakdown & HITL Decision
    writer.add_section_heading("5. Deterministic Payout Breakdown & HITL Decision")
    payout_label = (
        "Final Approved Payout"
        if claim.status == ClaimStatus.COMPLETED
        else "Estimated Payout (Pending Review)"
    )
    if payout is not None:
        writer.add_kv("Claimed Amount", format_currency_amount(payout.claimed_amount, currency_code))
        writer.add_kv(
            "Excluded / Contradicted Items",
            format_currency_amount(-payout.excluded_items_total, currency_code),
        )
        if payout.sub_limit_reduction > 0:
            writer.add_kv(
                "Sub-Limit Reduction",
                format_currency_amount(-payout.sub_limit_reduction, currency_code),
            )
        writer.add_kv(
            "Depreciation Applied",
            f"{format_currency_amount(-payout.depreciation_amount, currency_code)} ({payout.depreciation_pct:g}%)",
        )
        writer.add_kv(
            "Deductible Applied",
            format_currency_amount(-payout.deductible_applied, currency_code),
        )
        if payout.voluntary_deductible_applied > 0:
            writer.add_kv(
                "Voluntary Deductible",
                format_currency_amount(-payout.voluntary_deductible_applied, currency_code),
            )
        if payout.copay_amount > 0:
            writer.add_kv(
                "Co-pay Applied",
                f"{format_currency_amount(-payout.copay_amount, currency_code)} ({payout.copay_pct:g}%)",
            )
        writer.add_kv("Coverage Cap", format_currency_amount(payout.coverage_cap, currency_code))
    writer.add_kv(payout_label, format_currency_amount(final_or_est_payout, currency_code))
    if fx_snapshot is not None:
        writer.add_kv(
            "FX Conversion Snapshot",
            f"{fx_snapshot.from_currency} -> {fx_snapshot.to_currency} @ {fx_snapshot.rate} = "
            f"{format_currency_amount(fx_snapshot.converted_amount, fx_snapshot.to_currency)} "
            f"({fx_snapshot.source}, {fx_snapshot.observed_at.strftime('%Y-%m-%d %H:%M UTC')})",
        )
    writer.add_kv("Adjuster Decision", decision_label)
    writer.add_kv("Reviewer", reviewer_id)
    writer.add_kv("Reviewer / Audit Notes", reviewer_notes)
    writer.add_rule()

    # 6. 5-Stage Evidence-to-Decision Lineage
    trace_stages = build_decision_trace(claim)
    writer.add_section_heading("6. 5-Stage Evidence-to-Decision Lineage")
    for stage in trace_stages:
        highlights_summary = "; ".join(stage.highlights[:2]) if stage.highlights else stage.subtitle
        writer.add_wrapped(
            f"[{stage.stage_number}] {stage.title} ({stage.status}) | {highlights_summary}",
            fontsize=8.5,
            indent=4,
        )
    writer.add_rule()

    # 7. Integrity Footer
    writer.add_section_heading("7. Cryptographic Integrity Footer")
    writer.add_wrapped(
        f"Canonical Audit Payload SHA-256: {sha256_hash}",
        fontname="cour",
        fontsize=8.5,
    )
    writer.add_wrapped(
        "Any modification to the underlying claim audit fields invalidates this SHA-256 digest.",
        fontsize=8.0,
        color=(0.412, 0.451, 0.525),
    )

    filename = f"vericlaim-audit-{str(claim.id)[:8]}.pdf"
    return GeneratedAuditPacket(
        filename=filename,
        sha256_hash=sha256_hash,
        pdf_bytes=writer.to_bytes(),
        generated_at=generated_at,
    )
