from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import logging
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.sql import Select

import app.api.claims as claims_api
from app.core.auth import (
    create_access_token,
    decode_access_token,
    hash_password,
    seed_demo_users,
    verify_password,
)
from app.core.config import Settings, get_settings
from app.core.database import get_db_session
from app.core.guardrails import get_redis_client
from app.main import app
from app.models.claim import Claim, EvidenceItem
from app.models.user import User
from app.schemas.claim import (
    ArtifactType,
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
    ReviewQueueResponse,
    StoredArtifactResult,
)
from app.schemas.enums import UserRole
from app.services.storage import get_storage_service


class _InMemoryRedisGuardrails:
    """In-memory async Redis double supporting rate limit and idempotency operations."""

    def __init__(self, *, fail_on_all: bool = False) -> None:
        self.fail_on_all = fail_on_all
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, name: str) -> str | None:
        if self.fail_on_all:
            raise OSError("Simulated Redis outage")
        return self.values.get(name)

    async def set(
        self,
        name: str,
        value: str | bytes,
        *,
        ex: int | None = None,
    ) -> bool:
        if self.fail_on_all:
            raise OSError("Simulated Redis outage")
        self.values[name] = value.decode("utf-8") if isinstance(value, bytes) else value
        if ex is not None:
            self.ttls[name] = ex
        return True

    async def incr(self, name: str) -> int:
        if self.fail_on_all:
            raise OSError("Simulated Redis outage")
        current = int(self.values.get(name, "0")) + 1
        self.values[name] = str(current)
        return current

    async def expire(self, name: str, time: int) -> bool:
        if self.fail_on_all:
            raise OSError("Simulated Redis outage")
        self.ttls[name] = time
        return True

    async def ttl(self, name: str) -> int:
        if self.fail_on_all:
            raise OSError("Simulated Redis outage")
        return self.ttls.get(name, -1)

    async def aclose(self) -> None:
        return None


