from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Self
from uuid import UUID, uuid4

import pytest

from app.mcp_servers.claims_forensics_server import (
    LOOKUP_VENDOR_HISTORY_CYPHER,
    check_duplicate_image_hash,
    configure_forensics_dependencies,
    lookup_vendor_history,
    verify_exif_timeline,
)
from app.mcp_servers.claims_forensics_server import (
    mcp as forensics_mcp,
)
from app.mcp_servers.payout_ledger_server import (
    calculate_deterministic_payout,
    configure_payout_dependencies,
    record_provisional_settlement,
)
from app.mcp_servers.payout_ledger_server import (
    mcp as payout_mcp,
)
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.claim import ClaimDomain, ClaimStatus
from app.schemas.mcp_tools import (
    DeterministicPayoutResponse,
    DuplicateImageHashResponse,
    ExifTimelineResponse,
    ProvisionalSettlementResponse,
    VendorHistoryResponse,
)
from app.services.evidence_graph import FIND_IMAGE_HASH_CANDIDATES_CYPHER


class _FakeNeo4jResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, object]]:
        return list(self._rows)


class _FakeNeo4jTx:
    def __init__(
        self,
        hash_rows: list[dict[str, object]],
        vendor_rows: list[dict[str, object]],
    ) -> None:
        self._hash_rows = hash_rows
        self._vendor_rows = vendor_rows

    async def run(
        self,
        query: str,
        parameters: Mapping[str, object] | None = None,
    ) -> _FakeNeo4jResult:
        if query == FIND_IMAGE_HASH_CANDIDATES_CYPHER:
            exclude_id = str((parameters or {}).get("claim_id", ""))
            return _FakeNeo4jResult(
                [r for r in self._hash_rows if str(r.get("matched_claim_id")) != exclude_id]
            )
        if query == LOOKUP_VENDOR_HISTORY_CYPHER:
            return _FakeNeo4jResult(self._vendor_rows)
        raise AssertionError(f"Unexpected Cypher query: {query}")


class _FakeNeo4jSession:
    def __init__(self, tx: _FakeNeo4jTx) -> None:
        self._tx = tx

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute_read(
        self,
        fn: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await fn(self._tx, *args, **kwargs)


class _FakeNeo4jDriver:
    def __init__(
        self,
        *,
        hash_rows: list[dict[str, object]] | None = None,
        vendor_rows: list[dict[str, object]] | None = None,
    ) -> None:
        self._tx = _FakeNeo4jTx(hash_rows or [], vendor_rows or [])

    def session(self, **_kwargs: object) -> _FakeNeo4jSession:
        return _FakeNeo4jSession(self._tx)

    async def close(self) -> None:
        return None


class _FakeScalarResult:
    def __init__(self, items: list[object]) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)


class _FakeAsyncSession:
    """In-memory async SQLAlchemy session double supporting Claim & SettlementAuditRecord."""

    def __init__(
        self,
        claims: dict[UUID, Claim],
        audits: list[SettlementAuditRecord] | None = None,
    ) -> None:
        self.claims = claims
        self.audits: list[SettlementAuditRecord] = audits if audits is not None else []
        self.committed = False

    async def scalar(self, stmt: object) -> Claim | None:
        stmt_text = str(stmt)
        if "FROM claims" in stmt_text:
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]
            for cid, claim in self.claims.items():
                if str(cid) in compiled or cid.hex in compiled:
                    return claim
        return None

    async def scalars(self, stmt: object) -> _FakeScalarResult:
        stmt_text = str(stmt)
        if "FROM claims" in stmt_text:
            return _FakeScalarResult(list(self.claims.values()))
        if "FROM settlement_audit_records" in stmt_text:
            return _FakeScalarResult(list(self.audits))
        return _FakeScalarResult([])

    def add(self, obj: object) -> None:
        if isinstance(obj, SettlementAuditRecord):
            self.audits.append(obj)

    async def commit(self) -> None:
        self.committed = True


