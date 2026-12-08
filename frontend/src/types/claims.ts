export type ClaimDomain = "AUTO" | "HEALTH" | "WARRANTY" | "LOGISTICS";

export type RegionCode = "US" | "IN" | "EU" | "UK" | "AE";

export type ClaimStatus =
  | "PENDING"
  | "EXTRACTING"
  | "EXTRACTED"
  | "AWAITING_HUMAN_REVIEW"
  | "NEEDS_ADDITIONAL_EVIDENCE"
  | "COMPLETED"
  | "FAILED"
  | "FAILED_MANUAL_TRIAGE";

export interface FXConversionSnapshot {
  from_currency: string;
  to_currency: string;
  rate: number | string;
  converted_amount: number | string;
  source: string;
  observed_at: string;
}

export type ArtifactType =
  | "DAMAGE_PHOTO"
  | "INVOICE_BILL"
  | "VOICE_NOTE"
  | "POLICY_PDF";

export interface EvidenceArtifactResponse {
  id: string;
  claim_id: string;
  artifact_type: ArtifactType;
  original_filename: string;
  content_type: string;
  size_bytes: number;
  bucket: string;
  object_key: string;
  sha256_checksum: string;
  perceptual_hash: string | null;
  created_at: string;
}

export interface ExifMetadataReport {
  has_exif: boolean;
  has_timestamp: boolean;
  is_stripped: boolean;
  is_edited_timestamp: boolean;
  datetime_original: string | null;
  software: string | null;
}

export interface DamageAssessment {
  damaged_parts: string[];
  severity: "MINOR" | "MODERATE" | "SEVERE" | "TOTAL_LOSS";
  incident_type: string;
  visual_anomalies: string[];
  confidence: number;
  exif_report: ExifMetadataReport | null;
}

export interface InvoiceLineItem {
  description: string;
  quantity: number;
  unit_price: number;
  total: number;
}

export interface InvoiceExtraction {
  vendor_name: string | null;
  vendor_phone: string | null;
  vendor_gst_or_tax_id: string | null;
  invoice_number?: string | null;
  invoice_date: string | null;
  line_items: InvoiceLineItem[];
  grand_total: number;
  raw_text?: string;
}

export interface VoiceTranscript {
  transcript_text: string;
  claimed_incident_date: string | null;
  claimed_damaged_parts: string[];
  incident_summary: string;
}

export interface PolicyClauseHit {
  clause_id: string;
  policy_id: string | null;
  page_number: number | null;
  section_title: string;
  clause_text: string;
  coverage_limit: number | null;
  relevance_score: number;
  is_exclusion: boolean;
}

export interface DuplicatePhotoMatch {
  matched_claim_id: string;
  current_phash: string;
  matched_phash: string;
  hamming_distance: number;
}

export interface CollusionSignal {
  entity_type:
    | "vendor_phone"
    | "vendor_tax_id"
    | "vendor_name"
    | "claimant"
    | "vendor_invoice"
    | "asset_identifier";
  identifier: string;
  related_claim_ids: string[];
  claim_count: number;
  distinct_claimant_count?: number | null;
}

export interface GraphFraudReport {
  claim_id: string;
  duplicate_photo_matches: DuplicatePhotoMatch[];
  collusion_signals: CollusionSignal[];
}

export interface ContradictionFinding {
  contradiction_type: string;
  severity: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";
  severity_score: number;
  title: string;
  description: string;
  modalities: string[];
  evidence: Record<string, string>;
}

export interface ContradictionReport {
  claim_id: string;
  contradictions: ContradictionFinding[];
  overall_severity_score: number;
  is_flagged: boolean;
  security_risk_flag?: boolean;
  security_flags?: string[];
  graph_fraud_report: GraphFraudReport | null;
  summary: string;
}

export interface PayoutStepBreakdown {
  step: string;
  formula: string;
  amount: number;
}

export interface DeterministicPayoutResponse {
  claimed_amount: number;
  excluded_items_total: number;
  eligible_after_exclusions: number;
  sub_limit_reduction?: number;
  depreciation_pct: number;
  depreciation_amount: number;
  after_depreciation: number;
  deductible_applied: number;
  voluntary_deductible_applied?: number;
  after_deductible: number;
  copay_pct?: number;
  copay_amount?: number;
  coverage_cap: number;
  cap_reduction: number;
  approved_payout: number;
  currency_code?: string;
  calculation_steps?: PayoutStepBreakdown[];
}

