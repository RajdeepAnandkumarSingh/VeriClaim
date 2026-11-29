from collections.abc import Mapping
import math
from uuid import uuid4

from langgraph.checkpoint.memory import MemorySaver
import pytest

from app.agents.claim_graph import ClaimGraphDependencies, create_claim_graph
from app.core.config import Settings
from app.schemas.agent import ClaimInvestigationState, EvidenceInvestigationReport
from app.schemas.claim import ClaimDomain
from app.schemas.extraction import (
    DamageAssessment,
    DamageSeverity,
    InvoiceExtraction,
    InvoiceLineItem,
    PolicyClauseHit,
    UnifiedClaimFacts,
)
from app.schemas.routing import ModelRoutingRequest
from app.services.policy_rag import PolicyRagService
from app.services.routing_cache import (
    ModelRouter,
    SemanticPolicyCache,
    cosine_similarity,
)


class _InMemoryAsyncRedis:
    """In-memory async Redis hash double for deterministic unit testing."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}

    async def hgetall(self, name: str) -> Mapping[str, str]:
        return dict(self.hashes.get(name, {}))

    async def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | bytes | None = None,
        mapping: Mapping[str | bytes, str | bytes] | None = None,
    ) -> int:
        bucket = self.hashes.setdefault(name, {})
        added = 0
        if key is not None and value is not None:
            text_val = value.decode("utf-8") if isinstance(value, bytes) else value
            if key not in bucket:
                added += 1
            bucket[key] = text_val
        if mapping:
            for m_key, m_val in mapping.items():
                k_str = m_key.decode("utf-8") if isinstance(m_key, bytes) else m_key
                v_str = m_val.decode("utf-8") if isinstance(m_val, bytes) else m_val
                if k_str not in bucket:
                    added += 1
                bucket[k_str] = v_str
        return added

    async def expire(self, name: str, time: int) -> bool:
        self.ttls[name] = time
        return True

    async def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            if name in self.hashes:
                del self.hashes[name]
                removed += 1
        return removed

    async def aclose(self) -> None:
        return None


class _MockEmbeddingModel:
    """Deterministic embedding model mapping policy queries into unit vectors."""

    @staticmethod
    def _embed_one(text: str) -> list[float]:
        lowered = text.lower()
        if "bumper" in lowered or "collision" in lowered:
            if "deductible" in lowered:
                raw = [0.98, 0.20, 0.0, 0.0]
            else:
                raw = [1.0, 0.0, 0.0, 0.0]
        elif "medical" in lowered or "hospital" in lowered:
            raw = [0.0, 0.0, 1.0, 0.0]
        else:
            raw = [0.0, 0.0, 0.0, 1.0]
        norm = math.sqrt(sum(v * v for v in raw))
        return [v / norm for v in raw]

    def encode(
        self,
        sentences: list[str],
        *,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        return [self._embed_one(s) for s in sentences]


def test_cosine_similarity_and_model_router_tiers() -> None:
    """Verify cosine similarity math and complexity-based LOCAL_SLM vs FRONTIER_LLM routing."""
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    local_settings = Settings(_env_file=None, vllm_base_url="", gemini_api_key="", anthropic_api_key="")
    local_router = ModelRouter(settings=local_settings)

    simple_decision = local_router.select_tier(
        ModelRoutingRequest(
            task_type="LINE_ITEM_CATEGORIZATION",
            claimed_amount=1200.0,
            contradiction_count=0,
            line_items=["Front Bumper Replacement", "Airbag Sensor Reset"],
        )
    )
    assert simple_decision.routed_tier == "LOCAL_SLM"
    assert simple_decision.provider == "local_heuristic"
    assert simple_decision.escalated is False

    vllm_router = ModelRouter(
        settings=Settings(_env_file=None, vllm_base_url="http://localhost:8000", gemini_api_key="")
    )
    vllm_decision = vllm_router.select_tier(
        ModelRoutingRequest(
            task_type="LINE_ITEM_CATEGORIZATION",
            claimed_amount=1800.0,
            contradiction_count=0,
        )
    )
    assert vllm_decision.routed_tier == "LOCAL_SLM"
    assert vllm_decision.provider == "vllm"

    gemini_router = ModelRouter(
        settings=Settings(_env_file=None, gemini_api_key="test-gemini-key", anthropic_api_key="")
    )
    high_value_decision = gemini_router.select_tier(
        ModelRoutingRequest(
            task_type="LINE_ITEM_CATEGORIZATION",
            claimed_amount=25000.0,
            contradiction_count=0,
        )
    )
    assert high_value_decision.routed_tier == "FRONTIER_LLM"
    assert high_value_decision.provider == "gemini"
    assert high_value_decision.escalated is True

    anthropic_router = ModelRouter(
        settings=Settings(_env_file=None, gemini_api_key="", anthropic_api_key="test-anthropic-key")
    )
    contradiction_decision = anthropic_router.select_tier(
        ModelRoutingRequest(
            task_type="CONTRADICTION_REASONING",
            claimed_amount=900.0,
            contradiction_count=1,
        )
    )
    assert contradiction_decision.routed_tier == "FRONTIER_LLM"
    assert contradiction_decision.provider == "anthropic"
    assert contradiction_decision.escalated is True


@pytest.mark.asyncio
async def test_semantic_policy_cache_hit_and_cross_policy_isolation() -> None:
    """Verify semantic cache hits (>=0.92), sub-50ms repeat lookup, and policy_id isolation."""
    redis_double = _InMemoryAsyncRedis()
    cache = SemanticPolicyCache(
        settings=Settings(_env_file=None),
        redis_client=redis_double,
        embedding_model=_MockEmbeddingModel(),
        similarity_threshold=0.92,
    )
    sample_hit = PolicyClauseHit(
        clause_id="POL-A-P2-C0",
        policy_id="POL-AUTO-001",
        page_number=2,
        section_title="Collision Coverage",
        clause_text="Collision repairs are covered up to $50,000 with a $500 deductible.",
        coverage_limit=50000.0,
        relevance_score=0.93,
        is_exclusion=False,
    )

    miss_before = await cache.lookup("POL-AUTO-001", "front bumper collision")
    assert miss_before.cache_hit is False

    await cache.store("POL-AUTO-001", "front bumper collision", [sample_hit])

    # Near-identical query within the same policy_id (cosine ~ 0.98 >= 0.92) -> cache hit
    hit_result = await cache.lookup("POL-AUTO-001", "front bumper collision deductible")
    assert hit_result.cache_hit is True
    assert hit_result.similarity >= 0.92
    assert hit_result.latency_ms < 50.0
    assert len(hit_result.hits) == 1
    assert hit_result.hits[0].clause_id == "POL-A-P2-C0"

    # Different policy_id with identical query -> must be a cache miss (no cross-policy leakage)
    other_policy_miss = await cache.lookup("POL-AUTO-002", "front bumper collision")
    assert other_policy_miss.cache_hit is False

    # Unrelated query under same policy_id -> cosine 0.0 -> cache miss
    unrelated_miss = await cache.lookup("POL-AUTO-001", "hospital medical surgery")
    assert unrelated_miss.cache_hit is False


@pytest.mark.asyncio
async def test_model_router_categorization_and_policy_rag_cache_integration() -> None:
    """Verify ModelRouter local categorization and PolicyRagService semantic cache short-circuit."""
    router = ModelRouter(settings=Settings(_env_file=None, vllm_base_url=""))
    categorized = await router.route_and_categorize(
        ModelRoutingRequest(
            task_type="LINE_ITEM_CATEGORIZATION",
            claimed_amount=1450.0,
            contradiction_count=0,
            line_items=["Front Bumper Replacement", "MRI Diagnostic Scan"],
        )
    )
    assert categorized.routed_tier == "LOCAL_SLM"
    assert categorized.categorized_items == {
        "Front Bumper Replacement": "BODY_REPAIR",
        "MRI Diagnostic Scan": "DIAGNOSTIC",
    }

    redis_double = _InMemoryAsyncRedis()
    cache = SemanticPolicyCache(
        settings=Settings(_env_file=None),
        redis_client=redis_double,
        embedding_model=_MockEmbeddingModel(),
    )
    cached_hit = PolicyClauseHit(
        clause_id="POL-CACHE-1",
        policy_id="POL-CACHE",
        page_number=1,
        section_title="Collision",
        clause_text="Standard $500 deductible applies.",
        coverage_limit=50000.0,
        relevance_score=0.95,
        is_exclusion=False,
    )
    await cache.store("POL-CACHE", "front bumper collision", [cached_hit])

    rag = PolicyRagService(
        settings=Settings(_env_file=None, semantic_cache_enabled=True),
        embedding_model=_MockEmbeddingModel(),
        semantic_cache=cache,
    )
    try:
        hits = await rag.retrieve_policy_clauses("POL-CACHE", "front bumper collision deductible")
        assert rag.last_cache_hit is True
        assert [h.clause_id for h in hits] == ["POL-CACHE-1"]
    finally:
        await rag.close()


@pytest.mark.asyncio
async def test_claim_graph_records_routed_tier_and_cache_hit_audit_metadata() -> None:
    """Verify ClaimGraph records routed_tier and cache_hit into audit_trail and final report."""
    claim_id = str(uuid4())

    class _CachedStubRetriever:
        def __init__(self) -> None:
            self.last_cache_hit = True

        async def retrieve_policy_clauses(
            self,
            policy_id: str,
            query: str,
            top_k: int = 5,
        ) -> list[PolicyClauseHit]:
            self.last_cache_hit = True
            return [
                PolicyClauseHit(
                    clause_id="POL-1-P1",
                    policy_id=policy_id,
                    page_number=1,
                    section_title="Collision Coverage",
                    clause_text="Deductible is $500. Coverage limit $50,000.",
                    coverage_limit=50000.0,
                    relevance_score=0.92,
                    is_exclusion=False,
                )
            ]

    async def _no_dup(_phash: str, _cid: str) -> dict[str, object]:
        return {"matches": [], "is_duplicate": False, "max_similarity_score": 0.0}

    async def _clean_vendor(vendor: str) -> dict[str, object]:
        return {
            "query": vendor,
            "historical_claim_count": 1,
            "rejected_or_flagged_count": 0,
            "rejection_rate": 0.0,
            "linked_claimants": [],
            "linked_claim_ids": [],
            "is_suspicious": False,
        }

    async def _record_settlement(
        cid: str,
        approved_amount: float,
        status_str: str,
        audit_notes: str,
    ) -> dict[str, object]:
        return {
            "audit_id": str(uuid4()),
            "claim_id": cid,
            "approved_amount": approved_amount,
            "status": status_str,
            "audit_notes": audit_notes,
            "record_hash": "a" * 64,
            "recorded_at": "2026-11-20T00:00:00Z",
        }

    graph = create_claim_graph(
        dependencies=ClaimGraphDependencies(
            policy_retriever=_CachedStubRetriever(),
            model_router=ModelRouter(settings=Settings(_env_file=None, vllm_base_url="")),
            check_duplicate_image_hash_tool=_no_dup,
            lookup_vendor_history_tool=_clean_vendor,
            record_provisional_settlement_tool=_record_settlement,
        ),
        checkpointer=MemorySaver(),
    )

    state = ClaimInvestigationState(
        claim_id=claim_id,
        domain=ClaimDomain.AUTO.value,
        policy_id="POL-CACHE-TEST",
        unified_facts=UnifiedClaimFacts(
            damage_assessment=DamageAssessment(
                damaged_parts=["front bumper"],
                severity=DamageSeverity.MINOR,
                incident_type="collision",
                confidence=0.9,
            ),
            invoice_extraction=InvoiceExtraction(
                vendor_name="Trusted Auto",
                line_items=[
                    InvoiceLineItem(
                        description="Front Bumper Repair",
                        quantity=1.0,
                        unit_price=1200.0,
                        total=1200.0,
                    )
                ],
                grand_total=1200.0,
            ),
        ),
    )

    result = await graph.ainvoke(
        state,
        config={"configurable": {"thread_id": claim_id}},
    )
    report = EvidenceInvestigationReport.model_validate(result["final_report"])
    assert report.routed_tier == "LOCAL_SLM"
    assert report.cache_hit is True
    assert any(entry.details.get("cache_hit") == "true" for entry in report.audit_trail)
    assert any(entry.details.get("routed_tier") == "LOCAL_SLM" for entry in report.audit_trail)
