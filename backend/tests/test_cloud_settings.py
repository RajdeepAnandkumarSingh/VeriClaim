from unittest.mock import patch

from app.core.config import Settings
from app.core.database import build_async_engine


def test_cloud_connection_settings_take_priority() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgres://cloud-user:cloud-pass@ep-example-pooler.region.aws.neon.tech/app",
        postgres_host="postgres-local",
        redis_url_override="rediss://:token@redis.example:6380/4?ssl_cert_reqs=required",
        redis_host="redis-local",
        qdrant_cloud_url="https://example.qdrant.io",
        qdrant_api_key="qdrant-secret",
        qdrant_host="qdrant-local",
        neo4j_uri="neo4j+s://example.databases.neo4j.io",
        neo4j_user="cloud-user",
        neo4j_password="cloud-pass",
        neo4j_host="neo4j-local",
        s3_endpoint_url="https://project.storage.supabase.co/storage/v1/s3",
        s3_access_key="cloud-access",
        s3_secret_key="cloud-secret",
        s3_bucket="evidence-cloud",
        minio_bucket="evidence-local",
    )

    assert settings.postgres_async_dsn.startswith("postgresql+asyncpg://cloud-user:")
    assert settings.postgres_psycopg_dsn.startswith("postgresql://cloud-user:")
    assert settings.uses_pgbouncer
    assert settings.redis_url == "rediss://:token@redis.example:6380/4?ssl_cert_reqs=required"
    assert settings.celery_broker_url == settings.redis_url
    assert settings.celery_result_backend == settings.redis_url
    assert settings.qdrant_url == "https://example.qdrant.io"
    assert settings.neo4j_bolt_url == "neo4j+s://example.databases.neo4j.io"
    assert settings.resolved_s3_endpoint == "https://project.storage.supabase.co/storage/v1/s3"
    assert settings.resolved_s3_access_key == "cloud-access"
    assert settings.resolved_s3_secret_key == "cloud-secret"
    assert settings.resolved_s3_bucket == "evidence-cloud"


def test_local_docker_settings_remain_fallbacks() -> None:
    settings = Settings(
        _env_file=None,
        postgres_user="local-user",
        postgres_password="local-pass",
        postgres_db="local-db",
        postgres_host="postgres",
        postgres_port=5433,
        redis_host="redis",
        redis_port=6380,
        redis_db=2,
        qdrant_host="qdrant",
        qdrant_http_port=6335,
        neo4j_host="neo4j",
        neo4j_bolt_port=7688,
        minio_endpoint="http://minio:9000",
        minio_root_user="minio-user",
        minio_root_password="minio-pass",
        minio_bucket="evidence-local",
        minio_region="local-region",
    )

    assert settings.postgres_async_dsn == (
        "postgresql+asyncpg://local-user:local-pass@postgres:5433/local-db"
    )
    assert settings.redis_url == "redis://redis:6380/2"
    assert settings.celery_broker_url == "redis://redis:6380/0"
    assert settings.celery_result_backend == "redis://redis:6380/1"
    assert settings.qdrant_url == "http://qdrant:6335"
    assert settings.neo4j_bolt_url == "bolt://neo4j:7688"
    assert settings.resolved_s3_endpoint == "http://minio:9000"
    assert settings.resolved_s3_access_key == "minio-user"
    assert settings.resolved_s3_secret_key == "minio-pass"
    assert settings.resolved_s3_bucket == "evidence-local"
    assert settings.resolved_s3_region == "local-region"


def test_cors_origins_accept_json_and_comma_separated_values() -> None:
    json_settings = Settings(
        _env_file=None,
        cors_origins='["https://one.example", "https://two.example"]',
    )
    comma_settings = Settings(
        _env_file=None,
        cors_origins="https://one.example, https://two.example",
    )

    assert json_settings.resolved_cors_origins == [
        "https://one.example",
        "https://two.example",
    ]
    assert comma_settings.resolved_cors_origins == [
        "https://one.example",
        "https://two.example",
    ]


def test_neon_pooler_engine_disables_asyncpg_statement_cache() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://user:pass@db-pooler.example.test/app",
    )

    with patch("app.core.database.create_async_engine") as create_engine:
        build_async_engine(settings)

    assert create_engine.call_args is not None
    assert create_engine.call_args.kwargs["connect_args"] == {"statement_cache_size": 0}
