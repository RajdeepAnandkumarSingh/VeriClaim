from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
from uuid import uuid4

from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import worker_session_scope
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.mcp_tools import (
    DeterministicPayoutRequest,
    DeterministicPayoutResponse,
    McpToolError,
    PayoutStepBreakdown,
    ProvisionalSettlementRequest,
    ProvisionalSettlementResponse,
)

class McpDomainError(Exception):
    """Domain error carrying a structured McpErrorCode."""

    def __init__(self, error_code: str, message: str, *, details: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details = details or {}

_TWO_PLACES = Decimal("0.01")
_HUNDRED = Decimal("100")
_ZERO = Decimal("0.00")

mcp = MCPServer("vericlaim-payout-ledger")

_override_session_scope: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None


def configure_payout_dependencies(
    *,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> None:
    """Configure optional test/runtime PostgreSQL session scope override."""
    global _override_session_scope
    _override_session_scope = session_scope_factory


def _money(value: float | Decimal) -> Decimal:
    """Convert numeric input to a 2-decimal-place Decimal using ROUND_HALF_UP."""
    return Decimal(str(value)).quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def calculate_deterministic_payout_impl(
    request: DeterministicPayoutRequest,
) -> DeterministicPayoutResponse:
    """Compute exact eligible insurance payout using Decimal arithmetic (zero LLM math)."""
    claimed = _money(request.claimed_amount)
    excluded_input = _money(request.excluded_items_total)
    excluded = min(claimed, max(_ZERO, excluded_input))
    eligible_after_exclusions = max(_ZERO, claimed - excluded)

    dep_pct = Decimal(str(request.depreciation_pct))
    depreciation_amount = (eligible_after_exclusions * dep_pct / _HUNDRED).quantize(
        _TWO_PLACES, rounding=ROUND_HALF_UP
    )
    after_depreciation = max(_ZERO, eligible_after_exclusions - depreciation_amount)

    deductible = _money(request.deductible)
    deductible_applied = min(after_depreciation, max(_ZERO, deductible))
    after_deductible = max(_ZERO, after_depreciation - deductible_applied)

    cap = _money(request.coverage_cap)
    approved_payout = min(after_deductible, max(_ZERO, cap))
    cap_reduction = max(_ZERO, after_deductible - approved_payout)

    steps = [
        PayoutStepBreakdown(
            step="1_deduct_excluded_items",
            formula=f"{claimed:.2f} - {excluded:.2f}",
            amount=float(eligible_after_exclusions),
        ),
        PayoutStepBreakdown(
            step="2_apply_depreciation",
            formula=f"{eligible_after_exclusions:.2f} - ({eligible_after_exclusions:.2f} * {dep_pct}%)",
            amount=float(after_depreciation),
        ),
        PayoutStepBreakdown(
            step="3_apply_deductible",
            formula=f"{after_depreciation:.2f} - {deductible_applied:.2f}",
            amount=float(after_deductible),
        ),
        PayoutStepBreakdown(
            step="4_enforce_coverage_cap",
            formula=f"min({after_deductible:.2f}, {cap:.2f})",
            amount=float(approved_payout),
        ),
    ]

    return DeterministicPayoutResponse(
        claimed_amount=float(claimed),
        excluded_items_total=float(excluded),
        eligible_after_exclusions=float(eligible_after_exclusions),
        depreciation_pct=float(dep_pct),
        depreciation_amount=float(depreciation_amount),
        after_depreciation=float(after_depreciation),
        deductible_applied=float(deductible_applied),
        after_deductible=float(after_deductible),
        coverage_cap=float(cap),
        cap_reduction=float(cap_reduction),
        approved_payout=float(approved_payout),
        calculation_steps=steps,
    )


async def record_provisional_settlement_impl(
    request: ProvisionalSettlementRequest,
    *,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> ProvisionalSettlementResponse:
    """Write an immutable append-only settlement audit record with (claim_id + step_id) idempotency."""
    scope_factory = session_scope_factory or _override_session_scope or worker_session_scope
    audit_id = uuid4()
    recorded_at = datetime.now(timezone.utc)
    normalized_amount = float(_money(request.approved_amount))
    normalized_status = request.status.strip().upper()
    clean_notes = request.audit_notes.strip()
    step_id = request.step_id.strip()
    idempotency_key = (request.idempotency_key or f"{request.claim_id}:{step_id}").strip()
    idem_marker = f"[idempotency_key={idempotency_key}]"
    stored_notes = clean_notes if idem_marker in clean_notes else f"{clean_notes} {idem_marker}"

    canonical_payload = (
        f"{idempotency_key}|{request.claim_id}|{normalized_amount:.2f}|"
        f"{normalized_status}|{stored_notes}"
    )
    record_hash = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    async with scope_factory() as session:
        claim = await session.scalar(select(Claim).where(Claim.id == request.claim_id))
        if claim is None:
            raise McpDomainError(
                "ERR_MISSING_ARTIFACT",
                f"Claim {request.claim_id} was not found.",
                details={"claim_id": str(request.claim_id)},
            )

        existing_records = await session.scalars(
            select(SettlementAuditRecord).where(
                SettlementAuditRecord.claim_id == request.claim_id
            )
        )
        for existing in existing_records:
            if existing.record_hash == record_hash or idem_marker in existing.audit_notes:
                if (
                    float(_money(existing.approved_amount)) == normalized_amount
                    and existing.status.strip().upper() == normalized_status
                ):
                    return ProvisionalSettlementResponse(
                        ok=True,
                        audit_id=existing.id,
                        claim_id=existing.claim_id,
                        approved_amount=float(_money(existing.approved_amount)),
                        status=existing.status,
                        audit_notes=existing.audit_notes,
                        step_id=step_id,
                        idempotency_key=idempotency_key,
                        idempotent_replay=True,
                        record_hash=existing.record_hash,
                        recorded_at=existing.created_at,
                        immutable=True,
                    )
                raise McpDomainError(
                    "ERR_DUPLICATE_SETTLEMENT",
                    f"Conflicting settlement already recorded for idempotency_key '{idempotency_key}'.",
                    details={
                        "claim_id": str(request.claim_id),
                        "step_id": step_id,
                        "idempotency_key": idempotency_key,
                    },
                )

        audit_row = SettlementAuditRecord(
            id=audit_id,
            claim_id=request.claim_id,
            approved_amount=normalized_amount,
            status=normalized_status,
            audit_notes=stored_notes,
            record_hash=record_hash,
            created_at=recorded_at,
        )
        session.add(audit_row)
        await session.commit()

    return ProvisionalSettlementResponse(
        ok=True,
        audit_id=audit_id,
        claim_id=request.claim_id,
        approved_amount=normalized_amount,
        status=normalized_status,
        audit_notes=stored_notes,
        step_id=step_id,
        idempotency_key=idempotency_key,
        idempotent_replay=False,
        record_hash=record_hash,
        recorded_at=recorded_at,
        immutable=True,
    )


@mcp.tool()
def calculate_deterministic_payout(
    claimed_amount: float,
    deductible: float,
    coverage_cap: float,
    depreciation_pct: float,
    excluded_items_total: float,
) -> dict[str, object]:
    """Compute exact eligible payout in pure Python with step-by-step line-item math."""
    try:
        request = DeterministicPayoutRequest(
            claimed_amount=claimed_amount,
            deductible=deductible,
            coverage_cap=coverage_cap,
            depreciation_pct=depreciation_pct,
            excluded_items_total=excluded_items_total,
        )
    except ValidationError as exc:
        return McpToolError(
            error_code="ERR_VALIDATION",
            message="Invalid payout calculation inputs.",
            details={"error": str(exc)},
        ).model_dump(mode="json")
    response = calculate_deterministic_payout_impl(request)
    return response.model_dump(mode="json")


@mcp.tool()
async def record_provisional_settlement(
    claim_id: str,
    approved_amount: float,
    status: str,
    audit_notes: str,
    step_id: str = "finalize_settlement",
) -> dict[str, object]:
    """Write an immutable provisional settlement audit record to PostgreSQL with idempotency."""
    try:
        request = ProvisionalSettlementRequest(
            claim_id=claim_id,  # type: ignore[arg-type]
            approved_amount=approved_amount,
            status=status,
            audit_notes=audit_notes,
            step_id=step_id,
        )
        response = await record_provisional_settlement_impl(request)
        return response.model_dump(mode="json")
    except ValidationError as exc:
        return McpToolError(
            error_code="ERR_VALIDATION",
            message="Invalid settlement request payload.",
            details={"error": str(exc)},
        ).model_dump(mode="json")
    except McpDomainError as exc:
        return McpToolError(
            error_code=exc.error_code,  # type: ignore[arg-type]
            message=exc.message,
            details=exc.details,
        ).model_dump(mode="json")


if __name__ == "__main__":
    mcp.run()
