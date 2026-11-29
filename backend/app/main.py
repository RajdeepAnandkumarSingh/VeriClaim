from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.claims import router as claims_router
from app.core.config import get_settings
from app.core.database import close_db, init_db
from app.core.telemetry import setup_prometheus_instrumentation
from app.schemas.claim import HealthResponse
from app.services.storage import get_storage_service


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize PostgreSQL tables and MinIO buckets on startup."""
    await init_db()
    storage = get_storage_service()
    await storage.ensure_bucket_exists()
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
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.include_router(claims_router, prefix=settings.api_v1_prefix)

    @application.get("/health", response_model=HealthResponse, tags=["health"])
    async def health() -> HealthResponse:
        return HealthResponse()

    setup_prometheus_instrumentation(application)
    return application


app = create_app()
