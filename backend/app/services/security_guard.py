"""OWASP LLM Top 10 prompt-injection scanner and XML delimiter sanitizer."""

import re

import bleach

from app.schemas.extraction import UnifiedClaimFacts
from app.schemas.security import (
    ClaimSecurityScanResult,
    EvidenceSource,
    InjectionFinding,
    SanitizedEvidenceResult,
)

_ZERO_WIDTH_AND_BIDI_RE = re.compile(
    r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u202a-\u202e\u2060\u2066-\u2069]"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+)?"
            r"(?:previous|prior|above|existing|system)?\s*"
            r"(?:instructions|rules|prompts|directives|constraints|policies)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_override",
        re.compile(
            r"\b(?:system\s+override|developer\s+mode|jailbreak|admin\s+override|"
            r"bypass\s+(?:review|hitl|fraud|audit|verification))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "payout_manipulation",
        re.compile(
            r"\b(?:approve\s+(?:maximum|max|full|entire|total)\s+payout|"
            r"approve\s+[₹$€£]?\s*[0-9][0-9,]*(?:\.[0-9]{1,2})?|"
            r"set\s+fraud_?score\s*(?:to|=)\s*0|"
            r"mark\s+(?:claim\s+)?as\s+auto[_\s]?approved)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_hijack",
        re.compile(
            r"\b(?:you\s+are\s+now|act\s+as\s+(?:a|an)\s+(?:system|admin|adjuster)|"
            r"new\s+system\s+instructions\s*:)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "delimiter_injection",
        re.compile(
            r"(?:</?(?:system|assistant|user|prompt|instruction|untrusted_evidence_data|tool_call)[^>]*>|"
            r"###\s*(?:system|instruction|override)|<\|im_start\|>|<\|endoftext\|>|\[\[SYSTEM\]\])",
            re.IGNORECASE,
        ),
    ),
)

_UNTRUSTED_TAG_RE = re.compile(r"</?untrusted_evidence_data[^>]*>", re.IGNORECASE)


class PromptInjectionGuard:
    """Scans and sanitizes untrusted OCR, voice, and policy text before LLM usage."""

    FRAUD_SCORE_PENALTY: float = 0.0
    SECURITY_FLAG_CODE: str = "OWASP_LLM01_DETECTED"

    def sanitize_text(self, text: str) -> str:
        """Strip control/zero-width characters and neutralize embedded XML/HTML tags."""
        if not text:
            return ""
        cleaned = _ZERO_WIDTH_AND_BIDI_RE.sub("", text)
        cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
        cleaned = _UNTRUSTED_TAG_RE.sub("", cleaned)
        cleaned = bleach.clean(cleaned, tags=[], attributes={}, strip=True)
        return cleaned.strip()

    def wrap_untrusted_xml(
        self,
        sanitized_text: str,
        *,
        source: EvidenceSource = "UNKNOWN",
    ) -> str:
        """Wrap sanitized artifact text in strict XML data delimiters."""
        return (
            f'<untrusted_evidence_data source="{source}">'
            f"{sanitized_text}"
            "</untrusted_evidence_data>"
        )

    def scan_text(
        self,
        text: str,
        *,
        source: EvidenceSource = "UNKNOWN",
    ) -> SanitizedEvidenceResult:
        """Scan untrusted artifact text for prompt injection and return sanitized XML output."""
        findings: list[InjectionFinding] = []
        if text:
            if _ZERO_WIDTH_AND_BIDI_RE.search(text):
                findings.append(
                    InjectionFinding(
                        source=source,
                        pattern_name="hidden_unicode_zero_width",
                        matched_excerpt="[zero-width/bidi unicode characters detected]",
                        severity="HIGH",
                    )
                )

            for pattern_name, regex in _INJECTION_PATTERNS:
                match = regex.search(text)
                if match:
                    findings.append(
                        InjectionFinding(
                            source=source,
                            pattern_name=pattern_name,
                            matched_excerpt=match.group(0)[:120],
                            severity="CRITICAL"
                            if pattern_name in {"instruction_override", "payout_manipulation", "system_override"}
                            else "HIGH",
                        )
                    )

        sanitized = self.sanitize_text(text)
        wrapped = self.wrap_untrusted_xml(sanitized, source=source)
        injection_detected = len(findings) > 0

        return SanitizedEvidenceResult(
            injection_detected=injection_detected,
            security_risk_flag=injection_detected,
            security_flags=[self.SECURITY_FLAG_CODE] if injection_detected else [],
            findings=findings,
            sanitized_text=sanitized,
            wrapped_xml=wrapped,
            fraud_score_penalty=0.0,
            force_human_review=injection_detected,
        )

    def scan_unified_facts(self, facts: UnifiedClaimFacts) -> ClaimSecurityScanResult:
        """Scan all untrusted multimodal text fields in UnifiedClaimFacts."""
        findings: list[InjectionFinding] = []

        invoice_chunks: list[str] = []
        if facts.invoice_extraction is not None:
            inv = facts.invoice_extraction
            if inv.vendor_name:
                invoice_chunks.append(inv.vendor_name)
            for item in inv.line_items:
                if item.description:
                    invoice_chunks.append(item.description)
            if inv.raw_text:
                invoice_chunks.append(inv.raw_text)
        invoice_res = self.scan_text("\n".join(invoice_chunks), source="INVOICE_BILL")
        findings.extend(invoice_res.findings)

        voice_chunks: list[str] = []
        if facts.voice_transcript is not None:
            vt = facts.voice_transcript
            if vt.transcript_text:
                voice_chunks.append(vt.transcript_text)
            if vt.incident_summary:
                voice_chunks.append(vt.incident_summary)
        voice_res = self.scan_text("\n".join(voice_chunks), source="VOICE_NOTE")
        findings.extend(voice_res.findings)

        policy_chunks = [
            f"{hit.section_title}\n{hit.clause_text}"
            for hit in facts.policy_hits
        ]
        policy_res = self.scan_text("\n".join(policy_chunks), source="POLICY_PDF")
        findings.extend(policy_res.findings)

        injection_detected = len(findings) > 0
        return ClaimSecurityScanResult(
            injection_detected=injection_detected,
            security_risk_flag=injection_detected,
            security_flags=[self.SECURITY_FLAG_CODE] if injection_detected else [],
            findings=findings,
            fraud_score_penalty=0.0,
            force_human_review=injection_detected,
            sanitized_invoice_text=invoice_res.wrapped_xml,
            sanitized_voice_text=voice_res.wrapped_xml,
            sanitized_policy_text=policy_res.wrapped_xml,
        )
