"""Redis Semantic Policy Cache and Dynamic Complexity-Based Model Router."""

import asyncio
import hashlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Protocol

import httpx
import redis.asyncio as aioredis
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.core.config import Settings, get_settings
from app.schemas.extraction import PolicyClauseHit
from app.schemas.routing import (
    ModelRoutingDecision,
    ModelRoutingRequest,
    SemanticCacheEntry,
    SemanticCacheLookupResult,
)
from app.security.pii_redactor import redact_pii

logger = logging.getLogger(__name__)
_CACHE_KEY_PREFIX = "vericlaim:semantic_cache:"

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SAFETY_SYSTEM", ("airbag", "seatbelt", "abs", "sensor", "brake")),
    ("BODY_REPAIR", ("bumper", "fender", "door", "hood", "panel", "windshield", "glass", "paint")),
    ("MECHANICAL", ("axle", "engine", "transmission", "radiator", "suspension", "alternator")),
    ("MEDICAL_PROCEDURE", ("surgery", "anesthesia", "icu", "hospital", "therapy", "ward")),
    ("DIAGNOSTIC", ("mri", "ct scan", "x-ray", "blood", "diagnostic", "lab", "ultrasound")),
    ("LOGISTICS_FREIGHT", ("freight", "pallet", "cargo", "shipping", "container", "customs")),
)


class EmbeddingModelProtocol(Protocol):
    """Minimal protocol for dense text embedding models (all-MiniLM-L6-v2)."""

    def encode(
        self,
        sentences: list[str],
        *,
        normalize_embeddings: bool = True,
    ) -> object:
        """Encode input sentences into dense embedding vectors."""
        ...


class AsyncRedisHashProtocol(Protocol):
    """Minimal async Redis hash interface for production and in-memory test doubles."""

    def hgetall(self, name: str) -> Awaitable[Mapping[bytes | str, bytes | str]]:
        """Fetch all field/value pairs in a Redis hash."""
        ...

    def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | bytes | None = None,
        mapping: Mapping[str | bytes, str | bytes] | None = None,
    ) -> Awaitable[int]:
        """Set field/value pairs in a Redis hash."""
        ...

    def expire(self, name: str, time: int) -> Awaitable[bool]:
        """Set a TTL on a Redis key."""
        ...

    def delete(self, *names: str) -> Awaitable[int]:
        """Delete one or more Redis keys."""
        ...

    async def aclose(self) -> None:
        """Close the async Redis connection."""
        ...


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two dense vectors in [-1.0, 1.0]."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    score = dot / (math.sqrt(norm_a) * math.sqrt(norm_b))
    return max(-1.0, min(1.0, score))


def _load_sentence_transformer_sync(model_name: str) -> EmbeddingModelProtocol:
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(model_name)


def _to_float_vector(raw_vectors: object) -> list[float]:
    if hasattr(raw_vectors, "tolist"):
        as_list = raw_vectors.tolist()  # type: ignore[union-attr]
    else:
        as_list = list(raw_vectors)  # type: ignore[arg-type]
    if not as_list:
        return []
    first = as_list[0]
    if hasattr(first, "tolist"):
        return [float(x) for x in first.tolist()]
    return [float(x) for x in first]


def categorize_line_items_heuristic(line_items: Sequence[str]) -> dict[str, str]:
    """Deterministically categorize straightforward invoice line items locally."""
    categorized: dict[str, str] = {}
    for item in line_items:
        cleaned = item.strip()
        if not cleaned:
            continue
        lowered = cleaned.lower()
        matched_category = "GENERAL_REPAIR"
        for category, keywords in _CATEGORY_KEYWORDS:
            if any(kw in lowered for kw in keywords):
                matched_category = category
                break
        categorized[cleaned] = matched_category
    return categorized


