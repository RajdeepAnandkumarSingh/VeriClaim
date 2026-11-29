from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timezone
import re
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from neo4j import AsyncDriver
from neo4j.exceptions import Neo4jError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import worker_session_scope
from app.models.claim import Claim, SettlementAuditRecord
from app.schemas.claim import ClaimStatus
from app.schemas.mcp_tools import (
    DuplicateImageHashRequest,
    DuplicateImageHashResponse,
    ExifTimelineRequest,
    ExifTimelineResponse,
    McpToolError,
    VendorHistoryRequest,
    VendorHistoryResponse,
)
from app.services.evidence_graph import (
    CypherDriverProtocol,
    CypherTransactionProtocol,
    EvidenceGraphService,
    _normalize_phone,
)

LOOKUP_VENDOR_HISTORY_CYPHER = """
MATCH (c:Claim)-[:BILLED_BY]->(v:Vendor)
WHERE v.vendor_key = $lookup
   OR toUpper(coalesce(v.gst_or_tax_id, '')) = $lookup_upper
   OR v.phone = $norm_phone
   OR v.vendor_key = $norm_phone
OPTIONAL MATCH (c)-[:SUBMITTED_BY]->(cl:Claimant)
RETURN DISTINCT c.claim_id AS claim_id,
       c.status AS status,
       v.name AS vendor_name,
       cl.claimant_id AS claimant_id
"""

_EXIF_DATE_PREFIX = re.compile(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})")

mcp = MCPServer("vericlaim-claims-forensics")

_override_driver: CypherDriverProtocol | AsyncDriver | None = None
_override_session_scope: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None