def test_mcp_servers_register_expected_tools() -> None:
    """Verify both MCPServer instances expose the exact expected tool names."""
    forensics_tools = {tool.name for tool in forensics_mcp._tool_manager.list_tools()}
    payout_tools = {tool.name for tool in payout_mcp._tool_manager.list_tools()}

    assert {
        "check_duplicate_image_hash",
        "lookup_vendor_history",
        "verify_exif_timeline",
    } <= forensics_tools
    assert {
        "calculate_deterministic_payout",
        "record_provisional_settlement",
    } <= payout_tools


def test_verify_exif_timeline_tool_flags_stripped_and_inconsistent() -> None:
    """Verify verify_exif_timeline directly catches stripped, pre-policy, pre-incident, and post-dated EXIF."""
    # 1. Stripped EXIF
    stripped = ExifTimelineResponse.model_validate(
        verify_exif_timeline(None, "2026-11-15", "2026-11-01")
    )
    assert stripped.is_consistent is False
    assert stripped.is_stripped is True
    assert "EXIF_TIMESTAMP_STRIPPED" in stripped.flags

    # 2. Pre-policy EXIF capture date
    pre_policy = ExifTimelineResponse.model_validate(
        verify_exif_timeline("2026:10:15 09:30:00", "2026-11-15", "2026-11-01")
    )
    assert pre_policy.is_consistent is False
    assert "EXIF_BEFORE_POLICY_START" in pre_policy.flags
    assert "EXIF_BEFORE_INCIDENT_DATE" in pre_policy.flags

    # 3. Post-dated / future EXIF timestamp
    post_dated = ExifTimelineResponse.model_validate(
        verify_exif_timeline("2099:01:05 12:00:00", "2026-11-15", "2026-11-01")
    )
    assert post_dated.is_consistent is False
    assert post_dated.is_post_dated is True
    assert "EXIF_POST_DATED_FUTURE_TIMESTAMP" in post_dated.flags

    # 4. Chronologically valid EXIF
    valid = ExifTimelineResponse.model_validate(
        verify_exif_timeline("2026:11:16 14:00:00", "2026-11-15", "2026-11-01")
    )
    assert valid.is_consistent is True
    assert valid.is_stripped is False
    assert valid.is_post_dated is False
    assert valid.flags == []


def test_calculate_deterministic_payout_tool_exact_math() -> None:
    """Verify calculate_deterministic_payout performs exact Decimal step-by-step math."""
    # Step 1: 5000.00 - 500.00 excluded = 4500.00
    # Step 2: 10% depreciation on 4500.00 = 450.00 -> 4050.00
    # Step 3: 500.00 deductible -> 3550.00
    # Step 4: min(3550.00, 3000.00 cap) -> 3000.00
    capped = DeterministicPayoutResponse.model_validate(
        calculate_deterministic_payout(
            claimed_amount=5000.0,
            deductible=500.0,
            coverage_cap=3000.0,
            depreciation_pct=10.0,
            excluded_items_total=500.0,
        )
    )
    assert capped.eligible_after_exclusions == 4500.0
    assert capped.depreciation_amount == 450.0
    assert capped.after_depreciation == 4050.0
    assert capped.deductible_applied == 500.0
    assert capped.after_deductible == 3550.0
    assert capped.cap_reduction == 550.0
    assert capped.approved_payout == 3000.0
    assert len(capped.calculation_steps) == 4

    # Under-cap scenario with rounding
    uncapped = DeterministicPayoutResponse.model_validate(
        calculate_deterministic_payout(
            claimed_amount=1200.55,
            deductible=250.0,
            coverage_cap=5000.0,
            depreciation_pct=15.0,
            excluded_items_total=100.55,
        )
    )
    # 1200.55 - 100.55 = 1100.00; 15% of 1100 = 165.00; 1100 - 165 = 935.00; -250 = 685.00
    assert uncapped.eligible_after_exclusions == 1100.0
    assert uncapped.depreciation_amount == 165.0
    assert uncapped.approved_payout == 685.0