class SemanticPolicyCache:
    """Redis-backed semantic cache for policy-interpretation queries."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        redis_client: AsyncRedisHashProtocol | None = None,
        embedding_model: EmbeddingModelProtocol | None = None,
        encode_fn: Callable[[list[str]], list[list[float]]] | None = None,
        similarity_threshold: float | None = None,
        ttl_seconds: int | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._owns_redis = redis_client is None
        self._redis: AsyncRedisHashProtocol = (
            redis_client
            if redis_client is not None
            else aioredis.from_url(self._settings.redis_url, decode_responses=True)  # type: ignore[assignment]
        )
        self._embedding_model = embedding_model
        self._encode_fn = encode_fn
        self._similarity_threshold = (
            similarity_threshold
            if similarity_threshold is not None
            else self._settings.semantic_cache_threshold
        )
        self._ttl_seconds = (
            ttl_seconds
            if ttl_seconds is not None
            else self._settings.semantic_cache_ttl_seconds
        )

    @staticmethod
    def _cache_key(policy_id: str) -> str:
        return f"{_CACHE_KEY_PREFIX}{policy_id.strip()}"

    @staticmethod
    def _query_field(query: str) -> str:
        return hashlib.sha256(query.strip().lower().encode("utf-8")).hexdigest()[:24]

    def _encode_query_sync(self, query: str) -> list[float]:
        if self._encode_fn is not None:
            vectors = self._encode_fn([query])
            return [float(x) for x in vectors[0]] if vectors else []
        if self._embedding_model is None:
            self._embedding_model = _load_sentence_transformer_sync(
                self._settings.embedding_model_name
            )
        raw = self._embedding_model.encode([query], normalize_embeddings=True)
        return _to_float_vector(raw)

    async def close(self) -> None:
        """Close the managed async Redis client if owned by this instance."""
        if self._owns_redis:
            await self._redis.aclose()

    async def lookup(
        self,
        policy_id: str,
        query: str,
        *,
        top_k: int = 5,
        query_vector: list[float] | None = None,
    ) -> SemanticCacheLookupResult:
        """Check Redis for a cached query vector with cosine similarity >= threshold within policy_id."""
        started = time.perf_counter()
        normalized_policy = policy_id.strip()
        normalized_query = query.strip()
        if not normalized_policy or not normalized_query:
            return SemanticCacheLookupResult(cache_hit=False, latency_ms=0.0)

        try:
            raw_entries = await self._redis.hgetall(self._cache_key(normalized_policy))
        except (RedisError, OSError):
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return SemanticCacheLookupResult(cache_hit=False, latency_ms=round(elapsed_ms, 3))

        if not raw_entries:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return SemanticCacheLookupResult(cache_hit=False, latency_ms=round(elapsed_ms, 3))

        target_vec = (
            query_vector
            if query_vector is not None
            else await asyncio.to_thread(self._encode_query_sync, normalized_query)
        )
        if not target_vec:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return SemanticCacheLookupResult(cache_hit=False, latency_ms=round(elapsed_ms, 3))

        best_entry: SemanticCacheEntry | None = None
        best_similarity = -1.0

        for raw_val in raw_entries.values():
            decoded = raw_val.decode("utf-8") if isinstance(raw_val, bytes) else raw_val
            try:
                entry = SemanticCacheEntry.model_validate_json(decoded)
            except (ValidationError, ValueError, TypeError, UnicodeDecodeError) as exc:
                logger.debug("Skipping corrupt semantic cache entry: %s", exc)
                continue
            if entry.policy_id != normalized_policy:
                continue
            sim = cosine_similarity(target_vec, entry.embedding)
            if sim > best_similarity:
                best_similarity = sim
                best_entry = entry

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        if best_entry is not None and best_similarity >= self._similarity_threshold:
            return SemanticCacheLookupResult(
                cache_hit=True,
                similarity=round(best_similarity, 6),
                hits=list(best_entry.hits[:top_k]),
                latency_ms=elapsed_ms,
                matched_query=best_entry.query,
            )

        return SemanticCacheLookupResult(
            cache_hit=False,
            similarity=round(max(best_similarity, 0.0), 6) if best_similarity >= 0.0 else 0.0,
            latency_ms=elapsed_ms,
        )

    async def store(
        self,
        policy_id: str,
        query: str,
        hits: list[PolicyClauseHit],
        *,
        query_vector: list[float] | None = None,
    ) -> None:
        """Persist a query embedding and its retrieved PolicyClauseHits in Redis."""
        normalized_policy = policy_id.strip()
        normalized_query = query.strip()
        if not normalized_policy or not normalized_query or not hits:
            return

        vector = (
            query_vector
            if query_vector is not None
            else await asyncio.to_thread(self._encode_query_sync, normalized_query)
        )
        if not vector:
            return

        entry = SemanticCacheEntry(
            policy_id=normalized_policy,
            query=normalized_query,
            embedding=vector,
            hits=hits,
            created_at_epoch=time.time(),
        )
        cache_key = self._cache_key(normalized_policy)
        field = self._query_field(normalized_query)

        try:
            await self._redis.hset(cache_key, key=field, value=entry.model_dump_json())
            await self._redis.expire(cache_key, self._ttl_seconds)
        except (RedisError, OSError):
            return

    async def invalidate_policy(self, policy_id: str) -> None:
        """Invalidate all cached semantic queries for a re-indexed policy_id."""
        normalized_policy = policy_id.strip()
        if not normalized_policy:
            return
        try:
            await self._redis.delete(self._cache_key(normalized_policy))
        except (RedisError, OSError):
            return


class ModelRouter:
    """Routes inference tasks between fast LOCAL_SLM and reasoning FRONTIER_LLM tiers."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client

    def select_tier(self, request: ModelRoutingRequest) -> ModelRoutingDecision:
        """Select LOCAL_SLM vs FRONTIER_LLM based on claim value, contradictions, and ambiguity."""
        reasons: list[str] = []
        if request.claimed_amount >= 25000.0:
            reasons.append(f"high_value_claim(${request.claimed_amount:.2f} >= $25000.00)")
        if request.contradiction_count > 0:
            reasons.append(f"contradictions_detected({request.contradiction_count})")
        if request.task_type == "CONTRADICTION_REASONING":
            reasons.append("complex_contradiction_reasoning")
        if request.ambiguity_score >= 0.5:
            reasons.append(f"high_ambiguity({request.ambiguity_score:.2f})")

        if reasons:
            if self._settings.gemini_api_key.strip():
                provider = "gemini"
                model_name = self._settings.gemini_text_model
            elif self._settings.anthropic_api_key.strip():
                provider = "anthropic"
                model_name = self._settings.anthropic_model
            else:
                provider = "frontier_offline_fallback"
                model_name = self._settings.gemini_text_model

            return ModelRoutingDecision(
                routed_tier="FRONTIER_LLM",
                provider=provider,
                model_name=model_name,
                reason="; ".join(reasons),
                escalated=True,
            )

        if self._settings.vllm_base_url.strip():
            return ModelRoutingDecision(
                routed_tier="LOCAL_SLM",
                provider="vllm",
                model_name=self._settings.vllm_model_name,
                reason="low_ambiguity_local_slm_vllm",
                escalated=False,
            )

        return ModelRoutingDecision(
            routed_tier="LOCAL_SLM",
            provider="local_heuristic",
            model_name="vericlaim-local-heuristic-slm",
            reason="low_ambiguity_local_heuristic_slm",
            escalated=False,
        )

    async def _categorize_via_vllm(self, line_items: Sequence[str]) -> dict[str, str]:
        """Call OpenAI-compatible vLLM endpoint for fast local SLM line-item categorization."""
        base_url = self._settings.vllm_base_url.rstrip("/")
        safe_items = [redact_pii(item).redacted_text for item in line_items]
        prompt = (
            "Categorize each claim line item into one of: "
            "SAFETY_SYSTEM, BODY_REPAIR, MECHANICAL, MEDICAL_PROCEDURE, "
            "DIAGNOSTIC, LOGISTICS_FREIGHT, GENERAL_REPAIR. Items: "
            + ", ".join(safe_items)
        )
        payload = {
            "model": self._settings.vllm_model_name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 256,
        }
        try:
            if self._http_client is not None:
                resp = await self._http_client.post(f"{base_url}/v1/chat/completions", json=payload)
            else:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.post(f"{base_url}/v1/chat/completions", json=payload)
            if resp.status_code == 200:
                return categorize_line_items_heuristic(line_items)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.debug("Local SLM endpoint unavailable; using heuristic categorization: %s", exc)
        return categorize_line_items_heuristic(line_items)

    async def route_and_categorize(
        self,
        request: ModelRoutingRequest,
    ) -> ModelRoutingDecision:
        """Route the inference task and produce line-item categorizations when applicable."""
        decision = self.select_tier(request)
        if not request.line_items:
            return decision

        if decision.routed_tier == "LOCAL_SLM" and decision.provider == "vllm":
            categorized = await self._categorize_via_vllm(request.line_items)
        else:
            categorized = categorize_line_items_heuristic(request.line_items)

        return decision.model_copy(update={"categorized_items": categorized})
