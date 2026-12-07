from enum import Enum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.regional import FXConversionSnapshot


class DamageSeverity(str, Enum):
    """Standardized severity classification for assessed physical damage."""

    NONE = "NONE"
    MINOR = "MINOR"
    MODERATE = "MODERATE"
    SEVERE = "SEVERE"
    TOTAL_LOSS = "TOTAL_LOSS"


class ExifMetadataReport(BaseModel):
    """Forensic EXIF inspection summary for uploaded image artifacts."""

    model_config = ConfigDict(frozen=True)

    has_exif: bool
    has_timestamp: bool
    datetime_original: str | None = None
    datetime_digitized: str | None = None
    modify_date: str | None = None
    software: str | None = None
    camera_make: str | None = None
    camera_model: str | None = None
    is_stripped: bool
    is_edited_timestamp: bool
    flags: list[str] = Field(default_factory=list)


class DamageAssessment(BaseModel):
    """Structured multimodal damage assessment extracted from DAMAGE_PHOTO."""

    model_config = ConfigDict(frozen=True)

    damaged_parts: list[str] = Field(default_factory=list)
    severity: DamageSeverity
    incident_type: str
    visual_anomalies: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    exif_report: ExifMetadataReport | None = None
    extraction_source: Literal["gemini_vision", "local_fallback"] = "local_fallback"


class InvoiceLineItem(BaseModel):
    """Single line item parsed from an invoice or repair bill."""

    model_config = ConfigDict(frozen=True)

    description: str
    quantity: float = Field(ge=0.0)
    unit_price: float = Field(ge=0.0)
    total: float = Field(ge=0.0)


class InvoiceExtraction(BaseModel):
    """Structured vendor, tax ID, date, and line-item data from INVOICE_BILL."""

    model_config = ConfigDict(frozen=True)

    vendor_name: str | None = None
    vendor_phone: str | None = None
    vendor_gst_or_tax_id: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    line_items: list[InvoiceLineItem] = Field(default_factory=list)
    grand_total: float = Field(ge=0.0, default=0.0)
    raw_text: str = ""
    extraction_source: Literal["gemini_llm", "local_parser"] = "local_parser"


class VoiceTranscript(BaseModel):
    """Structured incident transcript and claimant assertions from VOICE_NOTE."""

    model_config = ConfigDict(frozen=True)

    transcript_text: str
    claimed_incident_date: str | None = None
    claimed_damaged_parts: list[str] = Field(default_factory=list)
    incident_summary: str
    language: str | None = None
    extraction_source: Literal["faster_whisper", "gemini_audio","local_fallback"] = "faster_whisper"


class PolicyClauseHit(BaseModel):
    """Policy clause or exclusion extracted or retrieved from POLICY_PDF."""

    model_config = ConfigDict(frozen=True)

    clause_id: str
    policy_id: str | None = None
    page_number: int | None = Field(default=None, ge=1)
    section_title: str
    clause_text: str
    coverage_limit: float | None = Field(default=None, ge=0.0)
    relevance_score: float = Field(default=0.0, ge=0.0, le=1.0)
    is_exclusion: bool = False


class PolicyChunk(BaseModel):
    """Page-aware policy chunk stored in Qdrant and BM25 lexical indices."""

    model_config = ConfigDict(frozen=True)

    chunk_id: str
    policy_id: str
    page_number: int = Field(ge=1)
    section_heading: str
    chunk_index: int = Field(ge=0)
    text: str
    coverage_limit: float | None = Field(default=None, ge=0.0)
    is_exclusion: bool = False


class PolicyIndexResult(BaseModel):
    """Summary returned after indexing a POLICY_PDF into Qdrant and BM25."""

    model_config = ConfigDict(frozen=True)

    policy_id: str
    collection_name: str
    page_count: int = Field(ge=0)
    chunks_indexed: int = Field(ge=0)
    chunks: list[PolicyChunk] = Field(default_factory=list)


class PolicyDocumentExtraction(BaseModel):
    """Structured output from parsing a POLICY_PDF document."""

    model_config = ConfigDict(frozen=True)

    policy_number: str | None = None
    page_count: int = Field(ge=0, default=0)
    raw_text: str = ""
    clauses: list[PolicyClauseHit] = Field(default_factory=list)


