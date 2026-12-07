from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.extraction import DuplicatePhotoMatch

McpErrorCode = Literal[
    "ERR_DUPLICATE_SETTLEMENT",
    "ERR_MISSING_ARTIFACT",
    "ERR_GRAPH_UNAVAILABLE",
    "ERR_VALIDATION",
]


class McpToolError(BaseModel):
    """Structured error contract returned by VeriClaim MCP tools."""

    model_config = ConfigDict(frozen=True)

    ok: Literal[False] = False
    error_code: McpErrorCode
    message: str
    details: dict[str, str] = Field(default_factory=dict)


class DuplicateImageHashRequest(BaseModel):
    """Input contract for the check_duplicate_image_hash MCP tool."""

    model_config = ConfigDict(frozen=True)

    phash: str = Field(min_length=1)
    exclude_claim_id: str = Field(min_length=1)


class DuplicateImageHashResponse(BaseModel):
    """Output contract returned by check_duplicate_image_hash."""

    model_config = ConfigDict(frozen=True)

    phash: str
    exclude_claim_id: str
    max_hamming_distance: int = Field(default=5, ge=0)
    is_duplicate_found: bool
    match_count: int = Field(ge=0)
    matches: list[DuplicatePhotoMatch] = Field(default_factory=list)


class VendorHistoryRequest(BaseModel):
    """Input contract for the lookup_vendor_history MCP tool."""

    model_config = ConfigDict(frozen=True)

    vendor_id_or_phone: str = Field(min_length=1)


class VendorHistoryResponse(BaseModel):
    """Output contract returned by lookup_vendor_history."""

    model_config = ConfigDict(frozen=True)

    query: str
    vendor_names: list[str] = Field(default_factory=list)
    historical_claim_count: int = Field(ge=0)
    rejected_or_flagged_count: int = Field(ge=0)
    rejection_rate: float = Field(ge=0.0, le=1.0)
    linked_claim_ids: list[str] = Field(default_factory=list)
    linked_claimants: list[str] = Field(default_factory=list)
    is_suspicious: bool = False


class ExifTimelineRequest(BaseModel):
    """Input contract for the verify_exif_timeline MCP tool."""

    model_config = ConfigDict(frozen=True)

    exif_timestamp: str | None = None
    incident_date: str = Field(min_length=1)
    policy_start: str = Field(min_length=1)


class ExifTimelineResponse(BaseModel):
    """Output contract returned by verify_exif_timeline."""

    model_config = ConfigDict(frozen=True)

    is_consistent: bool
    is_stripped: bool
    is_post_dated: bool
    exif_date: str | None = None
    incident_date: str
    policy_start: str
    flags: list[str] = Field(default_factory=list)
    summary: str


class DeterministicPayoutRequest(BaseModel):
    """Input contract for the calculate_deterministic_payout MCP tool."""

    model_config = ConfigDict(frozen=True)

    claimed_amount: float = Field(ge=0.0)
    deductible: float = Field(ge=0.0)
    coverage_cap: float = Field(ge=0.0)
    depreciation_pct: float = Field(ge=0.0, le=100.0)
    excluded_items_total: float = Field(ge=0.0)
    currency_code: str = "USD"
    voluntary_deductible: float = Field(default=0.0, ge=0.0)
    sub_limits: dict[str, float] | None = None
    category_amounts: dict[str, float] | None = None
    zero_depreciation: bool = False
    copay_percent: float = Field(default=0.0, ge=0.0, le=100.0)


class DuplicateVendorInvoiceRequest(BaseModel):
    """Input contract for detecting duplicate (vendor, invoice_number) pairs across claims."""

    model_config = ConfigDict(frozen=True)

    exclude_claim_id: str = Field(min_length=1)
    invoice_number: str = Field(min_length=1)
    vendor_name: str | None = None
    vendor_tax_id: str | None = None


class DuplicateVendorInvoiceResponse(BaseModel):
    """Output contract returned by check_duplicate_vendor_invoice."""

    model_config = ConfigDict(frozen=True)

    invoice_number: str
    vendor_identifier: str
    is_duplicate_found: bool
    matched_claim_ids: list[str] = Field(default_factory=list)


class RepeatAssetClaimRequest(BaseModel):
    """Input contract for checking prior claims linked to the same physical/member asset."""

    model_config = ConfigDict(frozen=True)

    exclude_claim_id: str = Field(min_length=1)
    asset_identifier: str = Field(min_length=1)


class RepeatAssetClaimResponse(BaseModel):
    """Output contract returned by check_repeat_asset_claim."""

    model_config = ConfigDict(frozen=True)

    asset_identifier: str
    is_repeat_asset_found: bool
    prior_claim_ids: list[str] = Field(default_factory=list)


class PayoutStepBreakdown(BaseModel):
    """Single deterministic arithmetic step for payout auditability."""

    model_config = ConfigDict(frozen=True)

    step: str
    formula: str
    amount: float


class DeterministicPayoutResponse(BaseModel):
    """Output contract returned by calculate_deterministic_payout."""

    model_config = ConfigDict(frozen=True)

    claimed_amount: float = Field(ge=0.0)
    excluded_items_total: float = Field(ge=0.0)
    eligible_after_exclusions: float = Field(ge=0.0)
    sub_limit_reduction: float = Field(default=0.0, ge=0.0)
    depreciation_pct: float = Field(ge=0.0, le=100.0)
    depreciation_amount: float = Field(ge=0.0)
    after_depreciation: float = Field(ge=0.0)
    deductible_applied: float = Field(ge=0.0)
    voluntary_deductible_applied: float = Field(default=0.0, ge=0.0)
    after_deductible: float = Field(ge=0.0)
    copay_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    copay_amount: float = Field(default=0.0, ge=0.0)
    coverage_cap: float = Field(ge=0.0)
    cap_reduction: float = Field(ge=0.0)
    approved_payout: float = Field(ge=0.0)
    currency_code: str = "USD"
    calculation_steps: list[PayoutStepBreakdown] = Field(default_factory=list)


class ProvisionalSettlementRequest(BaseModel):
    """Input contract for the record_provisional_settlement MCP tool."""

    model_config = ConfigDict(frozen=True)

    claim_id: UUID
    approved_amount: float = Field(ge=0.0)
    status: str = Field(min_length=1, max_length=64)
    audit_notes: str = Field(min_length=1)
    step_id: str = Field(default="finalize_settlement", min_length=1, max_length=64)
    idempotency_key: str | None = None


class ProvisionalSettlementResponse(BaseModel):
    """Output contract returned by record_provisional_settlement."""

    model_config = ConfigDict(frozen=True)

    ok: bool = True
    audit_id: UUID
    claim_id: UUID
    approved_amount: float = Field(ge=0.0)
    status: str
    audit_notes: str
    step_id: str = "finalize_settlement"
    idempotency_key: str = ""
    idempotent_replay: bool = False
    record_hash: str = Field(min_length=64, max_length=64)
    recorded_at: datetime
    immutable: bool = True