@pytest.mark.asyncio
async def test_check_duplicate_image_hash_and_lookup_vendor_history_tools() -> None:
    """Verify check_duplicate_image_hash and lookup_vendor_history MCP tools directly."""
    c1_id = uuid4()
    c2_id = uuid4()
    current_id = uuid4()

    claims_map = {
        c1_id: Claim(
            id=c1_id,
            domain=ClaimDomain.AUTO,
            status=ClaimStatus.EXTRACTED,
            claimant_id="cust-01",
            contradiction_report={"is_flagged": True},
        ),
        c2_id: Claim(
            id=c2_id,
            domain=ClaimDomain.AUTO,
            status=ClaimStatus.EXTRACTED,
            claimant_id="cust-02",
            contradiction_report={"is_flagged": False},
        ),
    }
    audits = [
        SettlementAuditRecord(
            id=uuid4(),
            claim_id=c2_id,
            approved_amount=0.0,
            status="REJECTED",
            audit_notes="Duplicate invoice",
            record_hash="a" * 64,
            created_at=datetime.now(UTC),
        )
    ]

    fake_driver = _FakeNeo4jDriver(
        hash_rows=[
            {
                "matched_claim_id": str(c1_id),
                "matched_phash": "f0f0f0f0f0f0f0f0",
                "matched_sha256": "1" * 64,
            },
            {
                "matched_claim_id": str(current_id),
                "matched_phash": "f0f0f0f0f0f0f0f3",
                "matched_sha256": "2" * 64,
            },
        ],
        vendor_rows=[
            {
                "claim_id": str(c1_id),
                "status": "EXTRACTED",
                "vendor_name": "Shady Axle Garage",
                "claimant_id": "cust-01",
            },
            {
                "claim_id": str(c2_id),
                "status": "EXTRACTED",
                "vendor_name": "Shady Axle Garage",
                "claimant_id": "cust-02",
            },
        ],
    )

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_FakeAsyncSession]:
        yield _FakeAsyncSession(claims_map, audits)

    configure_forensics_dependencies(
        driver=fake_driver,  # type: ignore[arg-type]
        session_scope_factory=_fake_scope,  # type: ignore[arg-type]
    )
    try:
        dup_result = DuplicateImageHashResponse.model_validate(
            await check_duplicate_image_hash("f0f0f0f0f0f0f0f3", str(current_id))
        )
        assert dup_result.is_duplicate_found is True
        assert dup_result.match_count == 1
        assert dup_result.matches[0].matched_claim_id == str(c1_id)
        assert dup_result.matches[0].hamming_distance == 2

        vendor_result = VendorHistoryResponse.model_validate(
            await lookup_vendor_history("+1-555-019-9999")
        )
        assert vendor_result.historical_claim_count == 2
        assert vendor_result.rejected_or_flagged_count == 2
        assert vendor_result.rejection_rate == 1.0
        assert set(vendor_result.linked_claimants) == {"cust-01", "cust-02"}
        assert vendor_result.is_suspicious is True
    finally:
        configure_forensics_dependencies(driver=None, session_scope_factory=None)


