from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.core.regional import FXConversionSnapshot
from app.schemas.agent import EvidenceInvestigationReport

# Import shared enums from dedicated module (breaks claim ↔ agent circular import)
from app.schemas.enums import ArtifactType, ClaimDomain, ClaimStatus
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    UnifiedClaimFacts,
)
from app.schemas.mcp_tools import DeterministicPayoutResponse

# Re-export enums so existing consumers can still do:
#   from app.schemas.claim import ClaimDomain, ClaimStatus, ArtifactType
__all__ = [
    "AdjusterDecisionRequest",
    "ArtifactType",
    "AuditVerificationResponse",
    "ClaimDomain",
    "ClaimProcessingResult",
    "ClaimStatus",
    "ClaimStatusResponse",
    "DecisionTraceStage",
    "EvidenceArtifactResponse",
    "FraudScoreComponent",
    "HealthResponse",
    "ReviewQueueItem",
    "ReviewQueueResponse",
    "StoredArtifactResult",
]


class StoredArtifactResult(BaseModel):
    """Result contract returned after uploading an artifact to object storage."""

    model_config = ConfigDict(frozen=True)

    artifact_type: ArtifactType
    original_filename: str
    content_type: str
    size_bytes: int = Field(ge=0)
    bucket: str
    object_key: str
    sha256_checksum: str = Field(min_length=64, max_length=64)
    perceptual_hash: str | None = None


class EvidenceArtifactResponse(BaseModel):
    """API response schema for a persisted evidence artifact."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    claim_id: UUID
    artifact_type: ArtifactType
    original_filename: str
    content_type: str
    size_bytes: int = Field(ge=0)
    bucket: str
    object_key: str
    sha256_checksum: str = Field(min_length=64, max_length=64)
    perceptual_hash: str | None = None
    created_at: datetime


class FraudScoreComponent(BaseModel):
    """Single explainable component contributing to (or isolated from) a claim's fraud score."""

    model_config = ConfigDict(frozen=True)

    signal: str
    label: str
    weight_delta: float = Field(ge=0.0, le=1.0)
    category: Literal["ACTUARIAL_RISK", "EVIDENCE_QUALITY", "SECURITY_GUARD"]
    detail: str


class DecisionTraceStage(BaseModel):
    """Single stage in the 5-stage Evidence-to-Decision investigation lineage."""

    model_config = ConfigDict(frozen=True)

    stage_number: int = Field(ge=1, le=5)
    stage_key: str
    title: str
    subtitle: str
    status: Literal["COMPLETED", "FLAGGED", "PENDING", "SKIPPED"]
    highlights: list[str] = Field(default_factory=list)


class AuditVerificationResponse(BaseModel):
    """Response contract returned by GET /api/v1/claims/{claim_id}/verify-audit."""

    model_config = ConfigDict(frozen=True)

    claim_id: str
    verified: bool
    sha256_digest: str = Field(min_length=64, max_length=64)
    algorithm: Literal["SHA-256"] = "SHA-256"
    verified_at: datetime