def configure_forensics_dependencies(
    *,
    driver: CypherDriverProtocol | AsyncDriver | None = None,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> None:
    """Configure optional test/runtime overrides for Neo4j and PostgreSQL dependencies."""
    global _override_driver, _override_session_scope
    _override_driver = driver
    _override_session_scope = session_scope_factory


def _parse_date_flexible(raw: str | None) -> date | None:
    """Parse EXIF timestamps (YYYY:MM:DD HH:MM:SS) or ISO dates (YYYY-MM-DD)."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    prefix = _EXIF_DATE_PREFIX.match(text)
    if prefix:
        try:
            return date(int(prefix.group(1)), int(prefix.group(2)), int(prefix.group(3)))
        except ValueError:
            return None

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


async def check_duplicate_image_hash_impl(
    request: DuplicateImageHashRequest,
    *,
    driver: CypherDriverProtocol | AsyncDriver | None = None,
) -> DuplicateImageHashResponse:
    """Query Neo4j for prior claims whose image perceptual hash has Hamming distance <= 5."""
    active_driver = driver or _override_driver
    service = EvidenceGraphService(driver=active_driver)
    try:
        matches = await service.detect_duplicate_damage_photos(
            claim_id=request.exclude_claim_id,
            current_phashes=[request.phash],
            max_hamming_distance=5,
        )
    finally:
        if active_driver is None:
            await service.close()

    return DuplicateImageHashResponse(
        phash=request.phash.strip().lower(),
        exclude_claim_id=request.exclude_claim_id,
        max_hamming_distance=5,
        is_duplicate_found=len(matches) > 0,
        match_count=len(matches),
        matches=matches,
    )


async def lookup_vendor_history_impl(
    request: VendorHistoryRequest,
    *,
    driver: CypherDriverProtocol | AsyncDriver | None = None,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
) -> VendorHistoryResponse:
    """Query Neo4j + PostgreSQL for vendor claim history, rejection rate, and linked claimants."""
    raw_query = request.vendor_id_or_phone.strip()
    norm_phone = _normalize_phone(raw_query) or raw_query
    lookup_upper = raw_query.upper()

    active_driver = driver or _override_driver
    service = EvidenceGraphService(driver=active_driver)
    neo4j_rows: list[dict[str, object]] = []

    try:
        async def _read_tx(tx: CypherTransactionProtocol) -> list[dict[str, object]]:
            result = await tx.run(
                LOOKUP_VENDOR_HISTORY_CYPHER,
                {
                    "lookup": raw_query,
                    "lookup_upper": lookup_upper,
                    "norm_phone": norm_phone,
                },
            )
            data_fn = getattr(result, "data", None)
            if callable(data_fn):
                rows = await data_fn()
                return [dict(row) for row in rows]
            return []

        async with service._driver.session() as neo_session:
            neo4j_rows = await neo_session.execute_read(_read_tx)  # type: ignore[assignment]
    finally:
        if active_driver is None:
            await service.close()

    linked_claim_ids: list[str] = []
    linked_claimants: list[str] = []
    vendor_names: list[str] = []
    neo4j_flagged_ids: set[str] = set()

    for row in neo4j_rows:
        cid = str(row.get("claim_id", "")).strip()
        if cid and cid not in linked_claim_ids:
            linked_claim_ids.append(cid)
        status_val = str(row.get("status", "")).strip().upper()
        if status_val in {"REJECTED", "FAILED", "DENIED"} and cid:
            neo4j_flagged_ids.add(cid)

        v_name = row.get("vendor_name")
        if v_name and str(v_name).strip() and str(v_name).strip() not in vendor_names:
            vendor_names.append(str(v_name).strip())

        claimant = row.get("claimant_id")
        if claimant and str(claimant).strip() and str(claimant).strip() not in linked_claimants:
            linked_claimants.append(str(claimant).strip())

    claim_uuids: list[UUID] = []
    for cid in linked_claim_ids:
        try:
            claim_uuids.append(UUID(cid))
        except ValueError:
            continue

    pg_rejected_ids: set[str] = set()
    scope_factory = session_scope_factory or _override_session_scope or worker_session_scope
    async with scope_factory() as db_session:
        if claim_uuids:
            claims_result = await db_session.scalars(
                select(Claim).where(Claim.id.in_(claim_uuids))
            )
            for claim in claims_result:
                cid_str = str(claim.id)
                if claim.claimant_id and claim.claimant_id not in linked_claimants:
                    linked_claimants.append(claim.claimant_id)
                if claim.status == ClaimStatus.FAILED:
                    pg_rejected_ids.add(cid_str)
                if isinstance(claim.contradiction_report, dict) and claim.contradiction_report.get("is_flagged"):
                    pg_rejected_ids.add(cid_str)

            audit_result = await db_session.scalars(
                select(SettlementAuditRecord).where(
                    SettlementAuditRecord.claim_id.in_(claim_uuids)
                )
            )
            for audit in audit_result:
                if audit.status.strip().upper() in {"REJECTED", "DENIED", "FRAUD_REJECTED"}:
                    pg_rejected_ids.add(str(audit.claim_id))

    rejected_ids = neo4j_flagged_ids | pg_rejected_ids
    total_claims = len(linked_claim_ids)
    rejected_count = len(rejected_ids)
    rejection_rate = round(rejected_count / total_claims, 4) if total_claims > 0 else 0.0
    is_suspicious = (total_claims >= 2 and rejection_rate >= 0.5) or rejected_count >= 2

    return VendorHistoryResponse(
        query=raw_query,
        vendor_names=vendor_names,
        historical_claim_count=total_claims,
        rejected_or_flagged_count=rejected_count,
        rejection_rate=rejection_rate,
        linked_claim_ids=linked_claim_ids,
        linked_claimants=linked_claimants,
        is_suspicious=is_suspicious,
    )


def verify_exif_timeline_impl(
    request: ExifTimelineRequest,
    *,
    reference_today: date | None = None,
) -> ExifTimelineResponse:
    """Validate chronological consistency across EXIF capture time, incident date, and policy start."""
    today = reference_today or datetime.now(timezone.utc).date()
    incident_dt = _parse_date_flexible(request.incident_date)
    policy_start_dt = _parse_date_flexible(request.policy_start)

    if incident_dt is None:
        raise ValueError(f"Invalid incident_date format: {request.incident_date}")
    if policy_start_dt is None:
        raise ValueError(f"Invalid policy_start format: {request.policy_start}")

    flags: list[str] = []
    is_stripped = False
    is_post_dated = False
    exif_dt: date | None = None

    if request.exif_timestamp is None or not request.exif_timestamp.strip():
        is_stripped = True
        flags.append("EXIF_TIMESTAMP_STRIPPED")
    else:
        exif_dt = _parse_date_flexible(request.exif_timestamp)
        if exif_dt is None:
            is_stripped = True
            flags.append("EXIF_TIMESTAMP_UNPARSEABLE")
        else:
            if exif_dt > today:
                is_post_dated = True
                flags.append("EXIF_POST_DATED_FUTURE_TIMESTAMP")
            if exif_dt < policy_start_dt:
                flags.append("EXIF_BEFORE_POLICY_START")
            if exif_dt < incident_dt:
                flags.append("EXIF_BEFORE_INCIDENT_DATE")

    if incident_dt < policy_start_dt:
        flags.append("INCIDENT_BEFORE_POLICY_START")

    is_consistent = len(flags) == 0
    summary = (
        "EXIF metadata and claim timeline are chronologically consistent."
        if is_consistent
        else f"Timeline/EXIF anomalies detected: {', '.join(flags)}"
    )

    return ExifTimelineResponse(
        is_consistent=is_consistent,
        is_stripped=is_stripped,
        is_post_dated=is_post_dated,
        exif_date=exif_dt.isoformat() if exif_dt is not None else None,
        incident_date=incident_dt.isoformat(),
        policy_start=policy_start_dt.isoformat(),
        flags=flags,
        summary=summary,
    )


@mcp.tool()
async def check_duplicate_image_hash(phash: str, exclude_claim_id: str) -> dict[str, object]:
    """Query Neo4j for prior claims with perceptual hash Hamming distance <= 5."""
    try:
        request = DuplicateImageHashRequest(phash=phash, exclude_claim_id=exclude_claim_id)
    except ValidationError as exc:
        return McpToolError(
            error_code="ERR_MISSING_ARTIFACT",
            message="Missing or invalid image perceptual hash or claim_id.",
            details={"error": str(exc)},
        ).model_dump(mode="json")
    try:
        response = await check_duplicate_image_hash_impl(request)
        return response.model_dump(mode="json")
    except (Neo4jError, OSError) as exc:
        return McpToolError(
            error_code="ERR_GRAPH_UNAVAILABLE",
            message="Neo4j evidence graph is unavailable for duplicate hash lookup.",
            details={"error": str(exc)},
        ).model_dump(mode="json")


@mcp.tool()
async def lookup_vendor_history(vendor_id_or_phone: str) -> dict[str, object]:
    """Query Neo4j and PostgreSQL for vendor claim count, rejection rate, and linked claimants."""
    try:
        request = VendorHistoryRequest(vendor_id_or_phone=vendor_id_or_phone)
    except ValidationError as exc:
        return McpToolError(
            error_code="ERR_MISSING_ARTIFACT",
            message="Missing or invalid vendor identifier.",
            details={"error": str(exc)},
        ).model_dump(mode="json")
    try:
        response = await lookup_vendor_history_impl(request)
        return response.model_dump(mode="json")
    except (Neo4jError, OSError) as exc:
        return McpToolError(
            error_code="ERR_GRAPH_UNAVAILABLE",
            message="Neo4j evidence graph is unavailable for vendor history lookup.",
            details={"error": str(exc)},
        ).model_dump(mode="json")


@mcp.tool()
def verify_exif_timeline(
    exif_timestamp: str | None,
    incident_date: str,
    policy_start: str,
) -> dict[str, object]:
    """Validate EXIF capture timestamp against incident date and policy start date."""
    try:
        request = ExifTimelineRequest(
            exif_timestamp=exif_timestamp,
            incident_date=incident_date,
            policy_start=policy_start,
        )
        response = verify_exif_timeline_impl(request)
        return response.model_dump(mode="json")
    except (ValidationError, ValueError) as exc:
        return McpToolError(
            error_code="ERR_MISSING_ARTIFACT",
            message="Invalid or missing timeline/EXIF date input.",
            details={"error": str(exc)},
        ).model_dump(mode="json")


if __name__ == "__main__":
    mcp.run()