@pytest.mark.asyncio
async def test_record_provisional_settlement_tool_persists_immutable_audit() -> None:
    """Verify record_provisional_settlement writes an immutable SettlementAuditRecord to PostgreSQL."""
    target_claim_id = uuid4()
    claims_map = {
        target_claim_id: Claim(
            id=target_claim_id,
            domain=ClaimDomain.AUTO,
            status=ClaimStatus.EXTRACTED,
        )
    }
    audits: list[SettlementAuditRecord] = []
    session_double = _FakeAsyncSession(claims_map, audits)

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_FakeAsyncSession]:
        yield session_double

    configure_payout_dependencies(session_scope_factory=_fake_scope)  # type: ignore[arg-type]
    try:
        settled = ProvisionalSettlementResponse.model_validate(
            await record_provisional_settlement(
                claim_id=str(target_claim_id),
                approved_amount=2450.75,
                status="PROVISIONAL_APPROVED",
                audit_notes="Approved after deductible and depreciation check.",
            )
        )
        assert settled.claim_id == target_claim_id
        assert settled.approved_amount == 2450.75
        assert settled.status == "PROVISIONAL_APPROVED"
        assert settled.immutable is True
        assert len(settled.record_hash) == 64
        assert session_double.committed is True
        assert len(audits) == 1
        assert audits[0].id == settled.audit_id
        assert audits[0].record_hash == settled.record_hash
    finally:
        configure_payout_dependencies(session_scope_factory=None)


@pytest.mark.asyncio
async def test_mcp_idempotency_and_structured_error_codes() -> None:
    """Verify (claim_id + step_id) idempotency and ERR_DUPLICATE_SETTLEMENT / ERR_MISSING_ARTIFACT / ERR_GRAPH_UNAVAILABLE."""
    target_claim_id = uuid4()
    claims_map = {
        target_claim_id: Claim(
            id=target_claim_id,
            domain=ClaimDomain.AUTO,
            status=ClaimStatus.EXTRACTED,
        )
    }
    audits: list[SettlementAuditRecord] = []
    session_double = _FakeAsyncSession(claims_map, audits)

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_FakeAsyncSession]:
        yield session_double

    configure_payout_dependencies(session_scope_factory=_fake_scope)  # type: ignore[arg-type]
    try:
        first = ProvisionalSettlementResponse.model_validate(
            await record_provisional_settlement(
                claim_id=str(target_claim_id),
                approved_amount=1500.0,
                status="AUTO_APPROVED",
                audit_notes="Initial settlement",
                step_id="step-finalize-1",
            )
        )
        assert first.idempotent_replay is False
        assert len(audits) == 1

        replay = ProvisionalSettlementResponse.model_validate(
            await record_provisional_settlement(
                claim_id=str(target_claim_id),
                approved_amount=1500.0,
                status="AUTO_APPROVED",
                audit_notes="Initial settlement",
                step_id="step-finalize-1",
            )
        )
        assert replay.idempotent_replay is True
        assert replay.audit_id == first.audit_id
        assert len(audits) == 1

        conflict = await record_provisional_settlement(
            claim_id=str(target_claim_id),
            approved_amount=9999.0,
            status="AUTO_APPROVED",
            audit_notes="Conflicting retry",
            step_id="step-finalize-1",
        )
        assert conflict["ok"] is False
        assert conflict["error_code"] == "ERR_DUPLICATE_SETTLEMENT"

        missing = await record_provisional_settlement(
            claim_id=str(uuid4()),
            approved_amount=500.0,
            status="AUTO_APPROVED",
            audit_notes="Unknown claim",
        )
        assert missing["ok"] is False
        assert missing["error_code"] == "ERR_MISSING_ARTIFACT"
    finally:
        configure_payout_dependencies(session_scope_factory=None)

    missing_artifact = await check_duplicate_image_hash(phash="", exclude_claim_id=str(target_claim_id))
    assert missing_artifact["ok"] is False
    assert missing_artifact["error_code"] == "ERR_MISSING_ARTIFACT"

    class _DownDriver:
        def session(self, **_kwargs: object) -> object:
            raise OSError("Neo4j unreachable")

    configure_forensics_dependencies(driver=_DownDriver())  # type: ignore[arg-type]
    try:
        graph_err = await check_duplicate_image_hash(
            phash="f0f0f0f0f0f0f0f0",
            exclude_claim_id=str(target_claim_id),
        )
        assert graph_err["ok"] is False
        assert graph_err["error_code"] == "ERR_GRAPH_UNAVAILABLE"
    finally:
        configure_forensics_dependencies(driver=None)
