from functools import lru_cache
from pathlib import Path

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
    )

    # Application
    app_name: str = "VeriClaim API"
    app_version: str = "0.1.0"
    api_v1_prefix: str = "/api/v1"

    # PostgreSQL
    postgres_user: str = "vericlaim"
    postgres_password: str = Field(default="")
    postgres_db: str = "vericlaim_db"
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    # Redis / Celery
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    celery_broker_db: int = 0
    celery_result_db: int = 1

    # MinIO / S3
    minio_root_user: str = "minioadmin"
    minio_root_password: str = Field(default="")
    minio_endpoint: str = "http://localhost:9000"
    minio_api_port: int = 9000
    minio_console_port: int = 9001
    minio_bucket: str = "vericlaim-evidence"
    minio_region: str = "us-east-1"

    # Qdrant
    qdrant_host: str = "localhost"
    qdrant_http_port: int = 6333
    qdrant_grpc_port: int = 6334
    qdrant_policy_collection: str = "vericlaim_policies"

    # Policy Hybrid RAG (Local Embeddings & Cross-Encoder Reranker)
    use_api_embeddings: bool = False
    gemini_embedding_model: str = "gemini-embedding-001"
    api_embedding_dimensions: int = 384
    embedding_model_name: str = "sentence-transformers/all-MiniLM-L6-v2"
    reranker_model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    policy_rrf_k: int = 60

    # Background Worker Execution
    inline_background_worker: bool = False

    # Neo4j
    neo4j_user: str = "neo4j"
    neo4j_password: str = Field(default="")
    neo4j_host: str = "localhost"
    neo4j_http_port: int = 7474
    neo4j_bolt_port: int = 7687

    # Multimodal Extraction / LLMs / Local Whisper / Routing & Semantic Cache
    gemini_api_key: str = Field(default="")
    gemini_vision_model: str = "gemini-2.5-flash"
    gemini_text_model: str = "gemini-2.5-flash"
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

    @property
    def postgres_async_dsn(self) -> str:
        """Return the async SQLAlchemy PostgreSQL connection DSN."""
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def postgres_psycopg_dsn(self) -> str:
        """Return the psycopg PostgreSQL connection DSN for LangGraph checkpointing."""
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def redis_url(self) -> str:
        """Return the default Redis connection URL."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def celery_broker_url(self) -> str:
        """Return the Celery broker Redis URL."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.celery_broker_db}"

    @property
    def celery_result_backend(self) -> str:
        """Return the Celery result backend Redis URL."""
        return f"redis://{self.redis_host}:{self.redis_port}/{self.celery_result_db}"

    @property
    def qdrant_url(self) -> str:
        """Return the Qdrant HTTP endpoint URL."""
        return f"http://{self.qdrant_host}:{self.qdrant_http_port}"

    @property
    def neo4j_bolt_url(self) -> str:
        """Return the Neo4j Bolt connection URL."""
        return f"bolt://{self.neo4j_host}:{self.neo4j_bolt_port}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
