import asyncio
import hashlib
from io import BytesIO
from types import SimpleNamespace
from typing import Self
from uuid import uuid4

import aioboto3
import imagehash
import pytest
from botocore.exceptions import ClientError
from fastapi import BackgroundTasks
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import delete

import app.api.claims as claims_api
from app.core.config import Settings, get_settings
from app.core.database import get_session_factory, init_db
from app.main import app, lifespan
from app.models.claim import Claim
from app.schemas.claim import (
    ArtifactType,
    ClaimDomain,
    ClaimProcessingResult,
    ClaimStatus,
    ClaimStatusResponse,
)
from app.services.storage import StorageService, get_storage_service
from app.workers.tasks import process_claim_packet


class _FakeS3Body:
    """Async-readable body stream matching aioboto3 StreamingBody."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


class _FakeAsyncS3Client:
    """In-memory fake async S3 client replacing live MinIO/S3 calls in tests."""

    def __init__(self, buckets: dict[str, dict[str, bytes]]) -> None:
        self._buckets = buckets

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def head_bucket(self, **kwargs: object) -> dict[str, object]:
        bucket = str(kwargs["Bucket"])
        if bucket not in self._buckets:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}},
                "HeadBucket",
            )
        return {}

    async def create_bucket(self, **kwargs: object) -> dict[str, object]:
        bucket = str(kwargs["Bucket"])
        self._buckets.setdefault(bucket, {})
        return {}

    async def put_object(self, **kwargs: object) -> dict[str, object]:
        bucket = str(kwargs["Bucket"])
        key = str(kwargs["Key"])
        raw_body = kwargs["Body"]
        if not isinstance(raw_body, (bytes, bytearray)):
            raise TypeError(f"Expected bytes Body, got {type(raw_body)!r}")
        self._buckets.setdefault(bucket, {})[key] = bytes(raw_body)
        return {}

    async def get_object(self, **kwargs: object) -> dict[str, object]:
        bucket = str(kwargs["Bucket"])
        key = str(kwargs["Key"])
        bucket_store = self._buckets.get(bucket, {})
        if key not in bucket_store:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "Key does not exist."}},
                "GetObject",
            )
        return {"Body": _FakeS3Body(bucket_store[key])}

    async def delete_object(self, **kwargs: object) -> dict[str, object]:
        bucket = str(kwargs["Bucket"])
        key = str(kwargs["Key"])
        self._buckets.get(bucket, {}).pop(key, None)
        return {}


def _install_fake_s3(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, bytes]]:
    """Patch aioboto3.Session.client so all StorageService instances use in-memory storage."""
    buckets: dict[str, dict[str, bytes]] = {}

    def _fake_client(
        _self: aioboto3.Session,
        *_args: object,
        **_kwargs: object,
    ) -> _FakeAsyncS3Client:
        return _FakeAsyncS3Client(buckets)

    monkeypatch.setattr(aioboto3.Session, "client", _fake_client)
    return buckets


def _make_png_bytes(color: str = "navy", size: tuple[int, int] = (32, 32)) -> bytes:
    """Create a valid in-memory PNG image for testing."""
    buf = BytesIO()
    image = Image.new("RGB", size, color=color)
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_settings_loads_from_env() -> None:
    """Verify pydantic-settings loads local service configuration from .env."""
    settings = get_settings()
    assert settings.postgres_db == "vericlaim_db"
    assert settings.postgres_async_dsn.startswith("postgresql+asyncpg://")
    assert settings.redis_url.startswith(("redis://", "rediss://"))
    assert settings.minio_bucket == "vericlaim-evidence"
    assert settings.qdrant_url.startswith(("http://", "https://"))
    assert settings.neo4j_bolt_url.startswith(("bolt://", "neo4j://", "neo4j+s://"))


@pytest.mark.asyncio
async def test_storage_skips_bucket_probe_for_configured_s3_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud S3 buckets are provisioned externally and should not be probed at startup."""
    storage = StorageService(
        settings=Settings(
            _env_file=None,
            s3_endpoint_url="https://project.storage.supabase.co/storage/v1/s3",
        )
    )

    def fail_if_client_is_opened(**_kwargs: object) -> None:
        pytest.fail("Configured S3 endpoints must skip bucket probing.")

    monkeypatch.setattr(storage._session, "client", fail_if_client_is_opened)
    await storage.ensure_bucket_exists()


