import json
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ROOT_ENV_FILE: Path = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=(_ROOT_ENV_FILE, ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    # Application
    app_name: str = "VeriClaim API"
    app_version: str = "1.1.0"
    api_v1_prefix: str = "/api/v1"

    # ── PostgreSQL ────────────────────────────────────────────────────────
    # Cloud-first: DATABASE_URL takes precedence when set.
    database_url: str = Field(default="")
    postgres_user: str = "vericlaim"
    postgres_password: str = Field(default="")
    postgres_db: str = "vericlaim_db"
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    # ── Redis / Celery ────────────────────────────────────────────────────
    # Cloud-first: REDIS_URL takes precedence when set (supports rediss:// for TLS).
    redis_url_override: str = Field(default="", alias="REDIS_URL")
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    celery_broker_db: int = 0
    celery_result_db: int = 1

    # ── S3 / MinIO ────────────────────────────────────────────────────────
    # Cloud-first: S3_ENDPOINT_URL + S3_ACCESS_KEY + S3_SECRET_KEY when set.
    s3_endpoint_url: str = Field(default="")
    s3_access_key: str = Field(default="")
    s3_secret_key: str = Field(default="")
    s3_bucket: str = Field(default="")
    s3_region: str = "us-east-1"
    minio_root_user: str = "minioadmin"
    minio_root_password: str = Field(default="")
    minio_endpoint: str = "http://localhost:9000"
    minio_api_port: int = 9000
    minio_console_port: int = 9001
    minio_bucket: str = "vericlaim-evidence"
    minio_region: str = "us-east-1"

    # ── Qdrant ────────────────────────────────────────────────────────────
    # Cloud-first: QDRANT_URL + QDRANT_API_KEY when QDRANT_URL is set.
    qdrant_cloud_url: str = Field(default="", alias="QDRANT_URL")
    qdrant_api_key: str = Field(default="")
    qdrant_host: str = "localhost"
    qdrant_http_port: int = 6333
    qdrant_grpc_port: int = 6334
    qdrant_policy_collection: str = "vericlaim_policies"

    # ── Neo4j ─────────────────────────────────────────────────────────────
    # Cloud-first: NEO4J_URI when set (supports neo4j+s:// for AuraDB).
    neo4j_uri: str = Field(default="")
    neo4j_user: str = "neo4j"
    neo4j_password: str = Field(default="")
    neo4j_host: str = "localhost"
    neo4j_http_port: int = 7474
    neo4j_bolt_port: int = 7687

    # Policy Hybrid RAG (Local Embeddings & Cross-Encoder Reranker)
    use_api_embeddings: bool = False
    gemini_embedding_model: str = "gemini-embedding-001"
    api_embedding_dimensions: int = 384
    embedding_model_name: str = "sentence-transformers/all-MiniLM-L6-v2"
    reranker_model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    policy_rrf_k: int = 60

    # Background Worker Execution
    inline_background_worker: bool = False

    # Multimodal Extraction / LLMs / Local Whisper / Routing & Semantic Cache
    gemini_api_key: str = Field(default="")
    gemini_vision_model: str = "gemini-3.5-flash-lite"
    gemini_text_model: str = "gemini-3.5-flash-lite"
    anthropic_api_key: str = Field(default="")
    anthropic_model: str = "claude-3-5-sonnet-latest"
    vllm_base_url: str = Field(default="")
    vllm_model_name: str = "Qwen/Qwen2.5-7B-Instruct"
    semantic_cache_enabled: bool = True
    semantic_cache_threshold: float = 0.92
    semantic_cache_ttl_seconds: int = 86400
    langfuse_public_key: str = Field(default="")
    langfuse_secret_key: str = Field(default="")
    langfuse_host: str = "http://localhost:3000"
    whisper_model_size: str = "tiny"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"

    # CORS
    cors_origins: str = Field(default="")

    # Authentication & RBAC (JWT)
    jwt_secret_key: str = "vericlaim-dev-secret-change-in-prod"
    jwt_expire_minutes: int = 1440

    # ── Resolved Properties ───────────────────────────────────────────────

    @property
    def postgres_async_dsn(self) -> str:
        """Return the async SQLAlchemy PostgreSQL connection DSN.

        Prefers DATABASE_URL when set, rewriting the scheme for asyncpg.
        """
        if self.database_url.strip():
            raw = self.database_url.strip()
            # Rewrite postgres:// or postgresql:// to postgresql+asyncpg://
            dsn = re.sub(r"^postgres(ql)?://", "postgresql+asyncpg://", raw)
            return dsn
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def postgres_psycopg_dsn(self) -> str:
        """Return the psycopg PostgreSQL connection DSN for LangGraph checkpointing.

        Prefers DATABASE_URL when set, rewriting the scheme to plain postgresql://
        and normalizing asyncpg-style ``ssl`` query params into libpq ``sslmode``.
        """
        if self.database_url.strip():
            raw = self.database_url.strip()
            dsn = re.sub(r"^postgres(ql)?(\+[a-z0-9]+)?://", "postgresql://", raw)
        else:
            dsn = (
                f"postgresql://{self.postgres_user}:{self.postgres_password}"
                f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
            )

        parts = urlsplit(dsn)
        raw_params = parse_qsl(parts.query, keep_blank_values=True)
        has_sslmode = any(key == "sslmode" for key, _ in raw_params)

        normalized_params: list[tuple[str, str]] = []
        ssl_value: str | None = None
        for key, value in raw_params:
            if key == "ssl":
                ssl_value = value
                continue
            normalized_params.append((key, value))

        if ssl_value is not None and not has_sslmode:
            lowered = ssl_value.strip().lower()
            if lowered in {"true", "1", "require"}:
                sslmode_value = "require"
            elif lowered in {"false", "0"}:
                sslmode_value = "disable"
            else:
                sslmode_value = ssl_value
            normalized_params.append(("sslmode", sslmode_value))

        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path,
                urlencode(normalized_params),
                parts.fragment,
            )
        )

    @property
    def uses_pgbouncer(self) -> bool:
        """Detect Neon-style pooler hosts that require statement_cache_size=0."""
        dsn = self.postgres_async_dsn
        return "-pooler." in dsn or "-pooler:" in dsn

    @property
    def redis_url(self) -> str:
        """Return the Redis connection URL.

        Prefers REDIS_URL when set (supports ``rediss://`` TLS for Upstash).
        """
        if self.redis_url_override.strip():
            return self.redis_url_override.strip()
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def celery_broker_url(self) -> str:
        """Return the Celery broker Redis URL.

        Preserve REDIS_URL exactly so TLS, credentials, query parameters, and
        any provider-selected database path remain intact.
        """
        if self.redis_url_override.strip():
            return self.redis_url_override.strip()
        return f"redis://{self.redis_host}:{self.redis_port}/{self.celery_broker_db}"

    @property
    def celery_result_backend(self) -> str:
        """Return the Celery result backend Redis URL.

        Cloud Redis providers commonly expose one database, so reuse the
        configured REDIS_URL without changing its path or query parameters.
        """
        if self.redis_url_override.strip():
            return self.redis_url_override.strip()
        return f"redis://{self.redis_host}:{self.redis_port}/{self.celery_result_db}"

    @property
    def qdrant_url(self) -> str:
        """Return the Qdrant HTTP endpoint URL.

        Prefers QDRANT_URL when set (Qdrant Cloud).
        """
        if self.qdrant_cloud_url.strip():
            return self.qdrant_cloud_url.strip().rstrip("/")
        return f"http://{self.qdrant_host}:{self.qdrant_http_port}"

    @property
    def neo4j_bolt_url(self) -> str:
        """Return the Neo4j connection URL.

        Prefers NEO4J_URI when set (supports ``neo4j+s://`` for AuraDB).
        """
        if self.neo4j_uri.strip():
            return self.neo4j_uri.strip()
        return f"bolt://{self.neo4j_host}:{self.neo4j_bolt_port}"

    # ── S3 resolved helpers ───────────────────────────────────────────────

    @property
    def resolved_s3_endpoint(self) -> str:
        """Return the S3/MinIO endpoint URL, cloud-first."""
        if self.s3_endpoint_url.strip():
            return self.s3_endpoint_url.strip()
        return self.minio_endpoint

    @property
    def resolved_s3_access_key(self) -> str:
        """Return the S3 access key, cloud-first."""
        if self.s3_access_key.strip():
            return self.s3_access_key.strip()
        return self.minio_root_user

    @property
    def resolved_s3_secret_key(self) -> str:
        """Return the S3 secret key, cloud-first."""
        if self.s3_secret_key.strip():
            return self.s3_secret_key.strip()
        return self.minio_root_password

    @property
    def resolved_s3_bucket(self) -> str:
        """Return the S3 bucket name, cloud-first."""
        if self.s3_bucket.strip():
            return self.s3_bucket.strip()
        return self.minio_bucket

    @property
    def resolved_s3_region(self) -> str:
        """Return the S3 region, cloud-first."""
        if self.s3_endpoint_url.strip() and self.s3_region.strip():
            return self.s3_region.strip()
        return self.minio_region

    # ── CORS helpers ──────────────────────────────────────────────────────

    @property
    def resolved_cors_origins(self) -> list[str]:
        """Parse CORS_ORIGINS into a list of allowed origin strings.

        Accepts a JSON array (``["https://app.example.com"]``) or a
        comma-separated list (``https://a.com,https://b.com``).  Falls back
        to localhost dev origins when unset.
        """
        raw = self.cors_origins.strip()
        if not raw:
            return ["http://localhost:3000", "http://127.0.0.1:3000"]
        # Try JSON array first
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(origin).strip() for origin in parsed if str(origin).strip()]
            except (json.JSONDecodeError, TypeError):
                pass
        # Comma-separated fallback
        return [origin.strip() for origin in raw.split(",") if origin.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
