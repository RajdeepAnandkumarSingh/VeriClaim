from datetime import datetime, timezone
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.agents.claim_graph import (
    ClaimGraphDependencies,
    create_claim_graph,
    rewrite_policy_query,
    route_after_crag,
    should_trigger_hitl,
)
from app.mcp_servers.payout_ledger_server import calculate_deterministic_payout
from app.schemas.agent import ClaimInvestigationState, EvidenceInvestigationReport
from app.schemas.claim import ClaimDomain
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionSeverity,
    ContradictionType,
    DamageAssessment,
    DamageSeverity,
    DuplicatePhotoMatch,
    ExifMetadataReport,
    InvoiceExtraction,
    InvoiceLineItem,
    PolicyClauseHit,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.schemas.mcp_tools import (
    DuplicateImageHashResponse,
    ExifTimelineResponse,
    ProvisionalSettlementResponse,
    VendorHistoryResponse,
)


def _make_clean_facts(claim_id_uuid, *, claimed_total: float = 1200.0) -> UnifiedClaimFacts:
    return UnifiedClaimFacts(
        claim_id=claim_id_uuid,
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MODERATE,
            incident_type="collision_impact",
            visual_anomalies=[],
            confidence=0.92,
            exif_report=ExifMetadataReport(
                has_exif=True,
                has_timestamp=True,
                datetime_original="2026:11:12 10:15:00",
                datetime_digitized="2026:11:12 10:15:00",
                modify_date="2026:11:12 10:15:00",
                is_stripped=False,
                is_edited_timestamp=False,
                flags=[],
            ),
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Trusted Auto Body",
            vendor_phone="+1-555-010-1000",
            vendor_gst_or_tax_id="27TRUSTED001",
            invoice_date="2026-11-15",
            line_items=[
                InvoiceLineItem(
                    description="Front Bumper Replacement",
                    quantity=1.0,
                    unit_price=claimed_total,
                    total=claimed_total,
                )
            ],
            grand_total=claimed_total,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="My front bumper was damaged on 2026-11-12.",
            claimed_incident_date="2026-11-12",
            claimed_damaged_parts=["front bumper"],
            incident_summary="Front bumper collision on 2026-11-12.",
        ),
    )


def _make_fraud_facts(claim_id_uuid) -> UnifiedClaimFacts:
    return UnifiedClaimFacts(
        claim_id=claim_id_uuid,
        damage_assessment=DamageAssessment(
            damaged_parts=["front bumper"],
            severity=DamageSeverity.MODERATE,
            incident_type="collision_impact",
            visual_anomalies=[],
            confidence=0.84,
            exif_report=ExifMetadataReport(
                has_exif=True,
                has_timestamp=True,
                datetime_original="2026:11:18 14:00:00",
                datetime_digitized="2026:11:18 14:00:00",
                modify_date="2026:11:18 14:00:00",
                is_stripped=False,
                is_edited_timestamp=False,
                flags=[],
            ),
        ),
        invoice_extraction=InvoiceExtraction(
            vendor_name="Shady Axle Garage",
            vendor_phone="+1-555-019-9999",
            vendor_gst_or_tax_id="27SHADY9999R1Z1",
            invoice_date="2026-11-10",
            line_items=[
                InvoiceLineItem(
                    description="Front Axle Replacement",
                    quantity=1.0,
                    unit_price=1200.0,
                    total=1200.0,
                )
            ],
            grand_total=1200.0,
        ),
        voice_transcript=VoiceTranscript(
            transcript_text="My rear bumper was hit on 2026-11-15.",
            claimed_incident_date="2026-11-15",
            claimed_damaged_parts=["rear bumper"],
            incident_summary="Rear bumper hit on 2026-11-15.",
        ),
    )


