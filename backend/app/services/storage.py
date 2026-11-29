import asyncio
import hashlib
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import aioboto3
import imagehash
from botocore.config import Config
from botocore.exceptions import ClientError
from PIL import Image, UnidentifiedImageError

from app.core.config import Settings, get_settings
from app.schemas.claim import ArtifactType, StoredArtifactResult


def _compute_image_phash_sync(data: bytes) -> str:
    """Compute perceptual hash (pHash) synchronously inside a worker thread."""
    with Image.open(BytesIO(data)) as image:
        return str(imagehash.phash(image))


def _is_image_artifact(artifact_type: ArtifactType, content_type: str) -> bool:
    """Return True when the uploaded artifact should be hashed as an image."""
    normalized = content_type.lower().strip()
    return normalized.startswith("image/") or artifact_type == ArtifactType.DAMAGE_PHOTO


class StorageService:
    """Async S3-compatible object storage service with cryptographic and perceptual hashing.

    Prefers ``S3_ENDPOINT_URL`` / ``S3_ACCESS_KEY`` / ``S3_SECRET_KEY`` /
    ``S3_BUCKET`` when set (e.g. Supabase S3), falling back to the ``MINIO_*``
    variables for local Docker development.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._session = aioboto3.Session()
        self._boto_config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
        )

    @property
    def bucket(self) -> str:
        """Return the configured evidence bucket name (cloud-first)."""
        return self._settings.resolved_s3_bucket

    def _client_kwargs(self) -> dict[str, object]:
        return {
            "service_name": "s3",
            "endpoint_url": self._settings.resolved_s3_endpoint,
            "aws_access_key_id": self._settings.resolved_s3_access_key,
            "aws_secret_access_key": self._settings.resolved_s3_secret_key,
            "region_name": self._settings.resolved_s3_region,
            "config": self._boto_config,
        }

    async def ensure_bucket_exists(self) -> None:
        """Verify or create the local MinIO bucket; cloud S3 buckets are pre-created."""
        if self._settings.s3_endpoint_url.strip():
            return

        async with self._session.client(**self._client_kwargs()) as s3:
            try:
                await s3.head_bucket(Bucket=self.bucket)
            except ClientError as exc:
                error_code = str(exc.response.get("Error", {}).get("Code", ""))
                if error_code in {"404", "NoSuchBucket", "NotFound"}:
                    await s3.create_bucket(Bucket=self.bucket)
                else:
                    raise

    async def compute_hashes(
        self,
        data: bytes,
        *,
        artifact_type: ArtifactType,
        content_type: str,
    ) -> tuple[str, str | None]:
        """Compute SHA-256 checksum and optional pHash for image artifacts."""
        sha256_checksum = hashlib.sha256(data).hexdigest()
        if not _is_image_artifact(artifact_type, content_type):
            return sha256_checksum, None

        try:
            phash = await asyncio.to_thread(_compute_image_phash_sync, data)
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError(
                f"Invalid image payload for artifact type {artifact_type.value}."
            ) from exc
        return sha256_checksum, phash

    async def upload_artifact(
        self,
        *,
        claim_id: UUID,
        artifact_type: ArtifactType,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> StoredArtifactResult:
        """Hash and upload an evidence artifact to MinIO."""
        safe_name = Path(filename).name or f"{artifact_type.value.lower()}.bin"
        object_key = (
            f"claims/{claim_id}/{artifact_type.value.lower()}/{uuid4().hex}_{safe_name}"
        )
        sha256_checksum, perceptual_hash = await self.compute_hashes(
            data,
            artifact_type=artifact_type,
            content_type=content_type,
        )

        metadata: dict[str, str] = {
            "claim_id": str(claim_id),
            "artifact_type": artifact_type.value,
            "sha256": sha256_checksum,
        }
        if perceptual_hash is not None:
            metadata["phash"] = perceptual_hash

        async with self._session.client(**self._client_kwargs()) as s3:
            await s3.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=data,
                ContentType=content_type,
                Metadata=metadata,
            )

        return StoredArtifactResult(
            artifact_type=artifact_type,
            original_filename=safe_name,
            content_type=content_type,
            size_bytes=len(data),
            bucket=self.bucket,
            object_key=object_key,
            sha256_checksum=sha256_checksum,
            perceptual_hash=perceptual_hash,
        )

    async def get_object_bytes(self, object_key: str) -> bytes:
        """Download raw object bytes from MinIO for verification or processing."""
        async with self._session.client(**self._client_kwargs()) as s3:
            response = await s3.get_object(Bucket=self.bucket, Key=object_key)
            body = response["Body"]
            return bytes(await body.read())

    async def delete_object(self, object_key: str) -> None:
        """Delete an object from MinIO by key."""
        async with self._session.client(**self._client_kwargs()) as s3:
            await s3.delete_object(Bucket=self.bucket, Key=object_key)


def get_storage_service() -> StorageService:
    """Return a StorageService configured from application settings."""
    return StorageService(settings=get_settings())