export interface EvidenceInvestigationReport {
  claim_id: string;
  domain: ClaimDomain;
  decision_status:
    | "AUTO_APPROVED"
    | "HUMAN_APPROVED"
    | "HUMAN_OVERRIDDEN"
    | "REJECTED"
    | "NEEDS_ADDITIONAL_EVIDENCE";
  approved_payout: number;
  fraud_score: number;
  retrieval_confidence: number;
  requires_human_review: boolean;
  human_decision:
    | "APPROVED"
    | "REJECTED"
    | "OVERRIDDEN"
    | "NEEDS_ADDITIONAL_EVIDENCE"
    | null;
  requested_evidence_notes?: string | null;
  currency_code?: string;
  region_code?: string;
  routed_tier?: "LOCAL_SLM" | "FRONTIER_LLM";
  cache_hit?: boolean;
  injection_detected?: boolean;
  security_risk_flag?: boolean;
  security_flags?: string[];
  summary: string;
  generated_at: string;
}

export interface FraudScoreComponent {
  signal: string;
  label: string;
  weight_delta: number;
  category: "ACTUARIAL_RISK" | "EVIDENCE_QUALITY" | "SECURITY_GUARD";
  detail: string;
}

export interface DecisionTraceStage {
  stage_number: number;
  stage_key: string;
  title: string;
  subtitle: string;
  status: "COMPLETED" | "FLAGGED" | "PENDING" | "SKIPPED";
  highlights: string[];
}

export interface AuditVerificationResult {
  claim_id: string;
  verified: boolean;
  sha256_digest: string;
  algorithm: "SHA-256";
  verified_at: string;
}

export interface ClaimStatusResponse {
  claim_id: string;
  domain: ClaimDomain;
  status: ClaimStatus;
  task_id: string | null;
  claimant_id: string | null;
  policy_start_date: string | null;
  currency_code?: string;
  region_code?: string;
  fx_snapshot?: FXConversionSnapshot | null;
  asset_identifier?: string | null;
  requested_evidence_notes?: string | null;
  version?: number;
  artifacts: EvidenceArtifactResponse[];
  unified_facts: {
    damage_assessment: DamageAssessment | null;
    invoice_extraction: InvoiceExtraction | null;
    voice_transcript: VoiceTranscript | null;
    policy_hits: PolicyClauseHit[];
    currency_code?: string;
    region_code?: string;
    fx_snapshot?: FXConversionSnapshot | null;
    asset_identifier?: string | null;
  } | null;
  contradiction_report: ContradictionReport | null;
  fraud_score: number | null;
  payout_breakdown: DeterministicPayoutResponse | null;
  investigation_report: EvidenceInvestigationReport | null;
  decision_trace?: DecisionTraceStage[];
  fraud_score_breakdown?: FraudScoreComponent[];
  created_at: string;
  updated_at: string;
}

export interface ReviewQueueItem {
  claim_id: string;
  domain: ClaimDomain;
  status: ClaimStatus;
  claimant_id: string | null;
  currency_code?: string;
  region_code?: string;
  fx_snapshot?: FXConversionSnapshot | null;
  asset_identifier?: string | null;
  requested_evidence_notes?: string | null;
  version?: number;
  artifacts: EvidenceArtifactResponse[];
  unified_facts: ClaimStatusResponse["unified_facts"];
  contradictions: ContradictionFinding[];
  contradiction_report: ContradictionReport | null;
  fraud_score: number;
  payout_breakdown: DeterministicPayoutResponse | null;
  decision_trace?: DecisionTraceStage[];
  fraud_score_breakdown?: FraudScoreComponent[];
  created_at: string;
  updated_at: string;
}

export interface ReviewQueueResponse {
  items: ReviewQueueItem[];
  total: number;
}

export interface AdjusterDecisionRequest {
  decision: "APPROVED" | "REJECTED" | "OVERRIDDEN" | "NEEDS_ADDITIONAL_EVIDENCE";
  adjusted_amount: number | null;
  reviewer_notes: string;
  reviewer_id?: string;
  requested_evidence_notes?: string | null;
  expected_version?: number | null;
}
