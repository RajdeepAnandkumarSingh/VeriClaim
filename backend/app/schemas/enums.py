"""Shared enumeration types used across claim, agent, and model schemas.

Extracted into this module to break the circular import between
``app.schemas.claim`` and ``app.schemas.agent``.
"""

from enum import Enum


class ClaimDomain(str, Enum):
    """Supported insurance and verification claim domains."""

    AUTO = "AUTO"
    HEALTH = "HEALTH"
    WARRANTY = "WARRANTY"
    LOGISTICS = "LOGISTICS"


class ArtifactType(str, Enum):
    """Supported evidence artifact categories."""

    DAMAGE_PHOTO = "DAMAGE_PHOTO"
    INVOICE_BILL = "INVOICE_BILL"
    VOICE_NOTE = "VOICE_NOTE"
    POLICY_PDF = "POLICY_PDF"


class ClaimStatus(str, Enum):
    """Lifecycle states for claim packet processing."""

    PENDING = "PENDING"
    EXTRACTING = "EXTRACTING"
    EXTRACTED = "EXTRACTED"
    AWAITING_HUMAN_REVIEW = "AWAITING_HUMAN_REVIEW"
    NEEDS_ADDITIONAL_EVIDENCE = "NEEDS_ADDITIONAL_EVIDENCE"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    FAILED_MANUAL_TRIAGE = "FAILED_MANUAL_TRIAGE"


class UserRole(str, Enum):
    """Supported RBAC roles for VeriClaim API users."""

    CLAIMANT = "CLAIMANT"
    ADJUSTER = "ADJUSTER"
