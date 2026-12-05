from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.claims import (
    _claim_to_queue_item,
    _claim_to_status_response,
    _parse_payout_breakdown,
)
from app.core.auth import get_current_user
from app.core.database import get_db_session
from app.main import app
from app.models.claim import Claim
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
    ReviewQueueResponse,
)
from app.schemas.enums import UserRole
from app.schemas.mcp_tools import DeterministicPayoutResponse


def _make_claim_with_payout(
    payout_breakdown: dict[str, object] | None,
    *,
    status: ClaimStatus = ClaimStatus.AWAITING_HUMAN_REVIEW,
) -> Claim:
    now = datetime.now(timezone.utc)
    return Claim(
        id=uuid4(),
        domain=ClaimDomain.HEALTH,
        status=status,
        task_id="seed-vericlaim-demo-health-injection-04",
        claimant_id="demo-claimant-health-04",
        policy_start_date="2026-01-01",
        unified_facts=None,
        contradiction_report=None,
        fraud_score=0.9,
        payout_breakdown=payout_breakdown,
        investigation_report=None,
        artifacts=[],
        created_at=now,
        updated_at=now,
    )


def test_parse_payout_breakdown_defaults_missing_fields() -> None:
    parsed = _parse_payout_breakdown({"approved_payout": 1100.0})
    assert isinstance(parsed, DeterministicPayoutResponse)
    assert parsed.approved_payout == 1100.0
    assert parsed.claimed_amount == 1100.0
    assert parsed.excluded_items_total == 0.0
    assert parsed.eligible_after_exclusions == 0.0
    assert parsed.depreciation_pct == 0.0
    assert parsed.depreciation_amount == 0.0
    assert parsed.after_depreciation == 0.0
    assert parsed.deductible_applied == 0.0
    assert parsed.after_deductible == 0.0
    assert parsed.coverage_cap == 0.0
    assert parsed.cap_reduction == 0.0
    assert parsed.calculation_steps == []


def test_parse_payout_breakdown_preserves_explicit_claimed_amount_and_none() -> None:
    assert _parse_payout_breakdown(None) is None

    parsed = _parse_payout_breakdown(
        {"claimed_amount": 1350.0, "deductible_applied": 250.0, "approved_payout": 1100.0}
    )
    assert parsed is not None
    assert parsed.claimed_amount == 1350.0
    assert parsed.deductible_applied == 250.0
    assert parsed.approved_payout == 1100.0
    assert parsed.coverage_cap == 0.0


def test_serializers_handle_partial_payout_breakdown() -> None:
    claim = _make_claim_with_payout({"approved_payout": 1100.0})

    queue_item = _claim_to_queue_item(claim)
    assert queue_item.payout_breakdown is not None
    assert queue_item.payout_breakdown.approved_payout == 1100.0
    assert queue_item.payout_breakdown.claimed_amount == 1100.0

    status_resp = _claim_to_status_response(claim)
    assert status_resp.payout_breakdown is not None
    assert status_resp.payout_breakdown.approved_payout == 1100.0
    assert status_resp.payout_breakdown.claimed_amount == 1100.0


class _FakeSession:
    def __init__(self, claim: Claim) -> None:
        self._claim = claim

    async def scalars(self, _stmt: object) -> list[Claim]:
        return [self._claim]

    async def scalar(self, _stmt: object) -> Claim:
        return self._claim


@pytest.mark.asyncio
async def test_claims_endpoints_return_200_for_partial_payout_breakdown() -> None:
    claim = _make_claim_with_payout({"approved_payout": 1100.0})

    async def _override_db() -> object:
        yield _FakeSession(claim)

    async def _override_adjuster() -> UserPublic:
        return UserPublic(
            id=uuid4(),
            email="adjuster@vericlaim.demo",
            full_name="Demo Adjuster",
            role=UserRole.ADJUSTER,
            claimant_id=None,
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_adjuster
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            list_resp = await client.get("/api/v1/claims")
            assert list_resp.status_code == 200, list_resp.text
            list_data = ReviewQueueResponse.model_validate(list_resp.json())
            assert list_data.total == 1
            assert list_data.items[0].payout_breakdown is not None
            assert list_data.items[0].payout_breakdown.approved_payout == 1100.0

            queue_resp = await client.get("/api/v1/claims/review-queue")
            assert queue_resp.status_code == 200, queue_resp.text
            queue_data = ReviewQueueResponse.model_validate(queue_resp.json())
            assert queue_data.total == 1
            assert queue_data.items[0].payout_breakdown is not None
            assert queue_data.items[0].payout_breakdown.claimed_amount == 1100.0

            single_resp = await client.get(f"/api/v1/claims/{claim.id}")
            assert single_resp.status_code == 200, single_resp.text
            single_data = ClaimStatusResponse.model_validate(single_resp.json())
            assert single_data.payout_breakdown is not None
            assert single_data.payout_breakdown.approved_payout == 1100.0
            assert single_data.payout_breakdown.coverage_cap == 0.0
    finally:
        app.dependency_overrides.clear()
