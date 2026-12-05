import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.enums import UserRole

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_email(value: str) -> str:
    """Normalize and validate an email address."""
    normalized = value.strip().lower()
    if not _EMAIL_PATTERN.match(normalized):
        raise ValueError("Invalid email address format.")
    return normalized


class UserRegisterRequest(BaseModel):
    """Request payload for registering a new CLAIMANT account."""

    model_config = ConfigDict(frozen=True)

    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=255)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("full_name cannot be blank.")
        return cleaned


class UserLoginRequest(BaseModel):
    """Request payload for email/password authentication."""

    model_config = ConfigDict(frozen=True)

    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        return _normalize_email(value)


class UserPublic(BaseModel):
    """Public user profile returned by auth endpoints and dependencies."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    full_name: str
    role: UserRole
    claimant_id: str | None = None
    created_at: datetime | None = None


class AuthTokenResponse(BaseModel):
    """JWT access token response returned after login or registration."""

    model_config = ConfigDict(frozen=True)

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user: UserPublic


class JwtTokenPayload(BaseModel):
    """Validated claims decoded from a VeriClaim HS256 JWT."""

    model_config = ConfigDict(frozen=True)

    sub: str
    email: str
    full_name: str = ""
    role: UserRole
    claimant_id: str | None = None
    exp: int
    iat: int
