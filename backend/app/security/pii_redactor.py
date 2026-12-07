"""Deterministic local PII/PHI redactor before external LLM API invocations."""

import re
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field

_EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b",
)

# Order government IDs before phone numbers so 9/12-digit IDs are classified accurately.
_SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_AADHAAR_SPACED_PATTERN = re.compile(r"\b[2-9]\d{3}[\s\-]\d{4}[\s\-]\d{4}\b")
_AADHAAR_LABELED_PATTERN = re.compile(
    r"(?i)\b(?:aadhaar|uidai)\s*(?:no\.?|number|#|:)?\s*([2-9]\d{11})\b"
)
_PAN_PATTERN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")
_PASSPORT_LABELED_PATTERN = re.compile(
    r"(?i)\b(?:passport)\s*(?:no\.?|number|#|:)?\s*([A-Z0-9]{6,10})\b"
)
_PASSPORT_STANDALONE_PATTERN = re.compile(r"\b[A-Z]\d{7,8}\b")

_PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s.\-]?(?:\(?\d{2,4}\)?[\s.\-]?)?\d{3,4}[\s.\-]?\d{4}"
    r"|\(\d{3}\)[\s.\-]?\d{3}[\s.\-]?\d{4}"
    r"|\b\d{3}[\s.\-]\d{3}[\s.\-]\d{4})(?!\d)"
)


class RedactionResult(BaseModel):
    """Structured output returned after masking sensitive PII/PHI tokens."""

    model_config = ConfigDict(frozen=True)

    redacted_text: str
    placeholder_map: dict[str, str] = Field(default_factory=dict)
    redaction_count: int = Field(ge=0)


class PiiRedactor:
    """Stateful or single-shot deterministic PII/PHI masker for LLM boundary calls."""

    def __init__(self) -> None:
        self._counters: dict[str, int] = {"EMAIL": 0, "PHONE": 0, "GOV_ID": 0}
        self._value_to_token: dict[tuple[str, str], str] = {}
        self._token_to_value: dict[str, str] = {}
        self._total_replacements = 0

    def _token_for(self, category: str, raw_value: str) -> str:
        key = (category, raw_value.strip())
        existing = self._value_to_token.get(key)
        if existing is not None:
            self._total_replacements += 1
            return existing
        self._counters[category] = self._counters.get(category, 0) + 1
        token = f"[{category}_{self._counters[category]}]"
        self._value_to_token[key] = token
        self._token_to_value[token] = raw_value
        self._total_replacements += 1
        return token

    @property
    def placeholder_map(self) -> dict[str, str]:
        """Return mapping of placeholder token -> original unmasked string."""
        return dict(self._token_to_value)

    def redact_text(self, text: str) -> str:
        """Mask emails, government IDs, and phone numbers in text."""
        if not text:
            return text

        working = _EMAIL_PATTERN.sub(
            lambda m: self._token_for("EMAIL", m.group(0)),
            text,
        )
        working = _SSN_PATTERN.sub(
            lambda m: self._token_for("GOV_ID", m.group(0)),
            working,
        )
        working = _AADHAAR_SPACED_PATTERN.sub(
            lambda m: self._token_for("GOV_ID", m.group(0)),
            working,
        )
        working = _AADHAAR_LABELED_PATTERN.sub(
            lambda m: m.group(0).replace(
                m.group(1),
                self._token_for("GOV_ID", m.group(1)),
                1,
            ),
            working,
        )
        working = _PAN_PATTERN.sub(
            lambda m: self._token_for("GOV_ID", m.group(0)),
            working,
        )
        working = _PASSPORT_LABELED_PATTERN.sub(
            lambda m: m.group(0).replace(
                m.group(1),
                self._token_for("GOV_ID", m.group(1)),
                1,
            ),
            working,
        )
        working = _PASSPORT_STANDALONE_PATTERN.sub(
            lambda m: self._token_for("GOV_ID", m.group(0)),
            working,
        )
        working = _PHONE_PATTERN.sub(
            lambda m: self._token_for("PHONE", m.group(0)),
            working,
        )
        return working

    def result(self, text: str) -> RedactionResult:
        """Redact text and return structured RedactionResult."""
        masked = self.redact_text(text)
        return RedactionResult(
            redacted_text=masked,
            placeholder_map=self.placeholder_map,
            redaction_count=self._total_replacements,
        )


def redact_pii(text: str) -> RedactionResult:
    """Redact emails, phone numbers, SSNs, Aadhaar, PAN, and passports deterministically."""
    return PiiRedactor().result(text)


def restore_pii(text: str, placeholder_map: Mapping[str, str]) -> str:
    """Restore masked placeholders back to unmasked values using a placeholder map."""
    if not text or not placeholder_map:
        return text
    restored = text
    for token, original in placeholder_map.items():
        restored = restored.replace(token, original)
    return restored
