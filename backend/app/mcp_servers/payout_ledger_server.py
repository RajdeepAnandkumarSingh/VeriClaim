import hashlib
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import worker_session_scope
from app.core.regional import normalize_currency_code, quantize_currency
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

_HUNDRED = Decimal(100)
_ZERO = Decimal(0)

mcp = MCPServer("vericlaim-payout-ledger")

_override_session_scope: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None


def configure_payout_dependencies(
    *,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> None:
    """Configure optional test/runtime PostgreSQL session scope override."""
    global _override_session_scope
    _override_session_scope = session_scope_factory


def _money(value: float | Decimal, currency_code: str = "USD") -> Decimal:
    """Convert numeric input to an ISO 4217 quantized Decimal using ROUND_HALF_UP."""
    return quantize_currency(value, currency_code)


def _apply_category_sub_limits(
    eligible: Decimal,
    *,
    sub_limits: dict[str, Decimal] | None,
    category_amounts: dict[str, Decimal] | None,
    currency_code: str,
) -> tuple[Decimal, Decimal]:
    """Clamp eligible line amounts against optional category sub-limits."""
    if not sub_limits:
        return eligible, quantize_currency(_ZERO, currency_code)

    normalized_limits = {
        k.strip().lower(): max(_ZERO, _money(v, currency_code))
        for k, v in sub_limits.items()
        if k.strip()
    }
    if not normalized_limits:
        return eligible, quantize_currency(_ZERO, currency_code)

    if category_amounts:
        raw_cat_sum = _ZERO
        capped_cat_sum = _ZERO
        for raw_cat, raw_amt in category_amounts.items():
            amt = max(_ZERO, _money(raw_amt, currency_code))
            raw_cat_sum += amt
            cat_key = raw_cat.strip().lower()
            limit = normalized_limits.get(cat_key)
            capped_cat_sum += min(amt, limit) if limit is not None else amt
        uncategorized_remainder = max(_ZERO, eligible - raw_cat_sum)
        after_sub_limits = min(eligible, capped_cat_sum + uncategorized_remainder)
    else:
        total_sub_limit = sum(normalized_limits.values(), _ZERO)
        after_sub_limits = min(eligible, total_sub_limit)

    after_sub_limits = quantize_currency(after_sub_limits, currency_code)
    reduction = max(_ZERO, eligible - after_sub_limits)
    return after_sub_limits, quantize_currency(reduction, currency_code)


def compute_payout_decimal(
    *,
    claimed_amount: Decimal,
    deductible: Decimal,
    coverage_cap: Decimal,
    depreciation_pct: Decimal,
    excluded_items_total: Decimal,
    currency_code: str = "USD",
    voluntary_deductible: Decimal = Decimal(0),
    sub_limits: dict[str, Decimal] | None = None,
    category_amounts: dict[str, Decimal] | None = None,
    zero_depreciation: bool = False,
    copay_percent: Decimal = Decimal(0),
) -> DeterministicPayoutResponse:
    """Pure Python Decimal payout calculator supporting sub-limits, zero-dep, voluntary deductible, and copay."""
    iso_currency = normalize_currency_code(currency_code)
    zero = quantize_currency(_ZERO, iso_currency)

    claimed = _money(claimed_amount, iso_currency)
    excluded_input = _money(excluded_items_total, iso_currency)
    excluded = min(claimed, max(zero, excluded_input))
    eligible_after_exclusions = max(zero, claimed - excluded)

    eligible_after_sublimits, sub_limit_reduction = _apply_category_sub_limits(
        eligible_after_exclusions,
        sub_limits=sub_limits,
        category_amounts=category_amounts,
        currency_code=iso_currency,
    )

    dep_pct = Decimal(0) if zero_depreciation else max(_ZERO, depreciation_pct)
    depreciation_amount = quantize_currency(
        eligible_after_sublimits * dep_pct / _HUNDRED,
        iso_currency,
    )
    after_depreciation = max(zero, eligible_after_sublimits - depreciation_amount)

    compulsory_ded = max(zero, _money(deductible, iso_currency))
    voluntary_ded = max(zero, _money(voluntary_deductible, iso_currency))
    deductible_applied = min(after_depreciation, compulsory_ded)
    after_compulsory = max(zero, after_depreciation - deductible_applied)
    voluntary_deductible_applied = min(after_compulsory, voluntary_ded)
    after_deductible = max(zero, after_compulsory - voluntary_deductible_applied)

    copay_pct = min(_HUNDRED, max(_ZERO, copay_percent))
    if copay_pct > _ZERO:
        after_copay = quantize_currency(
            after_deductible * (_HUNDRED - copay_pct) / _HUNDRED,
            iso_currency,
        )
        copay_amount = max(zero, after_deductible - after_copay)
    else:
        after_copay = after_deductible
        copay_amount = zero

    cap = max(zero, _money(coverage_cap, iso_currency))
    approved_payout = quantize_currency(min(after_copay, cap), iso_currency)
    cap_reduction = max(zero, after_copay - approved_payout)

    steps = [
        PayoutStepBreakdown(
            step="1_deduct_excluded_items",
            formula=f"{claimed} - {excluded}",
            amount=float(eligible_after_exclusions),
        ),
        PayoutStepBreakdown(
            step="2_apply_depreciation",
            formula=f"{eligible_after_sublimits} - ({eligible_after_sublimits} * {dep_pct}%)",
            amount=float(after_depreciation),
        ),
        PayoutStepBreakdown(
            step="3_apply_deductible",
            formula=(
                f"{after_depreciation} - ({deductible_applied} + {voluntary_deductible_applied})"
                if voluntary_ded > zero
                else f"{after_depreciation} - {deductible_applied}"
            ),
            amount=float(after_deductible),
        ),
        PayoutStepBreakdown(
            step="4_enforce_coverage_cap",
            formula=f"min({after_copay}, {cap})",
            amount=float(approved_payout),
        ),
    ]

    return DeterministicPayoutResponse(
        claimed_amount=float(claimed),
        excluded_items_total=float(excluded),
        eligible_after_exclusions=float(eligible_after_exclusions),
        sub_limit_reduction=float(sub_limit_reduction),
        depreciation_pct=float(dep_pct),
        depreciation_amount=float(depreciation_amount),
        after_depreciation=float(after_depreciation),
        deductible_applied=float(deductible_applied),
        voluntary_deductible_applied=float(voluntary_deductible_applied),
        after_deductible=float(after_deductible),
        copay_pct=float(copay_pct),
        copay_amount=float(copay_amount),
        coverage_cap=float(cap),
        cap_reduction=float(cap_reduction),
        approved_payout=float(approved_payout),
        currency_code=iso_currency,
        calculation_steps=steps,
    )


def calculate_deterministic_payout_impl(
    request: DeterministicPayoutRequest,
) -> DeterministicPayoutResponse:
    """Compute exact eligible insurance payout using Decimal arithmetic (zero LLM math)."""
    sub_limits_dec = (
        {k: Decimal(str(v)) for k, v in request.sub_limits.items()}
        if request.sub_limits is not None
        else None
    )
    category_amounts_dec = (
        {k: Decimal(str(v)) for k, v in request.category_amounts.items()}
        if request.category_amounts is not None
        else None
    )
    return compute_payout_decimal(
        claimed_amount=Decimal(str(request.claimed_amount)),
        deductible=Decimal(str(request.deductible)),
        coverage_cap=Decimal(str(request.coverage_cap)),
        depreciation_pct=Decimal(str(request.depreciation_pct)),
        excluded_items_total=Decimal(str(request.excluded_items_total)),
        currency_code=request.currency_code,
        voluntary_deductible=Decimal(str(request.voluntary_deductible)),
        sub_limits=sub_limits_dec,
        category_amounts=category_amounts_dec,
        zero_depreciation=request.zero_depreciation,
        copay_percent=Decimal(str(request.copay_percent)),
    )


async def record_provisional_settlement_impl(
    request: ProvisionalSettlementRequest,
    *,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> ProvisionalSettlementResponse:
    """Write an immutable append-only settlement audit record with (claim_id + step_id) idempotency."""
    scope_factory = session_scope_factory or _override_session_scope or worker_session_scope
    audit_id = uuid4()
    recorded_at = datetime.now(UTC)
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
    currency_code: str = "USD",
    voluntary_deductible: float = 0.0,
    sub_limits: dict[str, float] | None = None,
    category_amounts: dict[str, float] | None = None,
    zero_depreciation: bool = False,
    copay_percent: float = 0.0,
) -> dict[str, object]:
    """Compute exact eligible payout in pure Python with step-by-step line-item math."""
    try:
        request = DeterministicPayoutRequest(
            claimed_amount=claimed_amount,
            deductible=deductible,
            coverage_cap=coverage_cap,
            depreciation_pct=depreciation_pct,
            excluded_items_total=excluded_items_total,
            currency_code=currency_code,
            voluntary_deductible=voluntary_deductible,
            sub_limits=sub_limits,
            category_amounts=category_amounts,
            zero_depreciation=zero_depreciation,
            copay_percent=copay_percent,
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
