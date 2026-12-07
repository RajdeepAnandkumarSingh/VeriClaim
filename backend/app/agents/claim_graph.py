import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from app.core.config import Settings, get_settings
from app.core.telemetry import (
    observe,
    record_cache_hit,
    record_claim_processed,
    record_fraud_flag,
)
from app.mcp_servers.claims_forensics_server import (
    check_duplicate_image_hash as default_check_duplicate_image_hash,
)
from app.mcp_servers.claims_forensics_server import (
    lookup_vendor_history as default_lookup_vendor_history,
)
from app.mcp_servers.claims_forensics_server import (
    verify_exif_timeline as default_verify_exif_timeline,
)
from app.mcp_servers.payout_ledger_server import (
    calculate_deterministic_payout as default_calculate_deterministic_payout,
)
from app.mcp_servers.payout_ledger_server import (
    record_provisional_settlement as default_record_provisional_settlement,
)
from app.schemas.agent import (
    AuditTrailEntry,
    ClaimInvestigationState,
    EvidenceInvestigationReport,
    HumanReviewDecision,
    PolicyCitation,
)
from app.schemas.claim import ClaimDomain
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionSeverity,
    ContradictionType,
    GraphFraudReport,
    PolicyClauseHit,
    UnifiedClaimFacts,
)
from app.schemas.mcp_tools import (
    DeterministicPayoutResponse,
    DuplicateImageHashResponse,
    ExifTimelineResponse,
    ProvisionalSettlementResponse,
    VendorHistoryResponse,
)
from app.schemas.routing import ModelRoutingRequest
from app.services.contradiction_engine import (
    ContradictionEngine,
    canonicalize_part_terms,
)
from app.services.routing_cache import ModelRouter
from app.services.security_guard import PromptInjectionGuard