class _MemoryStorageService:
    """In-memory StorageService test double."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def upload_artifact(
        self,
        *,
        claim_id: UUID,
        artifact_type: ArtifactType,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> StoredArtifactResult:
        object_key = f"claims/{claim_id}/{artifact_type.value.lower()}/{uuid4().hex}_{filename}"
        self.objects[object_key] = data
        return StoredArtifactResult(
            artifact_type=artifact_type,
            original_filename=filename,
            content_type=content_type,
            size_bytes=len(data),
            bucket="vericlaim-evidence",
            object_key=object_key,
            sha256_checksum="a" * 64,
            perceptual_hash=None,
        )

    async def delete_object(self, object_key: str) -> None:
        self.objects.pop(object_key, None)


class _InMemoryAuthAndClaimSession:
    """In-memory AsyncSession double supporting User and Claim queries."""

    def __init__(self, users: dict[UUID, User], claims: dict[UUID, Claim]) -> None:
        self.users = users
        self.claims = claims
        self._pending: list[object] = []

    def add(self, obj: object) -> None:
        self._pending.append(obj)

    async def flush(self) -> None:
        now = datetime.now(timezone.utc)
        for obj in list(self._pending):
            if isinstance(obj, User):
                if obj.id is None:
                    obj.id = uuid4()
                if obj.created_at is None:
                    obj.created_at = now
                if obj.updated_at is None:
                    obj.updated_at = now
                self.users[obj.id] = obj
            elif isinstance(obj, Claim):
                if obj.id is None:
                    obj.id = uuid4()
                if obj.created_at is None:
                    obj.created_at = now
                if obj.updated_at is None:
                    obj.updated_at = now
                if obj.artifacts is None:
                    obj.artifacts = []
                self.claims[obj.id] = obj
            elif isinstance(obj, EvidenceItem):
                if obj.id is None:
                    obj.id = uuid4()
                if obj.created_at is None:
                    obj.created_at = now
                parent = self.claims.get(obj.claim_id)
                if parent is not None and obj not in parent.artifacts:
                    parent.artifacts.append(obj)
        self._pending.clear()

    async def commit(self) -> None:
        await self.flush()

    async def refresh(self, _obj: object) -> None:
        return None

    async def rollback(self) -> None:
        self._pending.clear()

    @staticmethod
    def _extract_filter_values(stmt: Select[object]) -> dict[str, object]:
        filters: dict[str, object] = {}
        for criterion in stmt._where_criteria:  # type: ignore[attr-defined]
            left = getattr(criterion, "left", None)
            right = getattr(criterion, "right", None)
            key = getattr(left, "key", None)
            if key is not None and hasattr(right, "value"):
                filters[str(key)] = right.value
        return filters

    async def scalar(self, stmt: object) -> object | None:
        if not isinstance(stmt, Select):
            return None
        entity = stmt.column_descriptions[0].get("entity")
        filters = self._extract_filter_values(stmt)
        if entity is User:
            for user in self.users.values():
                if "email" in filters and user.email != filters["email"]:
                    continue
                if "id" in filters and user.id != filters["id"]:
                    continue
                return user
            return None
        if entity is Claim:
            for claim in self.claims.values():
                if "id" in filters and claim.id != filters["id"]:
                    continue
                if "claimant_id" in filters and claim.claimant_id != filters["claimant_id"]:
                    continue
                return claim
            return None
        return None

    async def scalars(self, stmt: object) -> list[object]:
        if not isinstance(stmt, Select):
            return []
        col_desc = stmt.column_descriptions[0]
        entity = col_desc.get("entity")
        expr = col_desc.get("expr")
        filters = self._extract_filter_values(stmt)

        if entity is User or getattr(expr, "class_", None) is User:
            matched_users = list(self.users.values())
            for criterion in stmt._where_criteria:  # type: ignore[attr-defined]
                right = getattr(criterion, "right", None)
                if hasattr(right, "value") and isinstance(right.value, list):
                    allowed = set(right.value)
                    matched_users = [u for u in matched_users if u.email in allowed]
            if getattr(expr, "key", None) == "email":
                return [u.email for u in matched_users]
            return matched_users

        if entity is Claim:
            matched_claims = list(self.claims.values())
            if "claimant_id" in filters:
                matched_claims = [
                    c for c in matched_claims if c.claimant_id == filters["claimant_id"]
                ]
            if "status" in filters:
                matched_claims = [c for c in matched_claims if c.status == filters["status"]]
            matched_claims.sort(key=lambda c: c.updated_at, reverse=True)
            return matched_claims
        return []


def _test_settings() -> Settings:
    return Settings(
        jwt_secret_key="test-jwt-secret-key-at-least-32-bytes-long",
        jwt_expire_minutes=60,
        inline_background_worker=True,
        cors_origins="https://app.vericlaim.example,http://localhost:3000",
    )


def test_password_hashing_and_jwt_roundtrip() -> None:
    """Verify pbkdf2_hmac password hashing and PyJWT HS256 encode/decode."""
    hashed = hash_password("SuperSecret123!", iterations=10_000)
    assert hashed.startswith("pbkdf2_sha256$10000$")
    assert verify_password("SuperSecret123!", hashed) is True
    assert verify_password("WrongPassword!", hashed) is False
    assert verify_password("SuperSecret123!", "malformed-hash") is False

    settings = _test_settings()
    user = User(
        id=uuid4(),
        email="alice@example.com",
        password_hash=hashed,
        full_name="Alice Claimant",
        role=UserRole.CLAIMANT,
        claimant_id="claimant-alice",
    )
    token = create_access_token(user, settings=settings)
    payload = decode_access_token(token, settings=settings)
    assert payload.sub == str(user.id)
    assert payload.email == "alice@example.com"
    assert payload.role == UserRole.CLAIMANT
    assert payload.claimant_id == "claimant-alice"

    expired_token = jwt.encode(
        {
            "sub": str(user.id),
            "email": user.email,
            "role": "CLAIMANT",
            "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret_key,
        algorithm="HS256",
    )
    with pytest.raises(HTTPException) as exc_info:
        decode_access_token(expired_token, settings=settings)
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_demo_seeding_and_auth_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify demo user seeding, /register, /login, /me, and public /health."""
    users_db: dict[UUID, User] = {}
    claims_db: dict[UUID, Claim] = {}
    settings = _test_settings()
    session = _InMemoryAuthAndClaimSession(users_db, claims_db)

    await seed_demo_users(session)  # type: ignore[arg-type]
    await seed_demo_users(session)  # idempotent second call
    assert len(users_db) == 2
    by_email = {u.email: u for u in users_db.values()}
    assert by_email["claimant@vericlaim.demo"].role == UserRole.CLAIMANT
    assert by_email["claimant@vericlaim.demo"].claimant_id == "claimant-demo-01"
    assert by_email["adjuster@vericlaim.demo"].role == UserRole.ADJUSTER
    assert by_email["adjuster@vericlaim.demo"].claimant_id is None

    async def _override_db() -> AsyncIterator[_InMemoryAuthAndClaimSession]:
        yield _InMemoryAuthAndClaimSession(users_db, claims_db)

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == 200

            # Demo claimant login
            login_resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "claimant@vericlaim.demo", "password": "Claimant123!"},
            )
            assert login_resp.status_code == 200, login_resp.text
            login_body = login_resp.json()
            assert login_body["token_type"] == "bearer"
            assert login_body["user"]["role"] == "CLAIMANT"
            assert login_body["user"]["claimant_id"] == "claimant-demo-01"

            # Wrong password -> 401
            bad_login = await client.post(
                "/api/v1/auth/login",
                json={"email": "claimant@vericlaim.demo", "password": "WrongPassword!"},
            )
            assert bad_login.status_code == 401

            # Register new CLAIMANT -> 201 + token
            reg_resp = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": "new.user@example.com",
                    "password": "NewUserPass123!",
                    "full_name": "New User",
                },
            )
            assert reg_resp.status_code == 201, reg_resp.text
            reg_body = reg_resp.json()
            assert reg_body["user"]["role"] == "CLAIMANT"
            assert reg_body["user"]["claimant_id"] == "new.user@example.com"

            # Duplicate email -> 409
            dup_resp = await client.post(
                "/api/v1/auth/register",
                json={
                    "email": "new.user@example.com",
                    "password": "NewUserPass123!",
                    "full_name": "New User",
                },
            )
            assert dup_resp.status_code == 409

            # /me requires auth and returns profile
            unauth_me = await client.get("/api/v1/auth/me")
            assert unauth_me.status_code == 401

            me_resp = await client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {reg_body['access_token']}"},
            )
            assert me_resp.status_code == 200
            assert me_resp.json()["email"] == "new.user@example.com"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_claims_rbac_privacy_and_spoofing_protection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify RBAC across POST/GET/review-queue/review and claimant_id anti-spoofing."""
    users_db: dict[UUID, User] = {}
    claims_db: dict[UUID, Claim] = {}
    settings = _test_settings()
    redis_double = _InMemoryRedisGuardrails()
    storage_double = _MemoryStorageService()
    scheduled_ids: list[str] = []

    def _fake_inline_task(claim_id: str) -> dict[str, object]:
        scheduled_ids.append(claim_id)
        return {"claim_id": claim_id}

    monkeypatch.setattr(claims_api, "process_claim_packet", _fake_inline_task)

    seed_session = _InMemoryAuthAndClaimSession(users_db, claims_db)
    await seed_demo_users(seed_session)  # type: ignore[arg-type]

    second_claimant = User(
        id=uuid4(),
        email="other@example.com",
        password_hash=hash_password("OtherPass123!", iterations=10_000),
        full_name="Other Claimant",
        role=UserRole.CLAIMANT,
        claimant_id=None,  # tests fallback to email when claimant_id is unset
    )
    users_db[second_claimant.id] = second_claimant

    async def _override_db() -> AsyncIterator[_InMemoryAuthAndClaimSession]:
        yield _InMemoryAuthAndClaimSession(users_db, claims_db)

    async def _override_redis() -> AsyncIterator[_InMemoryRedisGuardrails]:
        yield redis_double

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_redis_client] = _override_redis
    app.dependency_overrides[get_storage_service] = lambda: storage_double

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Unauthenticated access to claim endpoints -> 401
            assert (await client.get("/api/v1/claims")).status_code == 401
            assert (await client.get("/api/v1/claims/review-queue")).status_code == 401
            assert (
                await client.post(
                    "/api/v1/claims",
                    data={"domain": ClaimDomain.AUTO.value},
                    files={"invoice_bill": ("inv.pdf", b"%PDF-1.4", "application/pdf")},
                )
            ).status_code == 401

            claimant_login = await client.post(
                "/api/v1/auth/login",
                json={"email": "claimant@vericlaim.demo", "password": "Claimant123!"},
            )
            claimant_headers = {
                "Authorization": f"Bearer {claimant_login.json()['access_token']}"
            }

            adjuster_login = await client.post(
                "/api/v1/auth/login",
                json={"email": "adjuster@vericlaim.demo", "password": "Adjuster123!"},
            )
            adjuster_headers = {
                "Authorization": f"Bearer {adjuster_login.json()['access_token']}"
            }

            other_token = create_access_token(second_claimant, settings=settings)
            other_headers = {"Authorization": f"Bearer {other_token}"}

            # Claimant submits claim while attempting to spoof claimant_id="spoofed-victim"
            c1_resp = await client.post(
                "/api/v1/claims",
                data={
                    "domain": ClaimDomain.AUTO.value,
                    "claimant_id": "spoofed-victim",
                },
                headers=claimant_headers,
                files={"invoice_bill": ("inv1.pdf", b"%PDF-1.4\n1", "application/pdf")},
            )
            assert c1_resp.status_code == 201, c1_resp.text
            c1 = ClaimStatusResponse.model_validate(c1_resp.json())
            assert c1.claimant_id == "claimant-demo-01"

            # Second claimant (with claimant_id=None) binds to their email
            c2_resp = await client.post(
                "/api/v1/claims",
                data={"domain": ClaimDomain.HEALTH.value},
                headers=other_headers,
                files={"invoice_bill": ("inv2.pdf", b"%PDF-1.4\n2", "application/pdf")},
            )
            assert c2_resp.status_code == 201, c2_resp.text
            c2 = ClaimStatusResponse.model_validate(c2_resp.json())
            assert c2.claimant_id == "other@example.com"

            # GET /api/v1/claims filtering by role
            claimant_list = ReviewQueueResponse.model_validate(
                (await client.get("/api/v1/claims", headers=claimant_headers)).json()
            )
            assert claimant_list.total == 1
            assert claimant_list.items[0].claim_id == c1.claim_id

            adjuster_list = ReviewQueueResponse.model_validate(
                (await client.get("/api/v1/claims", headers=adjuster_headers)).json()
            )
            assert adjuster_list.total == 2

            # GET /api/v1/claims/{claim_id} privacy enforcement
            assert (
                await client.get(f"/api/v1/claims/{c1.claim_id}", headers=claimant_headers)
            ).status_code == 200
            assert (
                await client.get(f"/api/v1/claims/{c2.claim_id}", headers=claimant_headers)
            ).status_code == 403
            assert (
                await client.get(f"/api/v1/claims/{c2.claim_id}", headers=adjuster_headers)
            ).status_code == 200

            # HITL adjuster endpoints strictly enforce ADJUSTER role (403 for CLAIMANT)
            assert (
                await client.get("/api/v1/claims/review-queue", headers=claimant_headers)
            ).status_code == 403
            assert (
                await client.get("/api/v1/claims/review-queue", headers=adjuster_headers)
            ).status_code == 200
            assert (
                await client.post(
                    f"/api/v1/claims/{c1.claim_id}/review",
                    headers=claimant_headers,
                    json={"decision": "APPROVED", "reviewer_notes": "Attempted bypass"},
                )
            ).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_rate_limiting_idempotency_and_redis_fail_open(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify 5/60s rate limit (429 + Retry-After), Idempotency-Key caching, and fail-open."""
    users_db: dict[UUID, User] = {}
    claims_db: dict[UUID, Claim] = {}
    settings = _test_settings()
    redis_double = _InMemoryRedisGuardrails()
    storage_double = _MemoryStorageService()
    scheduled_count = 0

    def _fake_inline_task(claim_id: str) -> dict[str, object]:
        nonlocal scheduled_count
        scheduled_count += 1
        return {"claim_id": claim_id}

    monkeypatch.setattr(claims_api, "process_claim_packet", _fake_inline_task)

    claimant = User(
        id=uuid4(),
        email="rate.tester@example.com",
        password_hash=hash_password("Pass12345!", iterations=10_000),
        full_name="Rate Tester",
        role=UserRole.CLAIMANT,
        claimant_id="claimant-rate-01",
    )
    users_db[claimant.id] = claimant
    token = create_access_token(claimant, settings=settings)
    headers = {"Authorization": f"Bearer {token}"}

    async def _override_db() -> AsyncIterator[_InMemoryAuthAndClaimSession]:
        yield _InMemoryAuthAndClaimSession(users_db, claims_db)

    async def _override_redis() -> AsyncIterator[_InMemoryRedisGuardrails]:
        yield redis_double

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_redis_client] = _override_redis
    app.dependency_overrides[get_storage_service] = lambda: storage_double

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Idempotency-Key caches response and avoids duplicate claim/worker execution
            idem_headers = {**headers, "Idempotency-Key": "submit-001"}
            first = await client.post(
                "/api/v1/claims",
                data={"domain": ClaimDomain.AUTO.value},
                headers=idem_headers,
                files={"invoice_bill": ("inv.pdf", b"%PDF-1.4\nA", "application/pdf")},
            )
            assert first.status_code == 201
            second = await client.post(
                "/api/v1/claims",
                data={"domain": ClaimDomain.AUTO.value},
                headers=idem_headers,
                files={"invoice_bill": ("inv.pdf", b"%PDF-1.4\nA", "application/pdf")},
            )
            assert second.status_code == 201
            assert second.json()["claim_id"] == first.json()["claim_id"]
            assert len(claims_db) == 1
            assert scheduled_count == 1

            # 2. Submit 4 more claims (total 5 counted submissions) -> all succeed
            for idx in range(4):
                ok_resp = await client.post(
                    "/api/v1/claims",
                    data={"domain": ClaimDomain.AUTO.value},
                    headers=headers,
                    files={"invoice_bill": (f"inv{idx}.pdf", b"%PDF-1.4\nB", "application/pdf")},
                )
                assert ok_resp.status_code == 201

            # 3. 6th submission within 60s -> 429 Too Many Requests + Retry-After
            limited = await client.post(
                "/api/v1/claims",
                data={"domain": ClaimDomain.AUTO.value},
                headers=headers,
                files={"invoice_bill": ("inv6.pdf", b"%PDF-1.4\nC", "application/pdf")},
            )
            assert limited.status_code == 429
            assert "Retry-After" in limited.headers
            assert int(limited.headers["Retry-After"]) >= 1

            # 4. Redis outage fails open gracefully with warning log
            redis_double.fail_on_all = True
            with caplog.at_level(logging.WARNING):
                fail_open_resp = await client.post(
                    "/api/v1/claims",
                    data={"domain": ClaimDomain.AUTO.value},
                    headers={**headers, "Idempotency-Key": "outage-key"},
                    files={"invoice_bill": ("inv7.pdf", b"%PDF-1.4\nD", "application/pdf")},
                )
            assert fail_open_resp.status_code == 201
            assert any("failing open" in rec.message.lower() or "unavailable" in rec.message.lower() for rec in caplog.records)

            # 5. CORS preflight allows Authorization and Idempotency-Key headers
            preflight = await client.options(
                "/api/v1/claims",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Authorization, Idempotency-Key",
                },
            )
            assert preflight.status_code == 200
            allowed = preflight.headers.get("access-control-allow-headers", "").lower()
            assert "authorization" in allowed
            assert "idempotency-key" in allowed
    finally:
        app.dependency_overrides.clear()