def test_crag_routing_and_query_rewrite_helpers() -> None:
    """Verify CRAG conditional routing, query expansion, and HITL trigger thresholds."""
    facts = _make_clean_facts(uuid4())

    low_conf_state = ClaimInvestigationState(
        claim_id=str(facts.claim_id),
        domain=ClaimDomain.AUTO.value,
        unified_facts=facts,
        retrieval_confidence=0.60,
        retry_count=0,
    )
    assert route_after_crag(low_conf_state) == "query_rewrite_node"

    max_retry_state = low_conf_state.model_copy(update={"retry_count": 2})
    assert route_after_crag(max_retry_state) == "forensics_auditor_node"

    high_conf_state = low_conf_state.model_copy(update={"retrieval_confidence": 0.85})
    assert route_after_crag(high_conf_state) == "forensics_auditor_node"

    rewritten = rewrite_policy_query(
        current_query="front bumper",
        domain="AUTO",
        facts=facts,
        retry_count=0,
    )
    assert "deductible" in rewritten.lower()
    assert "exclusion" in rewritten.lower()

    assert should_trigger_hitl(fraud_score=0.20, eligible_payout=1000.0, contradictions=[]) is False
    assert (
        should_trigger_hitl(
            fraud_score=0.0,
            eligible_payout=500.0,
            contradictions=[],
            security_risk_flag=True,
        )
        is True
    )
    assert should_trigger_hitl(fraud_score=0.65, eligible_payout=500.0, contradictions=[]) is True
    assert should_trigger_hitl(fraud_score=0.10, eligible_payout=25000.0, contradictions=[]) is True
    assert (
        should_trigger_hitl(
            fraud_score=0.50,
            eligible_payout=500.0,
            contradictions=[
                ContradictionFinding(
                    contradiction_type=ContradictionType.VISUAL_INVOICE_MISMATCH,
                    severity=ContradictionSeverity.HIGH,
                    severity_score=0.82,
                    title="Mismatch",
                    description="Billed unrelated part.",
                )
            ],
        )
        is True
    )


def test_claim_graph_compiles_with_memory_saver() -> None:
    """Verify cyclic LangGraph workflow compiles cleanly with MemorySaver."""
    graph = create_claim_graph(checkpointer=MemorySaver())
    expected_nodes = {
        "policy_retrieval_node",
        "crag_grader_node",
        "query_rewrite_node",
        "forensics_auditor_node",
        "payout_calculator_node",
        "hitl_gate_node",
        "finalize_settlement_node",
    }
    assert expected_nodes <= set(graph.nodes.keys())


def _build_mock_dependencies(
    *,
    policy_retriever,
    duplicate_matches: list[DuplicatePhotoMatch] | None = None,
    suspicious_vendor: bool = False,
) -> tuple[ClaimGraphDependencies, list[dict[str, object]]]:
    recorded_settlements: list[dict[str, object]] = []

    async def _mock_dup(phash: str, exclude_claim_id: str) -> dict[str, object]:
        matches = duplicate_matches or []
        return DuplicateImageHashResponse(
            phash=phash,
            exclude_claim_id=exclude_claim_id,
            is_duplicate_found=len(matches) > 0,
            match_count=len(matches),
            matches=matches,
        ).model_dump(mode="json")

    async def _mock_vendor(vendor_id_or_phone: str) -> dict[str, object]:
        return VendorHistoryResponse(
            query=vendor_id_or_phone,
            vendor_names=["Mock Vendor"],
            historical_claim_count=3 if suspicious_vendor else 1,
            rejected_or_flagged_count=2 if suspicious_vendor else 0,
            rejection_rate=0.67 if suspicious_vendor else 0.0,
            linked_claim_ids=["old-1", "old-2"] if suspicious_vendor else [],
            linked_claimants=["c-1", "c-2"] if suspicious_vendor else ["c-1"],
            is_suspicious=suspicious_vendor,
        ).model_dump(mode="json")

    def _mock_exif(
        exif_timestamp: str | None,
        incident_date: str,
        policy_start: str,
    ) -> dict[str, object]:
        return ExifTimelineResponse(
            is_consistent=bool(exif_timestamp),
            is_stripped=exif_timestamp is None,
            is_post_dated=False,
            exif_date="2026-11-12" if exif_timestamp else None,
            incident_date=incident_date,
            policy_start=policy_start,
            flags=[] if exif_timestamp else ["EXIF_TIMESTAMP_STRIPPED"],
            summary="OK" if exif_timestamp else "Stripped",
        ).model_dump(mode="json")

    async def _mock_record(
        claim_id: str,
        approved_amount: float,
        status: str,
        audit_notes: str,
    ) -> dict[str, object]:
        resp = ProvisionalSettlementResponse(
            audit_id=uuid4(),
            claim_id=claim_id,  # type: ignore[arg-type]
            approved_amount=approved_amount,
            status=status,
            audit_notes=audit_notes,
            record_hash="f" * 64,
            recorded_at=datetime.now(timezone.utc),
            immutable=True,
        ).model_dump(mode="json")
        recorded_settlements.append(resp)
        return resp

    deps = ClaimGraphDependencies(
        policy_retriever=policy_retriever,
        check_duplicate_image_hash_tool=_mock_dup,
        lookup_vendor_history_tool=_mock_vendor,
        verify_exif_timeline_tool=_mock_exif,
        calculate_deterministic_payout_tool=calculate_deterministic_payout,
        record_provisional_settlement_tool=_mock_record,
    )
    return deps, recorded_settlements