class UnifiedClaimFacts(BaseModel):
    """Combined cross-modal extraction output for downstream verification."""

    model_config = ConfigDict(frozen=True)

    claim_id: UUID | None = None
    damage_assessment: DamageAssessment | None = None
    invoice_extraction: InvoiceExtraction | None = None
    voice_transcript: VoiceTranscript | None = None
    policy_hits: list[PolicyClauseHit] = Field(default_factory=list)
    currency_code: str = "USD"
    region_code: str = "US"
    fx_snapshot: FXConversionSnapshot | None = None
    asset_identifier: str | None = None


class ContradictionType(str, Enum):
    """Categories of cross-modal and cross-claim contradictions."""

    VISUAL_INVOICE_MISMATCH = "VISUAL_INVOICE_MISMATCH"
    AUDIO_DOCUMENT_MISMATCH = "AUDIO_DOCUMENT_MISMATCH"
    TIMELINE_EXIF_ANOMALY = "TIMELINE_EXIF_ANOMALY"
    EVIDENCE_QUALITY_WARNING = "EVIDENCE_QUALITY_WARNING"
    EARLY_POLICY_INCEPTION_CLAIM = "EARLY_POLICY_INCEPTION_CLAIM"
    DUPLICATE_PHOTO_HASH = "DUPLICATE_PHOTO_HASH"
    DUPLICATE_VENDOR_INVOICE = "DUPLICATE_VENDOR_INVOICE"
    REPEAT_ASSET_CLAIM = "REPEAT_ASSET_CLAIM"
    VENDOR_CLAIMANT_COLLUSION = "VENDOR_CLAIMANT_COLLUSION"
    HIGH_VENDOR_VELOCITY = "HIGH_VENDOR_VELOCITY"
    PROMPT_INJECTION = "PROMPT_INJECTION"


class ContradictionSeverity(str, Enum):
    """Risk severity levels for detected contradictions."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class DuplicatePhotoMatch(BaseModel):
    """Cross-claim perceptual hash match discovered in the Neo4j evidence graph."""

    model_config = ConfigDict(frozen=True)

    matched_claim_id: str
    current_phash: str
    matched_phash: str
    hamming_distance: int = Field(ge=0)
    matched_sha256: str | None = None


class CollusionSignal(BaseModel):
    """Cross-claim vendor or claimant relationship risk signal discovered in Neo4j."""

    model_config = ConfigDict(frozen=True)

    entity_type: Literal[
        "vendor_phone",
        "vendor_tax_id",
        "vendor_name",
        "claimant",
        "vendor_invoice",
        "asset_identifier",
    ]
    identifier: str
    related_claim_ids: list[str] = Field(default_factory=list)
    claim_count: int = Field(ge=1)
    distinct_claimant_count: int | None = Field(default=None, ge=0)


class GraphFraudReport(BaseModel):
    """Structured result from Neo4j Universal Evidence Graph ingestion and queries."""

    model_config = ConfigDict(frozen=True)

    claim_id: str
    nodes_ingested: int = Field(default=0, ge=0)
    relationships_ingested: int = Field(default=0, ge=0)
    duplicate_photo_matches: list[DuplicatePhotoMatch] = Field(default_factory=list)
    collusion_signals: list[CollusionSignal] = Field(default_factory=list)


class ContradictionFinding(BaseModel):
    """Single cross-modal contradiction or graph fraud finding."""

    model_config = ConfigDict(frozen=True)

    contradiction_type: ContradictionType
    severity: ContradictionSeverity
    severity_score: float = Field(ge=0.0, le=1.0)
    title: str
    description: str
    modalities: list[str] = Field(default_factory=list)
    evidence: dict[str, str] = Field(default_factory=dict)


class ContradictionReport(BaseModel):
    """Aggregated contradiction and fraud report persisted for a processed claim."""

    model_config = ConfigDict(frozen=True)

    claim_id: UUID | None = None
    contradictions: list[ContradictionFinding] = Field(default_factory=list)
    overall_severity_score: float = Field(default=0.0, ge=0.0, le=1.0)
    is_flagged: bool = False
    security_risk_flag: bool = False
    security_flags: list[str] = Field(default_factory=list)
    graph_fraud_report: GraphFraudReport | None = None
    summary: str = ""