class ClaimStatusResponse(BaseModel):
    """API response schema for a claim and its uploaded evidence items."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    claim_id: UUID = Field(validation_alias=AliasChoices("claim_id", "id"))
    domain: ClaimDomain
    status: ClaimStatus
    task_id: str | None = None
    claimant_id: str | None = None
    policy_start_date: str | None = None
    currency_code: str = "USD"
    region_code: str = "US"
    fx_snapshot: FXConversionSnapshot | None = None
    asset_identifier: str | None = None
    requested_evidence_notes: str | None = None
    version: int = Field(default=1, ge=1)
    artifacts: list[EvidenceArtifactResponse] = Field(default_factory=list)
    unified_facts: UnifiedClaimFacts | None = None
    contradiction_report: ContradictionReport | None = None
    fraud_score: float | None = Field(default=None, ge=0.0, le=1.0)
    payout_breakdown: DeterministicPayoutResponse | None = None
    investigation_report: EvidenceInvestigationReport | None = None
    decision_trace: list[DecisionTraceStage] = Field(default_factory=list)
    fraud_score_breakdown: list[FraudScoreComponent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ClaimProcessingResult(BaseModel):
    """Structured output contract for the Celery claim-packet worker."""

    model_config = ConfigDict(frozen=True)

    claim_id: UUID
    previous_status: ClaimStatus
    status: ClaimStatus
    transitions: list[ClaimStatus]
    unified_facts: UnifiedClaimFacts | None = None
    contradiction_report: ContradictionReport | None = None
    fraud_score: float | None = Field(default=None, ge=0.0, le=1.0)
    payout_breakdown: DeterministicPayoutResponse | None = None
    investigation_report: EvidenceInvestigationReport | None = None
    requires_human_review: bool = False
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _default_requires_human_review(self) -> "ClaimProcessingResult":
        """Default requires_human_review from status when not explicitly provided."""
        if "requires_human_review" not in self.model_fields_set:
            object.__setattr__(
                self,
                "requires_human_review",
                self.status == ClaimStatus.AWAITING_HUMAN_REVIEW,
            )
        return self


class AdjusterDecisionRequest(BaseModel):
    """Request payload submitted by a human adjuster to resume a paused HITL claim."""

    model_config = ConfigDict(frozen=True)

    decision: Literal["APPROVED", "REJECTED", "OVERRIDDEN", "NEEDS_ADDITIONAL_EVIDENCE"]
    adjusted_amount: float | None = Field(default=None, ge=0.0)
    reviewer_notes: str = ""
    reviewer_id: str = "adjuster-01"
    requested_evidence_notes: str | None = None
    expected_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _overridden_requires_amount(self) -> "AdjusterDecisionRequest":
        """OVERRIDDEN decisions must supply a non-None adjusted_amount."""
        if self.decision == "OVERRIDDEN" and self.adjusted_amount is None:
            raise ValueError(
                "adjusted_amount is required when decision is OVERRIDDEN"
            )
        if (
            self.decision == "NEEDS_ADDITIONAL_EVIDENCE"
            and not (self.requested_evidence_notes or self.reviewer_notes).strip()
        ):
            raise ValueError(
                "requested_evidence_notes or reviewer_notes is required when "
                "decision is NEEDS_ADDITIONAL_EVIDENCE"
            )
        return self


class ReviewQueueItem(BaseModel):
    """Claim item paused at AWAITING_HUMAN_REVIEW in the adjuster review queue."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    claim_id: UUID = Field(validation_alias=AliasChoices("claim_id", "id"))
    domain: ClaimDomain
    status: ClaimStatus
    claimant_id: str | None = None
    currency_code: str = "USD"
    region_code: str = "US"
    fx_snapshot: FXConversionSnapshot | None = None
    asset_identifier: str | None = None
    requested_evidence_notes: str | None = None
    version: int = Field(default=1, ge=1)
    artifacts: list[EvidenceArtifactResponse] = Field(default_factory=list)
    unified_facts: UnifiedClaimFacts | None = None
    contradictions: list[ContradictionFinding] = Field(default_factory=list)
    contradiction_report: ContradictionReport | None = None
    fraud_score: float = Field(default=0.0, ge=0.0, le=1.0)
    payout_breakdown: DeterministicPayoutResponse | None = None
    created_at: datetime
    updated_at: datetime


class ReviewQueueResponse(BaseModel):
    """Response schema for GET /api/v1/claims/review-queue."""

    model_config = ConfigDict(frozen=True)

    items: list[ReviewQueueItem] = Field(default_factory=list)
    total: int = Field(ge=0)


class HealthResponse(BaseModel):
    """API health check response schema."""

    model_config = ConfigDict(frozen=True)

    status: Literal["ok"] = "ok"