@pytest.mark.asyncio
async def test_claim_graph_auto_approval_low_risk_flow() -> None:
    """(a) Verify low-risk claim completes without HITL interrupt and auto-approves."""
    claim_uuid = uuid4()
    facts = _make_clean_facts(claim_uuid, claimed_total=1200.0)

    class _HighRelRetriever:
        async def retrieve_policy_clauses(
            self,
            policy_id: str,
            query: str,
            top_k: int = 5,
        ) -> list[PolicyClauseHit]:
            return [
                PolicyClauseHit(
                    clause_id="clause-page-2",
                    policy_id=policy_id,
                    page_number=2,
                    section_title="Section 2 Collision Coverage",
                    clause_text="Covers front bumper collision up to $20,000. Standard deductible is $500.",
                    coverage_limit=20000.0,
                    relevance_score=0.92,
                    is_exclusion=False,
                )
            ]

    deps, settlements = _build_mock_dependencies(policy_retriever=_HighRelRetriever())
    graph = create_claim_graph(dependencies=deps, checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": f"auto-{claim_uuid}"}}

    initial_state = ClaimInvestigationState(
        claim_id=str(claim_uuid),
        domain=ClaimDomain.AUTO.value,
        policy_id="POL-AUTO-001",
        policy_start_date="2026-01-01",
        unified_facts=facts,
        photo_phash="a1b2c3d4e5f60708",
    )

    result = await graph.ainvoke(initial_state, config=config)
    assert "__interrupt__" not in result

    report = EvidenceInvestigationReport.model_validate(result["final_report"])
    assert report.decision_status == "AUTO_APPROVED"
    assert report.requires_human_review is False
    assert report.human_decision is None
    assert report.approved_payout == 700.0  # $1200 claimed - $500 deductible
    assert report.fraud_score == 0.0
    assert report.retrieval_confidence >= 0.75
    assert result["retry_count"] == 0
    assert report.policy_citations[0].page_number == 2
    assert len(settlements) == 1
    assert settlements[0]["status"] == "AUTO_APPROVED"
    assert [entry.node for entry in report.audit_trail] == [
        "policy_retrieval_node",
        "crag_grader_node",
        "forensics_auditor_node",
        "payout_calculator_node",
        "hitl_gate_node",
        "finalize_settlement_node",
    ]


@pytest.mark.asyncio
async def test_claim_graph_crag_query_rewrite_retry_loop() -> None:
    """(b) Verify CRAG loops through query_rewrite_node when initial retrieval confidence < 0.75."""
    claim_uuid = uuid4()
    facts = _make_clean_facts(claim_uuid, claimed_total=1000.0)

    class _CyclicCragRetriever:
        def __init__(self) -> None:
            self.queries: list[str] = []

        async def retrieve_policy_clauses(
            self,
            policy_id: str,
            query: str,
            top_k: int = 5,
        ) -> list[PolicyClauseHit]:
            self.queries.append(query)
            call_num = len(self.queries)
            if call_num == 1:
                return [
                    PolicyClauseHit(
                        clause_id="weak-1",
                        policy_id=policy_id,
                        page_number=1,
                        section_title="Definitions",
                        clause_text="General policyholder definitions.",
                        relevance_score=0.40,
                    )
                ]
            if call_num == 2:
                return [
                    PolicyClauseHit(
                        clause_id="weak-2",
                        policy_id=policy_id,
                        page_number=1,
                        section_title="General Terms",
                        clause_text="Policy notice requirements.",
                        relevance_score=0.58,
                    )
                ]
            return [
                PolicyClauseHit(
                    clause_id="strong-page-4",
                    policy_id=policy_id,
                    page_number=4,
                    section_title="Section 4 Collision & Deductible",
                    clause_text="Front bumper collision coverage up to $15,000. Deductible is $250.",
                    coverage_limit=15000.0,
                    relevance_score=0.91,
                )
            ]

    retriever = _CyclicCragRetriever()
    deps, _settlements = _build_mock_dependencies(policy_retriever=retriever)
    graph = create_claim_graph(dependencies=deps, checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": f"crag-{claim_uuid}"}}

    initial_state = ClaimInvestigationState(
        claim_id=str(claim_uuid),
        domain=ClaimDomain.AUTO.value,
        policy_id="POL-AUTO-CRAG",
        policy_start_date="2026-01-01",
        unified_facts=facts,
    )

    result = await graph.ainvoke(initial_state, config=config)
    report = EvidenceInvestigationReport.model_validate(result["final_report"])

    assert len(retriever.queries) == 3
    assert result["retry_count"] == 2
    assert report.retrieval_confidence >= 0.75
    assert report.policy_citations[0].page_number == 4
    assert report.approved_payout == 750.0  # $1000 - $250 extracted deductible
    visited_nodes = [entry.node for entry in report.audit_trail]
    assert visited_nodes.count("query_rewrite_node") == 2
    assert visited_nodes.count("policy_retrieval_node") == 3


@pytest.mark.asyncio
async def test_claim_graph_hitl_interrupt_and_human_override_resume() -> None:
    """(c) Verify HITL interrupt() pauses high-risk claims and Command(resume=...) completes settlement."""
    claim_uuid = uuid4()
    facts = _make_fraud_facts(claim_uuid)

    class _HighRelRetriever:
        async def retrieve_policy_clauses(
            self,
            policy_id: str,
            query: str,
            top_k: int = 5,
        ) -> list[PolicyClauseHit]:
            return [
                PolicyClauseHit(
                    clause_id="clause-page-3",
                    policy_id=policy_id,
                    page_number=3,
                    section_title="Section 3 Collision & Exclusions",
                    clause_text="Covers bumper repair up to $20,000. Deductible is $500.",
                    coverage_limit=20000.0,
                    relevance_score=0.90,
                    is_exclusion=False,
                )
            ]

    deps, settlements = _build_mock_dependencies(
        policy_retriever=_HighRelRetriever(),
        duplicate_matches=[
            DuplicatePhotoMatch(
                matched_claim_id="older-claim-001",
                current_phash="f0f0f0f0f0f0f0f3",
                matched_phash="f0f0f0f0f0f0f0f0",
                hamming_distance=2,
            )
        ],
        suspicious_vendor=True,
    )
    checkpointer = MemorySaver()
    graph = create_claim_graph(dependencies=deps, checkpointer=checkpointer)
    config = {"configurable": {"thread_id": f"hitl-{claim_uuid}"}}

    initial_state = ClaimInvestigationState(
        claim_id=str(claim_uuid),
        domain=ClaimDomain.AUTO.value,
        policy_id="POL-AUTO-HITL",
        policy_start_date="2026-11-01",
        unified_facts=facts,
        photo_phash="f0f0f0f0f0f0f0f3",
    )

    paused_state = await graph.ainvoke(initial_state, config=config)
    assert "__interrupt__" in paused_state
    assert len(settlements) == 0  # Settlement must NOT be recorded prior to human review

    snapshot = await graph.aget_state(config)
    assert "hitl_gate_node" in snapshot.next

    resumed_state = await graph.ainvoke(
        Command(
            resume={
                "decision": "OVERRIDDEN",
                "reviewer_id": "senior-adjuster-7",
                "notes": "Override to partial bumper assessment only",
                "override_amount": 650.0,
            }
        ),
        config=config,
    )
    assert "__interrupt__" not in resumed_state

    report = EvidenceInvestigationReport.model_validate(resumed_state["final_report"])
    assert report.requires_human_review is True
    assert report.human_decision == "OVERRIDDEN"
    assert report.decision_status == "HUMAN_OVERRIDDEN"
    assert report.approved_payout == 650.0
    assert report.fraud_score >= 0.65
    assert report.policy_citations[0].page_number == 3
    assert len(settlements) == 1
    assert settlements[0]["status"] == "HUMAN_OVERRIDDEN"
    assert settlements[0]["approved_amount"] == 650.0
