import logging
from collections.abc import AsyncIterator, Awaitable
from typing import Annotated, Protocol
from uuid import UUID

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException, status

from app.core.config import Settings, get_settings
from app.schemas.claim import ClaimStatusResponse

logger = logging.getLogger(__name__)

CLAIM_RATE_LIMIT_MAX_REQUESTS = 5
CLAIM_RATE_LIMIT_WINDOW_SECONDS = 60
IDEMPOTENCY_TTL_SECONDS = 86_400  # 24 hours


class AsyncRedisGuardrailsProtocol(Protocol):
    """Minimal async Redis protocol for rate limiting and idempotency caching."""

    def get(self, name: str) -> Awaitable[str | bytes | None]:
        """Fetch a string/bytes value by key."""
        ...

    def set(
        self,
        name: str,
        value: str | bytes,
        *,
        ex: int | None = None,
    ) -> Awaitable[object]:
        """Store a value with an optional expiration in seconds."""
        ...

    def incr(self, name: str) -> Awaitable[int]:
        """Atomically increment an integer key by 1."""
        ...

    def expire(self, name: str, time: int) -> Awaitable[bool]:
        """Set a TTL on a Redis key in seconds."""
        ...

    def ttl(self, name: str) -> Awaitable[int]:
        """Return remaining TTL in seconds for a Redis key."""
        ...

    async def aclose(self) -> None:
        """Close the underlying Redis connection."""
        ...


async def get_redis_client(
    settings: Annotated[Settings, Depends(get_settings)],
) -> AsyncIterator[AsyncRedisGuardrailsProtocol]:
    """FastAPI dependency yielding an async Redis client (supports rediss:// TLS)."""
    client: AsyncRedisGuardrailsProtocol = aioredis.from_url(  # type: ignore[assignment]
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )
    try:
        yield client
    finally:
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed closing Redis client cleanly: %s", exc)


async def enforce_claim_rate_limit(
    redis_client: AsyncRedisGuardrailsProtocol,
    *,
    user_id: UUID,
    max_requests: int = CLAIM_RATE_LIMIT_MAX_REQUESTS,
    window_seconds: int = CLAIM_RATE_LIMIT_WINDOW_SECONDS,
) -> None:
    """Enforce per-user sliding/fixed window rate limit on claim submissions.

    Fails open with a warning log if Redis is unavailable.
    """
    key = f"ratelimit:claims:{user_id}"
    try:
        count = int(await redis_client.incr(key))
        if count == 1:
            await redis_client.expire(key, window_seconds)
        remaining_ttl = int(await redis_client.ttl(key))
        if remaining_ttl < 0:
            await redis_client.expire(key, window_seconds)
            remaining_ttl = window_seconds

        if count > max_requests:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Rate limit exceeded. Maximum {max_requests} claim submissions "
                    f"allowed per {window_seconds} seconds."
                ),
                headers={"Retry-After": str(max(1, remaining_ttl))},
            )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Redis rate limiter unavailable for user %s; failing open: %s",
            user_id,
            exc,
        )


async def get_idempotent_claim_response(
    redis_client: AsyncRedisGuardrailsProtocol,
    *,
    user_id: UUID,
    idempotency_key: str,
) -> ClaimStatusResponse | None:
    """Return a cached ClaimStatusResponse for a repeated Idempotency-Key, if present."""
    redis_key = f"idem:{user_id}:{idempotency_key}"
    try:
        raw_value = await redis_client.get(redis_key)
        if raw_value is None:
            return None
        decoded = raw_value.decode("utf-8") if isinstance(raw_value, bytes) else raw_value
        return ClaimStatusResponse.model_validate_json(decoded)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Redis idempotency lookup unavailable for key %s; proceeding normally: %s",
            redis_key,
            exc,
        )
        return None


async def store_idempotent_claim_response(
    redis_client: AsyncRedisGuardrailsProtocol,
    *,
    user_id: UUID,
    idempotency_key: str,
    response: ClaimStatusResponse,
    ttl_seconds: int = IDEMPOTENCY_TTL_SECONDS,
) -> None:
    """Cache a ClaimStatusResponse in Redis under Idempotency-Key with a 24-hour TTL."""
    redis_key = f"idem:{user_id}:{idempotency_key}"
    try:
        await redis_client.set(
            redis_key,
            response.model_dump_json(),
            ex=ttl_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Redis idempotency store failed for key %s; continuing without cache: %s",
            redis_key,
            exc,
        )
