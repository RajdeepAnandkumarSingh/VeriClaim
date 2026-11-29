"""Pydantic v2 I/O contracts for Redis semantic caching and dynamic model routing."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.extraction import PolicyClauseHit

ModelTier = Literal["LOCAL_SLM", "FRONTIER_LLM"]
RoutingTaskType = Literal[
    "LINE_ITEM_CATEGORIZATION",
    "CONTRADICTION_REASONING",
    "POLICY_INTERPRETATION",
]


class SemanticCacheEntry(BaseModel):
    """Serialized policy-query embedding and clause hits persisted in Redis."""

    model_config = ConfigDict(frozen=True)

    policy_id: str
    query: str
    embedding: list[float]
    hits: list[PolicyClauseHit] = Field(default_factory=list)
    created_at_epoch: float = Field(ge=0.0)


class SemanticCacheLookupResult(BaseModel):
    """Result returned from SemanticPolicyCache.lookup."""

    model_config = ConfigDict(frozen=True)

    cache_hit: bool
    similarity: float = Field(default=0.0, ge=-1.0, le=1.0)
    hits: list[PolicyClauseHit] = Field(default_factory=list)
    latency_ms: float = Field(default=0.0, ge=0.0)
    matched_query: str | None = None


class ModelRoutingRequest(BaseModel):
    """Input contract for ModelRouter complexity evaluation and inference routing."""

    model_config = ConfigDict(frozen=True)

    task_type: RoutingTaskType = "LINE_ITEM_CATEGORIZATION"
    claimed_amount: float = Field(default=0.0, ge=0.0)
    contradiction_count: int = Field(default=0, ge=0)
    line_items: list[str] = Field(default_factory=list)
    ambiguity_score: float = Field(default=0.0, ge=0.0, le=1.0)


class ModelRoutingDecision(BaseModel):
    """Structured routing decision and optional SLM categorization output."""

    model_config = ConfigDict(frozen=True)

    routed_tier: ModelTier
    provider: str
    model_name: str
    reason: str
    categorized_items: dict[str, str] = Field(default_factory=dict)
    escalated: bool = False