@pytest.mark.asyncio
async def test_inline_worker_schedules_pipeline_without_celery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim_id = uuid4()
    processed_claim_ids: list[str] = []

    def process_inline(claim_id: str) -> None:
        processed_claim_ids.append(claim_id)

    monkeypatch.setattr(claims_api, "process_claim_packet", process_inline)
    background_tasks = BackgroundTasks()
    task_id = await claims_api._schedule_claim_processing(
        claim_id,
        background_tasks=background_tasks,
        settings=Settings(_env_file=None, inline_background_worker=True),
    )

    assert task_id
    assert processed_claim_ids == []
    await background_tasks()
    assert processed_claim_ids == [str(claim_id)]


@pytest.mark.asyncio
async def test_storage_service_bucket_and_hashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify S3 bucket auto-creation, upload, SHA-256, and pHash calculation."""
    buckets = _install_fake_s3(monkeypatch)
    storage = StorageService(
        settings=Settings(
            _env_file=None,
            s3_endpoint_url="",
            minio_bucket="vericlaim-evidence",
        )
    )
    await storage.ensure_bucket_exists()
    assert "vericlaim-evidence" in buckets

    claim_id = uuid4()
    png_bytes = _make_png_bytes(color="crimson")
    pdf_bytes = b"%PDF-1.4\n%VeriClaim sample policy document\n"

    expected_phash = str(imagehash.phash(Image.open(BytesIO(png_bytes))))
    expected_png_sha = hashlib.sha256(png_bytes).hexdigest()
    expected_pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    uploaded_keys: list[str] = []
    try:
        image_result = await storage.upload_artifact(
            claim_id=claim_id,
            artifact_type=ArtifactType.DAMAGE_PHOTO,
            filename="bumper.png",
            content_type="image/png",
            data=png_bytes,
        )
        uploaded_keys.append(image_result.object_key)

        assert image_result.bucket == "vericlaim-evidence"
        assert image_result.sha256_checksum == expected_png_sha
        assert image_result.perceptual_hash == expected_phash
        assert await storage.get_object_bytes(image_result.object_key) == png_bytes

        pdf_result = await storage.upload_artifact(
            claim_id=claim_id,
            artifact_type=ArtifactType.POLICY_PDF,
            filename="policy.pdf",
            content_type="application/pdf",
            data=pdf_bytes,
        )
        uploaded_keys.append(pdf_result.object_key)

        assert pdf_result.sha256_checksum == expected_pdf_sha
        assert pdf_result.perceptual_hash is None
        assert await storage.get_object_bytes(pdf_result.object_key) == pdf_bytes
        assert len(buckets["vericlaim-evidence"]) == 2
    finally:
        for key in uploaded_keys:
            await storage.delete_object(key)
        assert buckets["vericlaim-evidence"] == {}


@pytest.mark.asyncio
async def test_claims_ingestion_and_worker_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify multipart claim ingestion, mocked S3 + Postgres persistence, and worker transition."""
    _install_fake_s3(monkeypatch)
    monkeypatch.setenv("INLINE_BACKGROUND_WORKER", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("QDRANT_URL", "")
    monkeypatch.setenv("NEO4J_URI", "")
    monkeypatch.setenv("USE_API_EMBEDDINGS", "true")
    monkeypatch.setenv("S3_ENDPOINT_URL", "")
    get_settings.cache_clear()
    monkeypatch.setattr(
        process_claim_packet,
        "delay",
        lambda cid: SimpleNamespace(id=f"celery-task-{cid}"),
    )

    await init_db()
    storage = get_storage_service()
    await storage.ensure_bucket_exists()

    damage_bytes = _make_png_bytes(color="teal")
    invoice_bytes = b"%PDF-1.4\n%Invoice #VC-1042\n"
    voice_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    policy_bytes = b"%PDF-1.4\n%Policy #AUTO-9981\n"

    created_claim_id = None
    uploaded_keys: list[str] = []

    try:
        async with lifespan(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                health_resp = await client.get("/health")
                assert health_resp.status_code == 200
                assert health_resp.json() == {"status": "ok"}

                login_resp = await client.post(
                    "/api/v1/auth/login",
                    json={
                        "email": "claimant@vericlaim.demo",
                        "password": "Claimant123!",
                    },
                )
                assert login_resp.status_code == 200, login_resp.text
                auth_headers = {
                    "Authorization": f"Bearer {login_resp.json()['access_token']}"
                }

                empty_resp = await client.post(
                    "/api/v1/claims",
                    data={"domain": ClaimDomain.AUTO.value},
                    headers=auth_headers,
                )
                assert empty_resp.status_code == 422

                post_resp = await client.post(
                    "/api/v1/claims",
                    data={"domain": ClaimDomain.AUTO.value},
                    headers=auth_headers,
                    files={
                        "damage_photo": ("damage.png", damage_bytes, "image/png"),
                        "invoice_bill": ("invoice.pdf", invoice_bytes, "application/pdf"),
                        "voice_note": ("statement.wav", voice_bytes, "audio/wav"),
                        "policy_pdf": ("policy.pdf", policy_bytes, "application/pdf"),
                    },
                )
                assert post_resp.status_code == 201, post_resp.text

                claim_data = ClaimStatusResponse.model_validate(post_resp.json())
                created_claim_id = claim_data.claim_id
                uploaded_keys = [artifact.object_key for artifact in claim_data.artifacts]

                assert claim_data.domain == ClaimDomain.AUTO
                assert claim_data.status == ClaimStatus.PENDING
                assert claim_data.task_id is not None and len(claim_data.task_id) > 0
                assert len(claim_data.artifacts) == 4

                by_type = {item.artifact_type: item for item in claim_data.artifacts}
                assert set(by_type.keys()) == {
                    ArtifactType.DAMAGE_PHOTO,
                    ArtifactType.INVOICE_BILL,
                    ArtifactType.VOICE_NOTE,
                    ArtifactType.POLICY_PDF,
                }
                assert by_type[ArtifactType.DAMAGE_PHOTO].sha256_checksum == (
                    hashlib.sha256(damage_bytes).hexdigest()
                )
                assert by_type[ArtifactType.DAMAGE_PHOTO].perceptual_hash is not None
                assert by_type[ArtifactType.INVOICE_BILL].perceptual_hash is None
                assert by_type[ArtifactType.VOICE_NOTE].perceptual_hash is None
                assert by_type[ArtifactType.POLICY_PDF].perceptual_hash is None

                assert (
                    await storage.get_object_bytes(
                        by_type[ArtifactType.DAMAGE_PHOTO].object_key
                    )
                    == damage_bytes
                )

                get_resp = await client.get(
                    f"/api/v1/claims/{created_claim_id}",
                    headers=auth_headers,
                )
                assert get_resp.status_code == 200
                fetched = ClaimStatusResponse.model_validate(get_resp.json())
                assert fetched.claim_id == created_claim_id
                assert fetched.status == ClaimStatus.PENDING
                assert len(fetched.artifacts) == 4

                missing_resp = await client.get(
                    f"/api/v1/claims/{uuid4()}",
                    headers=auth_headers,
                )
                assert missing_resp.status_code == 404

                raw_worker_result = await asyncio.to_thread(
                    process_claim_packet, str(created_claim_id)
                )
                worker_result = ClaimProcessingResult.model_validate(raw_worker_result)
                assert worker_result.claim_id == created_claim_id
                assert worker_result.previous_status == ClaimStatus.PENDING
                assert worker_result.status in {
                    ClaimStatus.COMPLETED,
                    ClaimStatus.AWAITING_HUMAN_REVIEW,
                }
                assert worker_result.transitions == [
                    ClaimStatus.PENDING,
                    ClaimStatus.EXTRACTING,
                    ClaimStatus.EXTRACTED,
                    worker_result.status,
                ]

                post_worker_get = await client.get(
                    f"/api/v1/claims/{created_claim_id}",
                    headers=auth_headers,
                )
                assert post_worker_get.status_code == 200
                extracted_claim = ClaimStatusResponse.model_validate(post_worker_get.json())
                assert extracted_claim.status == worker_result.status
    finally:
        for key in uploaded_keys:
            await storage.delete_object(key)
        if created_claim_id is not None:
            async with get_session_factory()() as session:
                await session.execute(delete(Claim).where(Claim.id == created_claim_id))
                await session.commit()
        get_settings.cache_clear()
