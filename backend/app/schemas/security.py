"""Pydantic v2 I/O contracts for OWASP LLM Top 10 prompt-injection detection."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EvidenceSource = Literal["INVOICE_BILL", "VOICE_NOTE", "POLICY_PDF", "UNKNOWN"]


class InjectionFinding(BaseModel):
    """Single prompt-injection or delimiter-spoofing signal detected in untrusted text."""

    model_config = ConfigDict(frozen=True)

    source: EvidenceSource
    pattern_name: str
    matched_excerpt: str
    severity: Literal["MEDIUM", "HIGH", "CRITICAL"] = "HIGH"


class SanitizedEvidenceResult(BaseModel):
    """Result of scanning and sanitizing an untrusted evidence text artifact."""

    model_config = ConfigDict(frozen=True)

    injection_detected: bool
    security_risk_flag: bool = False
    security_flags: list[str] = Field(default_factory=list)
    findings: list[InjectionFinding] = Field(default_factory=list)
    sanitized_text: str
    wrapped_xml: str
    fraud_score_penalty: float = Field(default=0.0, ge=0.0, le=1.0)
    force_human_review: bool = False


class ClaimSecurityScanResult(BaseModel):
    """Aggregated security scan across invoice OCR, voice transcript, and policy text."""

    model_config = ConfigDict(frozen=True)

    injection_detected: bool
    security_risk_flag: bool = False
    security_flags: list[str] = Field(default_factory=list)
    findings: list[InjectionFinding] = Field(default_factory=list)
    fraud_score_penalty: float = Field(default=0.0, ge=0.0, le=1.0)
    force_human_review: bool = False
    sanitized_invoice_text: str = ""
    sanitized_voice_text: str = ""
    sanitized_policy_text: str = ""
