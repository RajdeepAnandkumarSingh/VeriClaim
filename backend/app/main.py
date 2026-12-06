import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.auth import router as auth_router
from app.api.claims import router as claims_router
from app.core.auth import seed_demo_users
from app.core.config import get_settings
from app.core.database import close_db, get_session_factory, init_db
from app.core.telemetry import setup_prometheus_instrumentation
from app.schemas.claim import HealthResponse
from app.services.storage import get_storage_service


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        print("STARTUP: initializing database...", flush=True)
        await asyncio.wait_for(init_db(), timeout=20.0)
        print("STARTUP: database ready.", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"STARTUP WARNING: init_db skipped: {exc!r}", flush=True)

    try:
        print("STARTUP: seeding demo users...", flush=True)
        async with get_session_factory()() as session:
            await asyncio.wait_for(seed_demo_users(session), timeout=15.0)
        print("STARTUP: demo users ready.", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"STARTUP WARNING: demo user seed skipped: {exc!r}", flush=True)

    try:
        print("STARTUP: checking storage bucket...", flush=True)
        storage = get_storage_service()
        await asyncio.wait_for(storage.ensure_bucket_exists(), timeout=15.0)
        print("STARTUP: storage ready.", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"STARTUP WARNING: storage check skipped: {exc!r}", flush=True)

    try:
        yield
    finally:
        await close_db()


def create_app() -> FastAPI:
    """Construct and configure the VeriClaim FastAPI application."""
    settings = get_settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.resolved_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*", "Authorization", "Content-Type", "Idempotency-Key"],
        expose_headers=["Retry-After", "Content-Disposition", "X-Audit-Payload-SHA256"],
    )
    application.include_router(auth_router, prefix=settings.api_v1_prefix)
    application.include_router(claims_router, prefix=settings.api_v1_prefix)

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        return HealthResponse()

    setup_prometheus_instrumentation(application)
    return application


app = create_app()