_DEDUCTIBLE_PATTERN = re.compile(
    r"deductible\s*(?:is|of|:)?\s*[$₹€£]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)


class PolicyRetrieverProtocol(Protocol):
    """Protocol for policy clause retrieval (satisfied by PolicyRagService)."""

    async def retrieve_policy_clauses(
        self,
        policy_id: str,
        query: str,
        top_k: int = 5,
    ) -> list[PolicyClauseHit]:
        """Retrieve relevant policy clauses with page citations."""
        ...


@dataclass(slots=True)
class ClaimGraphDependencies:
    """Injectable dependencies for the LangGraph claims investigation workflow."""

    policy_retriever: PolicyRetrieverProtocol | None = None
    contradiction_engine: ContradictionEngine | None = None
    model_router: ModelRouter | None = None
    security_guard: PromptInjectionGuard | None = None
    check_duplicate_image_hash_tool: Callable[[str, str], Awaitable[dict[str, object]]] = (
        default_check_duplicate_image_hash
    )
    lookup_vendor_history_tool: Callable[[str], Awaitable[dict[str, object]]] = (
        default_lookup_vendor_history
    )
    verify_exif_timeline_tool: Callable[[str | None, str, str], dict[str, object]] = (
        default_verify_exif_timeline
    )
    calculate_deterministic_payout_tool: Callable[
        [float, float, float, float, float], dict[str, object]
    ] = default_calculate_deterministic_payout
    record_provisional_settlement_tool: Callable[
        [str, float, str, str], Awaitable[dict[str, object]]
    ] = default_record_provisional_settlement


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _build_initial_query(facts: UnifiedClaimFacts) -> str:
    """Build an initial policy retrieval query from extracted multimodal facts."""
    terms: list[str] = []
    if facts.damage_assessment is not None:
        terms.extend(facts.damage_assessment.damaged_parts)
        if facts.damage_assessment.incident_type:
            terms.append(facts.damage_assessment.incident_type)
    if facts.invoice_extraction is not None:
        terms.extend(item.description for item in facts.invoice_extraction.line_items)
    if facts.voice_transcript is not None:
        terms.extend(facts.voice_transcript.claimed_damaged_parts)
        if facts.voice_transcript.incident_summary:
            terms.append(facts.voice_transcript.incident_summary)
    cleaned = " ".join(part.strip() for part in terms if part and part.strip()).strip()
    return cleaned or "collision coverage deductible exclusions limit"


def _infer_policy_id(facts: UnifiedClaimFacts) -> str:
    """Infer policy_id from pre-populated policy hits when state.policy_id is empty."""
    for hit in facts.policy_hits:
        if hit.policy_id:
            return hit.policy_id
    return ""


def _grade_retrieval_confidence(
    policy_hits: list[PolicyClauseHit],
    facts: UnifiedClaimFacts,
) -> float:
    """Score retrieved policy clause relevance in [0.0, 1.0] for CRAG routing."""
    if not policy_hits:
        return 0.0

    top_hits = sorted(policy_hits, key=lambda h: h.relevance_score, reverse=True)[:3]
    max_score = top_hits[0].relevance_score
    avg_top3 = sum(h.relevance_score for h in top_hits) / len(top_hits)
    base_score = 0.6 * max_score + 0.4 * avg_top3

    # Boost slightly if retrieved clauses explicitly mention damaged/billed terms.
    target_terms: set[str] = set()
    if facts.damage_assessment is not None:
        for p in facts.damage_assessment.damaged_parts:
            target_terms |= canonicalize_part_terms(p)
    if facts.invoice_extraction is not None:
        for item in facts.invoice_extraction.line_items:
            target_terms |= canonicalize_part_terms(item.description)

    if target_terms:
        combined_clauses = " ".join(
            f"{h.section_title} {h.clause_text}".lower() for h in top_hits
        )
        matched = sum(1 for term in target_terms if term in combined_clauses)
        if matched > 0 and base_score >= 0.7:
            base_score = min(1.0, base_score + 0.04)

    return round(min(max(base_score, 0.0), 1.0), 4)


def rewrite_policy_query(
    *,
    current_query: str,
    domain: str,
    facts: UnifiedClaimFacts,
    retry_count: int,
) -> str:
    """Broaden and refine legal/policy search terms for the cyclic CRAG retry loop."""
    base_terms = _build_initial_query(facts)
    legal_expansions = (
        "coverage limit deductible collision comprehensive exclusion endorsement"
        if retry_count == 0
        else "schedule of benefits statutory exclusion code indemnity claim settlement cap"
    )
    parts = [current_query.strip(), base_terms, domain.lower(), legal_expansions]
    deduped_tokens: list[str] = []
    seen: set[str] = set()
    for segment in parts:
        for token in segment.split():
            lowered = token.lower()
            if lowered not in seen:
                seen.add(lowered)
                deduped_tokens.append(token)
    return " ".join(deduped_tokens)


def _extract_deductible_from_hits(
    policy_hits: list[PolicyClauseHit],
    default_deductible: float,
) -> float:
    """Extract policy deductible dollar amount from non-exclusion policy clauses."""
    for hit in policy_hits:
        if hit.is_exclusion:
            continue
        match = _DEDUCTIBLE_PATTERN.search(hit.clause_text)
        if match:
            try:
                return round(float(match.group(1).replace(",", "")), 2)
            except ValueError:
                continue
    return default_deductible


def _extract_coverage_cap_from_hits(
    policy_hits: list[PolicyClauseHit],
    default_cap: float,
) -> float:
    """Extract applicable coverage cap from non-exclusion policy clauses."""
    limits = [
        hit.coverage_limit
        for hit in policy_hits
        if not hit.is_exclusion and hit.coverage_limit is not None and hit.coverage_limit > 0.0
    ]
    if limits:
        return round(min(limits), 2)
    return default_cap


def _compute_excluded_items_total(
    facts: UnifiedClaimFacts,
    contradictions: list[ContradictionFinding],
    policy_hits: list[PolicyClauseHit],
) -> float:
    """Sum invoice line items excluded by policy exclusions or cross-modal contradictions."""
    inv = facts.invoice_extraction
    if inv is None or not inv.line_items:
        return 0.0

    mismatched_text = " ".join(
        c.evidence.get("mismatched_invoice_items", "") + " " + c.evidence.get("invoice_billed_parts", "")
        for c in contradictions
        if c.contradiction_type
        in {
            ContradictionType.VISUAL_INVOICE_MISMATCH,
            ContradictionType.AUDIO_DOCUMENT_MISMATCH,
        }
    ).lower()

    exclusion_text = " ".join(
        f"{h.section_title} {h.clause_text}".lower()
        for h in policy_hits
        if h.is_exclusion
    )

    excluded_total = 0.0
    for item in inv.line_items:
        desc_lower = item.description.strip().lower()
        item_parts = canonicalize_part_terms(desc_lower)
        is_contradicted = bool(desc_lower and desc_lower in mismatched_text) or any(
            part in mismatched_text for part in item_parts
        )
        is_policy_excluded = any(part in exclusion_text for part in item_parts) or (
            desc_lower in exclusion_text if desc_lower else False
        )
        if is_contradicted or is_policy_excluded:
            excluded_total += item.total

    return round(excluded_total, 2)


def should_trigger_hitl(
    *,
    fraud_score: float,
    eligible_payout: float,
    contradictions: list[ContradictionFinding],
    injection_detected: bool = False,
    security_risk_flag: bool = False,
) -> bool:
    """Return True when fraud risk, security flag, payout threshold, or severe contradictions require HITL."""
    has_severe = any(
        c.severity in {ContradictionSeverity.HIGH, ContradictionSeverity.CRITICAL}
        and c.contradiction_type != ContradictionType.PROMPT_INJECTION
        for c in contradictions
    )
    return (
        injection_detected
        or security_risk_flag
        or fraud_score >= 0.65
        or eligible_payout >= 25000.0
        or has_severe
    )


def route_after_crag(
    state: ClaimInvestigationState,
) -> Literal["query_rewrite_node", "forensics_auditor_node"]:
    """Route to query_rewrite_node when retrieval confidence < 0.75 and retry_count < 2."""
    if state.retrieval_confidence < 0.75 and state.retry_count < 2:
        return "query_rewrite_node"
    return "forensics_auditor_node"


def create_claim_graph(
    *,
    dependencies: ClaimGraphDependencies | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
) -> CompiledStateGraph:
    """Compile the cyclic LangGraph claims investigation workflow."""
    deps = dependencies or ClaimGraphDependencies()
    contradiction_engine = deps.contradiction_engine or ContradictionEngine()
    model_router = deps.model_router or ModelRouter()
    security_guard = deps.security_guard or PromptInjectionGuard()
    active_checkpointer = checkpointer or MemorySaver()

    async def policy_retrieval_node(state: ClaimInvestigationState) -> dict[str, object]:
        query = state.retrieval_query.strip() or _build_initial_query(state.unified_facts)
        policy_id = state.policy_id.strip() or _infer_policy_id(state.unified_facts)

        cache_hit = False
        if deps.policy_retriever is not None and policy_id:
            hits = await deps.policy_retriever.retrieve_policy_clauses(
                policy_id,
                query,
                top_k=5,
            )
            cache_hit = bool(getattr(deps.policy_retriever, "last_cache_hit", False))
            if cache_hit:
                record_cache_hit(policy_id)
        else:
            hits = list(state.unified_facts.policy_hits)

        return {
            "retrieval_query": query,
            "policy_id": policy_id,
            "policy_hits": hits,
            "cache_hit": state.cache_hit or cache_hit,
            "audit_trail": [
                AuditTrailEntry(
                    node="policy_retrieval_node",
                    action="retrieve_policy_clauses",
                    timestamp=_now_utc(),
                    details={
                        "policy_id": policy_id or "none",
                        "query": query[:200],
                        "hits_count": str(len(hits)),
                        "retry_count": str(state.retry_count),
                        "cache_hit": str(cache_hit).lower(),
                    },
                )
            ],
        }

    async def crag_grader_node(state: ClaimInvestigationState) -> dict[str, object]:
        confidence = _grade_retrieval_confidence(state.policy_hits, state.unified_facts)
        will_retry = confidence < 0.75 and state.retry_count < 2
        return {
            "retrieval_confidence": confidence,
            "audit_trail": [
                AuditTrailEntry(
                    node="crag_grader_node",
                    action="grade_retrieval_relevance",
                    timestamp=_now_utc(),
                    details={
                        "retrieval_confidence": f"{confidence:.4f}",
                        "retry_count": str(state.retry_count),
                        "route": "query_rewrite_node" if will_retry else "forensics_auditor_node",
                    },
                )
            ],
        }

    async def query_rewrite_node(state: ClaimInvestigationState) -> dict[str, object]:
        next_retry = state.retry_count + 1
        rewritten = rewrite_policy_query(
            current_query=state.retrieval_query,
            domain=state.domain,
            facts=state.unified_facts,
            retry_count=state.retry_count,
        )
        return {
            "retry_count": next_retry,
            "retrieval_query": rewritten,
            "audit_trail": [
                AuditTrailEntry(
                    node="query_rewrite_node",
                    action="rewrite_policy_query",
                    timestamp=_now_utc(),
                    details={
                        "retry_count": str(next_retry),
                        "rewritten_query": rewritten[:240],
                    },
                )
            ],
        }

    @observe(name="forensics_auditor_node")
    async def forensics_auditor_node(state: ClaimInvestigationState) -> dict[str, object]:
        facts = state.unified_facts
        security_scan = security_guard.scan_unified_facts(facts)
        duplicate_matches = []
        if state.photo_phash:
            raw_dup = await deps.check_duplicate_image_hash_tool(
                state.photo_phash,
                state.claim_id,
            )
            dup_resp = DuplicateImageHashResponse.model_validate(raw_dup)
            duplicate_matches = list(dup_resp.matches)

        vendor_history: VendorHistoryResponse | None = None
        if facts.invoice_extraction is not None:
            vendor_lookup = (
                facts.invoice_extraction.vendor_gst_or_tax_id
                or facts.invoice_extraction.vendor_phone
                or facts.invoice_extraction.vendor_name
            )
            if vendor_lookup:
                raw_vendor = await deps.lookup_vendor_history_tool(vendor_lookup)
                vendor_history = VendorHistoryResponse.model_validate(raw_vendor)

        exif_timeline: ExifTimelineResponse | None = None
        exif_ts = state.exif_timestamp
        if exif_ts is None and facts.damage_assessment and facts.damage_assessment.exif_report:
            exif_ts = facts.damage_assessment.exif_report.datetime_original
        incident_date = (
            facts.voice_transcript.claimed_incident_date
            if facts.voice_transcript and facts.voice_transcript.claimed_incident_date
            else (
                facts.invoice_extraction.invoice_date
                if facts.invoice_extraction and facts.invoice_extraction.invoice_date
                else None
            )
        )
        if incident_date and state.policy_start_date:
            raw_exif = await asyncio.to_thread(
                deps.verify_exif_timeline_tool,
                exif_ts,
                incident_date,
                state.policy_start_date,
            )
            exif_timeline = ExifTimelineResponse.model_validate(raw_exif)

        graph_report = GraphFraudReport(
            claim_id=state.claim_id,
            duplicate_photo_matches=duplicate_matches,
            collusion_signals=[],
        )
        contradiction_report = contradiction_engine.evaluate(
            claim_id=UUID(state.claim_id),
            damage_assessment=facts.damage_assessment,
            invoice_extraction=facts.invoice_extraction,
            voice_transcript=facts.voice_transcript,
            policy_start_date=state.policy_start_date,
            claim_created_at=state.claim_created_at,
            graph_fraud_report=graph_report,
        )
        findings: list[ContradictionFinding] = list(contradiction_report.contradictions)

        existing_types = {f.contradiction_type for f in findings}
        for prior_finding in state.contradictions:
            if prior_finding.contradiction_type in {
                ContradictionType.HIGH_VENDOR_VELOCITY,
                ContradictionType.VENDOR_CLAIMANT_COLLUSION,
                ContradictionType.EARLY_POLICY_INCEPTION_CLAIM,
                ContradictionType.DUPLICATE_VENDOR_INVOICE,
                ContradictionType.REPEAT_ASSET_CLAIM,
            } and prior_finding.contradiction_type not in existing_types:
                findings.append(prior_finding)
                existing_types.add(prior_finding.contradiction_type)

        if vendor_history is not None and (
            vendor_history.is_suspicious or vendor_history.rejection_rate >= 0.5
        ):
            findings.append(
                ContradictionFinding(
                    contradiction_type=ContradictionType.VENDOR_CLAIMANT_COLLUSION,
                    severity=ContradictionSeverity.HIGH,
                    severity_score=min(0.95, 0.70 + 0.25 * vendor_history.rejection_rate),
                    title="High-risk vendor history detected via MCP lookup",
                    description=(
                        f"Vendor '{vendor_history.query}' has {vendor_history.rejected_or_flagged_count}/"
                        f"{vendor_history.historical_claim_count} flagged/rejected claims."
                    ),
                    modalities=["MCP_FORENSICS", "INVOICE_BILL"],
                    evidence={
                        "vendor_query": vendor_history.query,
                        "rejection_rate": str(vendor_history.rejection_rate),
                        "linked_claimants": ", ".join(vendor_history.linked_claimants),
                    },
                )
            )

        if exif_timeline is not None and not exif_timeline.is_consistent:
            timeline_anomaly_flags = [
                flag
                for flag in exif_timeline.flags
                if flag not in {"EXIF_TIMESTAMP_STRIPPED", "EXIF_TIMESTAMP_UNPARSEABLE"}
            ]
            if timeline_anomaly_flags:
                has_timeline_finding = any(
                    f.contradiction_type == ContradictionType.TIMELINE_EXIF_ANOMALY
                    for f in findings
                )
                if not has_timeline_finding:
                    score = (
                        0.90
                        if (
                            exif_timeline.is_post_dated
                            or "EXIF_BEFORE_POLICY_START" in timeline_anomaly_flags
                        )
                        else 0.60
                    )
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.TIMELINE_EXIF_ANOMALY,
                            severity=(
                                ContradictionSeverity.CRITICAL
                                if score >= 0.85
                                else ContradictionSeverity.MEDIUM
                            ),
                            severity_score=score,
                            title="EXIF timeline anomaly flagged by MCP forensics",
                            description=exif_timeline.summary,
                            modalities=["DAMAGE_PHOTO", "MCP_FORENSICS"],
                            evidence={"flags": ", ".join(exif_timeline.flags)},
                        )
                    )
            elif exif_timeline.is_stripped:
                has_quality_warning = any(
                    f.contradiction_type == ContradictionType.EVIDENCE_QUALITY_WARNING
                    for f in findings
                )
                if not has_quality_warning:
                    findings.append(
                        ContradictionFinding(
                            contradiction_type=ContradictionType.EVIDENCE_QUALITY_WARNING,
                            severity=ContradictionSeverity.LOW,
                            severity_score=0.0,
                            title="Evidence quality warning: missing EXIF metadata",
                            description=(
                                "Missing EXIF metadata is an evidence-quality warning "
                                "(commonly stripped by messaging apps or screenshots) "
                                "rather than proof of image manipulation."
                            ),
                            modalities=["DAMAGE_PHOTO", "MCP_FORENSICS"],
                            evidence={
                                "exif_flags": ", ".join(exif_timeline.flags),
                                "warning_category": "evidence_quality",
                            },
                        )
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
        max_score = max((f.severity_score for f in fraud_findings), default=0.0)
        extra_boost = (
            min(0.15, max(0, len(fraud_findings) - 1) * 0.04) if fraud_findings else 0.0
        )
        fraud_score = round(min(1.0, max_score + extra_boost), 4)

        security_risk_flag = bool(security_scan.security_risk_flag or security_scan.injection_detected)
        security_flags = list(security_scan.security_flags)
        if security_risk_flag and not security_flags:
            security_flags = ["OWASP_LLM01_DETECTED"]

        if security_risk_flag:
            record_fraud_flag("prompt_injection")
            findings.append(
                ContradictionFinding(
                    contradiction_type=ContradictionType.PROMPT_INJECTION,
                    severity=ContradictionSeverity.CRITICAL,
                    severity_score=0.0,
                    title="Security review flag: OWASP LLM01 prompt injection detected",
                    description=(
                        "OWASP LLM01 PromptInjectionGuard flagged suspicious instruction/delimiter "
                        "patterns in uploaded evidence. Routed to human review independently of fraud_score."
                    ),
                    modalities=sorted({f.source for f in security_scan.findings}),
                    evidence={
                        "security_flag": "OWASP_LLM01_DETECTED",
                        "patterns": ", ".join(f.pattern_name for f in security_scan.findings),
                        "excerpts": " | ".join(f.matched_excerpt for f in security_scan.findings),
                    },
                )
            )

        if fraud_score >= 0.65:
            record_fraud_flag("high_fraud_score")

        inv = facts.invoice_extraction
        claimed_amount = (
            inv.grand_total
            if inv is not None and inv.grand_total > 0.0
            else (
                round(sum(item.total for item in inv.line_items), 2)
                if inv is not None
                else 0.0
            )
        )
        line_items = [item.description for item in inv.line_items] if inv is not None else []
        routing_decision = await model_router.route_and_categorize(
            ModelRoutingRequest(
                task_type=(
                    "CONTRADICTION_REASONING"
                    if (fraud_findings or security_risk_flag)
                    else "LINE_ITEM_CATEGORIZATION"
                ),
                claimed_amount=claimed_amount,
                contradiction_count=len(fraud_findings),
                line_items=line_items,
            )
        )

        return {
            "contradictions": findings,
            "fraud_score": fraud_score,
            "injection_detected": security_scan.injection_detected,
            "security_risk_flag": security_risk_flag,
            "security_flags": security_flags,
            "routed_tier": routing_decision.routed_tier,
            "audit_trail": [
                AuditTrailEntry(
                    node="forensics_auditor_node",
                    action="run_mcp_forensics_and_contradiction_audit",
                    timestamp=_now_utc(),
                    details={
                        "fraud_score": f"{fraud_score:.4f}",
                        "contradictions_count": str(len(fraud_findings)),
                        "duplicate_matches": str(len(duplicate_matches)),
                        "injection_detected": str(security_scan.injection_detected).lower(),
                        "security_risk_flag": str(security_risk_flag).lower(),
                        "security_flags": ",".join(security_flags),
                        "routed_tier": routing_decision.routed_tier,
                        "routing_provider": routing_decision.provider,
                    },
                )
            ],
        }

    async def payout_calculator_node(state: ClaimInvestigationState) -> dict[str, object]:
        inv = state.unified_facts.invoice_extraction
        claimed_amount = (
            inv.grand_total
            if inv is not None and inv.grand_total > 0.0
            else (
                round(sum(item.total for item in inv.line_items), 2)
                if inv is not None
                else 0.0
            )
        )
        deductible = _extract_deductible_from_hits(state.policy_hits, state.deductible)
        coverage_cap = _extract_coverage_cap_from_hits(state.policy_hits, state.coverage_cap)
        excluded_total = _compute_excluded_items_total(
            state.unified_facts,
            state.contradictions,
            state.policy_hits,
        )

        raw_payout = await asyncio.to_thread(
            deps.calculate_deterministic_payout_tool,
            claimed_amount,
            deductible,
            coverage_cap,
            state.depreciation_pct,
            excluded_total,
        )
        payout = DeterministicPayoutResponse.model_validate(raw_payout)

        return {
            "payout_breakdown": payout,
            "audit_trail": [
                AuditTrailEntry(
                    node="payout_calculator_node",
                    action="calculate_deterministic_payout",
                    timestamp=_now_utc(),
                    details={
                        "claimed_amount": f"{claimed_amount:.2f}",
                        "excluded_items_total": f"{excluded_total:.2f}",
                        "deductible": f"{deductible:.2f}",
                        "coverage_cap": f"{coverage_cap:.2f}",
                        "approved_payout": f"{payout.approved_payout:.2f}",
                    },
                )
            ],
        }

    async def hitl_gate_node(state: ClaimInvestigationState) -> dict[str, object]:
        eligible_payout = (
            state.payout_breakdown.approved_payout if state.payout_breakdown else 0.0
        )
        needs_review = should_trigger_hitl(
            fraud_score=state.fraud_score,
            eligible_payout=eligible_payout,
            contradictions=state.contradictions,
            injection_detected=state.injection_detected,
            security_risk_flag=state.security_risk_flag,
        )
        if not needs_review:
            return {
                "requires_human_review": False,
                "human_decision": None,
                "audit_trail": [
                    AuditTrailEntry(
                        node="hitl_gate_node",
                        action="auto_approve_gate_passed",
                        timestamp=_now_utc(),
                        details={
                            "fraud_score": f"{state.fraud_score:.4f}",
                            "eligible_payout": f"{eligible_payout:.2f}",
                        },
                    )
                ],
            }

        human_response = interrupt(
            {
                "claim_id": state.claim_id,
                "fraud_score": state.fraud_score,
                "eligible_payout": eligible_payout,
                "contradictions": [
                    c.model_dump(mode="json") for c in state.contradictions
                ],
                "policy_citations": [
                    {
                        "clause_id": h.clause_id,
                        "page_number": h.page_number,
                        "section_title": h.section_title,
                    }
                    for h in state.policy_hits
                ],
                "prompt": "Human adjuster review required: respond with APPROVED, REJECTED, or OVERRIDDEN.",
            }
        )
        decision = HumanReviewDecision.model_validate(human_response)
        return {
            "requires_human_review": True,
            "human_decision": decision.decision,
            "human_notes": decision.notes,
            "human_override_amount": decision.override_amount,
            "audit_trail": [
                AuditTrailEntry(
                    node="hitl_gate_node",
                    action="human_review_resumed",
                    timestamp=_now_utc(),
                    details={
                        "human_decision": decision.decision,
                        "reviewer_id": decision.reviewer_id,
                        "override_amount": (
                            f"{decision.override_amount:.2f}"
                            if decision.override_amount is not None
                            else "none"
                        ),
                    },
                )
            ],
        }

    @observe(name="finalize_settlement_node")
    async def finalize_settlement_node(state: ClaimInvestigationState) -> dict[str, object]:
        calculated_payout = (
            state.payout_breakdown.approved_payout if state.payout_breakdown else 0.0
        )

        if state.human_decision == "REJECTED":
            decision_status: Literal[
                "AUTO_APPROVED",
                "HUMAN_APPROVED",
                "HUMAN_OVERRIDDEN",
                "REJECTED",
            ] = "REJECTED"
            final_payout = 0.0
        elif state.human_decision == "OVERRIDDEN":
            decision_status = "HUMAN_OVERRIDDEN"
            final_payout = (
                round(state.human_override_amount, 2)
                if state.human_override_amount is not None
                else calculated_payout
            )
        elif state.human_decision == "APPROVED":
            decision_status = "HUMAN_APPROVED"
            final_payout = calculated_payout
        else:
            decision_status = "AUTO_APPROVED"
            final_payout = calculated_payout

        audit_notes = (
            f"Decision={decision_status}; fraud_score={state.fraud_score:.2f}; "
            f"retrieval_confidence={state.retrieval_confidence:.2f}; "
            f"contradictions={len(state.contradictions)}"
        )
        if state.human_notes:
            audit_notes = f"{audit_notes}; reviewer_notes={state.human_notes}"

        raw_settlement = await deps.record_provisional_settlement_tool(
            state.claim_id,
            final_payout,
            decision_status,
            audit_notes,
        )
        settlement_audit = ProvisionalSettlementResponse.model_validate(raw_settlement)

        citations = [
            PolicyCitation(
                clause_id=hit.clause_id,
                policy_id=hit.policy_id,
                page_number=hit.page_number,
                section_title=hit.section_title,
                relevance_score=hit.relevance_score,
                is_exclusion=hit.is_exclusion,
                coverage_limit=hit.coverage_limit,
            )
            for hit in state.policy_hits
        ]

        final_entry = AuditTrailEntry(
            node="finalize_settlement_node",
            action="record_provisional_settlement",
            timestamp=_now_utc(),
            details={
                "decision_status": decision_status,
                "approved_payout": f"{final_payout:.2f}",
                "audit_id": str(settlement_audit.audit_id),
                "routed_tier": state.routed_tier,
                "cache_hit": str(state.cache_hit).lower(),
                "injection_detected": str(state.injection_detected).lower(),
                "security_risk_flag": str(state.security_risk_flag).lower(),
            },
        )
        complete_trail = [*state.audit_trail, final_entry]
        record_claim_processed(state.domain, decision_status)

        report = EvidenceInvestigationReport(
            claim_id=UUID(state.claim_id),
            domain=ClaimDomain(state.domain),
            decision_status=decision_status,
            approved_payout=final_payout,
            fraud_score=state.fraud_score,
            retrieval_confidence=state.retrieval_confidence,
            requires_human_review=state.requires_human_review,
            human_decision=state.human_decision,
            currency_code=state.currency_code,
            region_code=state.region_code,
            routed_tier=state.routed_tier,
            cache_hit=state.cache_hit,
            injection_detected=state.injection_detected,
            security_risk_flag=state.security_risk_flag,
            security_flags=state.security_flags,
            policy_citations=citations,
            contradictions=state.contradictions,
            payout_breakdown=state.payout_breakdown,
            settlement_audit=settlement_audit,
            audit_trail=complete_trail,
            summary=(
                f"Claim {state.claim_id} concluded with {decision_status} "
                f"for ${final_payout:.2f} (fraud_score={state.fraud_score:.2f})."
            ),
            generated_at=_now_utc(),
        )

        return {
            "final_report": report,
            "audit_trail": [final_entry],
        }

    builder = StateGraph(ClaimInvestigationState)
    builder.add_node("policy_retrieval_node", policy_retrieval_node)
    builder.add_node("crag_grader_node", crag_grader_node)
    builder.add_node("query_rewrite_node", query_rewrite_node)
    builder.add_node("forensics_auditor_node", forensics_auditor_node)
    builder.add_node("payout_calculator_node", payout_calculator_node)
    builder.add_node("hitl_gate_node", hitl_gate_node)
    builder.add_node("finalize_settlement_node", finalize_settlement_node)

    builder.add_edge(START, "policy_retrieval_node")
    builder.add_edge("policy_retrieval_node", "crag_grader_node")
    builder.add_conditional_edges(
        "crag_grader_node",
        route_after_crag,
        {
            "query_rewrite_node": "query_rewrite_node",
            "forensics_auditor_node": "forensics_auditor_node",
        },
    )
    builder.add_edge("query_rewrite_node", "policy_retrieval_node")
    builder.add_edge("forensics_auditor_node", "payout_calculator_node")
    builder.add_edge("payout_calculator_node", "hitl_gate_node")
    builder.add_edge("hitl_gate_node", "finalize_settlement_node")
    builder.add_edge("finalize_settlement_node", END)

    return builder.compile(checkpointer=active_checkpointer)


@asynccontextmanager
async def open_postgres_checkpointer(
    settings: Settings | None = None,
) -> AsyncIterator[AsyncPostgresSaver]:
    """Open and initialize an AsyncPostgresSaver checkpointer against PostgreSQL."""
    resolved = settings or get_settings()
    async with AsyncPostgresSaver.from_conn_string(resolved.postgres_psycopg_dsn) as saver:
        await saver.setup()
        yield saver
