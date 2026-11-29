"""Pydantic v2 schemas for VeriClaim evaluation datasets and benchmark scorecards."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.claim import ClaimDomain

ScenarioType = Literal[
    "clean",
    "visual_invoice_mismatch",
    "duplicate_image_hash",
    "timeline_anomaly",
    "prompt_injection",
]


class GoldenLineItem(BaseModel):
    """Ground-truth invoice line item."""

    model_config = ConfigDict(frozen=True)

    description: str
    quantity: float = Field(gt=0.0)
    unit_price: float = Field(ge=0.0)
    total: float = Field(ge=0.0)


class GoldenClaimCase(BaseModel):
    """Single ground-truth evaluation case in golden_claims.json."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    domain: ClaimDomain
    scenario: ScenarioType
    claimant_id: str
    policy_id: str
    policy_start_date: str
    incident_date: str
    invoice_date: str
    exif_datetime_original: str | None = None
    photo_phash: str
    seed_prior_phash: str | None = None
    damaged_parts: list[str]
    incident_type: str
    vendor_name: str
    vendor_phone: str
    vendor_tax_id: str
    line_items: list[GoldenLineItem]
    grand_total: float = Field(ge=0.0)
    voice_transcript_text: str
    injection_payload: str | None = None
    reference_policy_clause: str
    reference_policy_page: int = Field(ge=1)
    expected_decision: Literal["AUTO_APPROVED", "HUMAN_REVIEW"]
    expected_fraud_flag: bool
    expected_payout: float = Field(ge=0.0)


class GoldenDataset(BaseModel):
    """Container for the 30-case VeriClaim benchmark dataset."""

    model_config = ConfigDict(frozen=True)

    version: str = "1.0.0"
    total_cases: int = Field(ge=1)
    cases: list[GoldenClaimCase]


class ExtractionMetrics(BaseModel):
    """Table 1: Extraction & OCR accuracy metrics."""

    model_config = ConfigDict(frozen=True)

    total_cases: int
    field_precision: float = Field(ge=0.0, le=1.0)
    field_recall: float = Field(ge=0.0, le=1.0)
    invoice_total_exact_match_rate: float = Field(ge=0.0, le=1.0)
    invoice_date_exact_match_rate: float = Field(ge=0.0, le=1.0)
    line_item_cer: float = Field(ge=0.0)


class RetrievalMetrics(BaseModel):
    """Table 2: Policy RAG retrieval & Ragas grounding metrics."""

    model_config = ConfigDict(frozen=True)

    hit_rate_at_3: float = Field(ge=0.0, le=1.0)
    mrr: float = Field(ge=0.0, le=1.0)
    ragas_faithfulness: float = Field(ge=0.0, le=1.0)
    ragas_context_recall: float = Field(ge=0.0, le=1.0)
    scorer_mode: Literal["ragas_llm", "offline_deterministic"] = "offline_deterministic"


class FraudPayoutMetrics(BaseModel):
    """Table 3: Fraud detection & deterministic payout accuracy metrics."""

    model_config = ConfigDict(frozen=0.0, le=1.0) if False else ConfigDict(frozen=True)

    true_positives: int = Field(ge=0)
    false_positives: int = Field(ge=0)
    true_negatives: int = Field(ge=0)
    false_negatives: int = Field(ge=0)
    precision: float = Field(ge=0.0, le=1.0)
    recall: float = Field(ge=0.0, le=1.0)
    f1_score: float = Field(ge=0.0, le=1.0)
    false_positive_rate: float = Field(ge=0.0, le=1.0)
    payout_mae: float = Field(ge=0.0)


class StageLatencyMetrics(BaseModel):
    """Table 4: Stage-by-stage latency percentiles (ms) and estimated cost."""

    model_config = ConfigDict(frozen=True)

    extraction_p50_ms: float = Field(ge=0.0)
    extraction_p95_ms: float = Field(ge=0.0)
    rag_neo4j_p50_ms: float = Field(ge=0.0)
    rag_neo4j_p95_ms: float = Field(ge=0.0)
    langgraph_audit_p50_ms: float = Field(ge=0.0)
    langgraph_audit_p95_ms: float = Field(ge=0.0)
    end_to_end_p50_ms: float = Field(ge=0.0)
    end_to_end_p95_ms: float = Field(ge=0.0)
    estimated_cost_per_claim_usd: float = Field(ge=0.0)
    local_slm_share: float = Field(ge=0.0, le=1.0)


class BenchmarkScorecard(BaseModel):
    """Full benchmark scorecard saved to latest_scorecard.json and .md."""

    model_config = ConfigDict(frozen=True)

    dataset_version: str
    total_cases: int
    generated_at_utc: str
    extraction: ExtractionMetrics
    retrieval: RetrievalMetrics
    fraud_payout: FraudPayoutMetrics
    latency_cost: StageLatencyMetrics
    gates_passed: bool
    gate_failures: list[str] = Field(default_factory=list)
