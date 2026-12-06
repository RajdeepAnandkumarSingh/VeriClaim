import hashlib
import hmac
import secrets
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models.user import User
from app.schemas.auth import JwtTokenPayload, UserPublic
from app.schemas.enums import UserRole

_PBKDF2_SCHEME = "pbkdf2_sha256"
_PBKDF2_ITERATIONS = 260_000
_JWT_ALGORITHM = "HS256"

_bearer_scheme = HTTPBearer(auto_error=False)

_DEMO_ACCOUNTS: tuple[tuple[str, str, str, UserRole, str | None], ...] = (
    (
        "claimant@vericlaim.demo",
        "Claimant123!",
        "Demo Claimant",
        UserRole.CLAIMANT,
        "claimant-demo-01",
    ),
    (
        "adjuster@vericlaim.demo",
        "Adjuster123!",
        "Demo Adjuster",
        UserRole.ADJUSTER,
        None,
    ),
)


def hash_password(password: str, *, iterations: int = _PBKDF2_ITERATIONS) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random salt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return f"{_PBKDF2_SCHEME}${iterations}${salt.hex()}${derived.hex()}"


def verify_password(plain_password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    parts = stored_hash.split("$")
    if len(parts) != 4:
        return False
    scheme, iter_raw, salt_hex, digest_hex = parts
    if scheme != _PBKDF2_SCHEME:
        return False
    try:
        iterations = int(iter_raw)
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    if iterations <= 0 or not salt:
        return False
    candidate = hashlib.pbkdf2_hmac(
        "sha256",
        plain_password.encode("utf-8"),
        salt,
        iterations,
    ).hex()
    return hmac.compare_digest(candidate, digest_hex)


def create_access_token(
    user: User | UserPublic,
    *,
    settings: Settings | None = None,
) -> str:
    """Create a signed HS256 JWT for the given user."""
    resolved = settings or get_settings()
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=resolved.jwt_expire_minutes)
    role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    payload: dict[str, object] = {
        "sub": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": role_value,
        "claimant_id": user.claimant_id,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, resolved.jwt_secret_key, algorithm=_JWT_ALGORITHM)


def decode_access_token(
    token: str,
    *,
    settings: Settings | None = None,
) -> JwtTokenPayload:
    """Decode and validate an HS256 JWT access token."""
    resolved = settings or get_settings()
    try:
        raw_payload = jwt.decode(
            token,
            resolved.jwt_secret_key,
            algorithms=[_JWT_ALGORITHM],
        )
        return JwtTokenPayload.model_validate(raw_payload)
    except (jwt.InvalidTokenError, ValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserPublic:
    """FastAPI dependency extracting and validating the authenticated Bearer JWT user."""
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_access_token(credentials.credentials.strip(), settings=settings)
    try:
        user_id = UUID(payload.sub)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication subject.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    return UserPublic(
        id=user_id,
        email=payload.email,
        full_name=payload.full_name,
        role=payload.role,
        claimant_id=payload.claimant_id,
    )


def require_role(
    *roles: UserRole | str,
) -> Callable[..., Coroutine[object, object, UserPublic]]:
    """FastAPI dependency factory enforcing that the caller holds one of the allowed roles."""
    allowed_roles = frozenset(UserRole(role) for role in roles)

    async def _role_guard(
        current_user: Annotated[UserPublic, Depends(get_current_user)],
    ) -> UserPublic:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions for this operation.",
            )
        return current_user

    return _role_guard


async def seed_demo_users(session: AsyncSession) -> None:
    """Seed demo CLAIMANT and ADJUSTER accounts on startup if not already present."""
    demo_emails = [entry[0] for entry in _DEMO_ACCOUNTS]
    existing_emails = set(
        await session.scalars(select(User.email).where(User.email.in_(demo_emails)))
    )
    added = False
    for email, raw_password, full_name, role, claimant_id in _DEMO_ACCOUNTS:
        if email in existing_emails:
            continue
        session.add(
            User(
                email=email,
                password_hash=hash_password(raw_password),
                full_name=full_name,
                role=role,
                claimant_id=claimant_id,
            )
        )
        added = True
    if added:
        await session.commit()
