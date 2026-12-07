from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings


class Base(DeclarativeBase):
    """Declarative base class for all async SQLAlchemy ORM models."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def build_async_engine(
    settings: Settings | None = None,
    *,
    use_null_pool: bool = False,
) -> AsyncEngine:
    """Create a configured SQLAlchemy AsyncEngine for PostgreSQL.

    When ``DATABASE_URL`` points at a Neon ``-pooler`` host the engine is
    created with ``statement_cache_size=0`` in ``connect_args`` to avoid
    ``prepared statement already exists`` errors from PgBouncer.
    """
    resolved = settings or get_settings()
    connect_args: dict[str, object] = {}
    if resolved.uses_pgbouncer:
        connect_args["statement_cache_size"] = 0

    if use_null_pool:
        return create_async_engine(
            resolved.postgres_async_dsn,
            poolclass=NullPool,
            echo=False,
            connect_args=connect_args,
        )
    return create_async_engine(
        resolved.postgres_async_dsn,
        pool_pre_ping=True,
        echo=False,
        connect_args=connect_args,
    )


def get_engine() -> AsyncEngine:
    """Return the application-wide AsyncEngine singleton."""
    global _engine
    if _engine is None:
        _engine = build_async_engine()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the application-wide async_sessionmaker singleton."""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_factory


async def init_db(engine: AsyncEngine | None = None) -> None:
    """Initialize all PostgreSQL tables registered on Base.metadata."""
    # Import ORM models before metadata.create_all so every table is registered.
    import app.models.claim
    import app.models.user  # noqa: F401

    target_engine = engine or get_engine()
    async with target_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "postgresql":
            await conn.execute(
                text("ALTER TYPE claim_status ADD VALUE IF NOT EXISTS 'AWAITING_HUMAN_REVIEW'")
            )
            await conn.execute(
                text(
                    "ALTER TYPE claim_status ADD VALUE IF NOT EXISTS 'NEEDS_ADDITIONAL_EVIDENCE'"
                )
            )
            await conn.execute(
                text("ALTER TYPE claim_status ADD VALUE IF NOT EXISTS 'COMPLETED'")
            )
            await conn.execute(
                text("ALTER TYPE claim_status ADD VALUE IF NOT EXISTS 'FAILED_MANUAL_TRIAGE'")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS claimant_id VARCHAR(255)")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS policy_start_date VARCHAR(32)")
            )
            await conn.execute(
                text(
                    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS "
                    "currency_code VARCHAR(8) NOT NULL DEFAULT 'USD'"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS "
                    "region_code VARCHAR(8) NOT NULL DEFAULT 'US'"
                )
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS fx_snapshot JSONB")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS asset_identifier VARCHAR(128)")
            )
            await conn.execute(
                text(
                    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS requested_evidence_notes TEXT"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE claims ADD COLUMN IF NOT EXISTS "
                    "version INTEGER NOT NULL DEFAULT 1"
                )
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS unified_facts JSONB")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS contradiction_report JSONB")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS fraud_score DOUBLE PRECISION")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS payout_breakdown JSONB")
            )
            await conn.execute(
                text("ALTER TABLE claims ADD COLUMN IF NOT EXISTS investigation_report JSONB")
            )


async def close_db() -> None:
    """Dispose the application-wide AsyncEngine and clear cached handles."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
    _session_factory = None


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding an AsyncSession per request."""
    session_factory = get_session_factory()
    async with session_factory() as session:
        yield session


@asynccontextmanager
async def worker_session_scope(
    settings: Settings | None = None,
) -> AsyncIterator[AsyncSession]:
    """Provide a loop-isolated AsyncSession for Celery worker tasks."""
    engine = build_async_engine(settings=settings, use_null_pool=True)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()
