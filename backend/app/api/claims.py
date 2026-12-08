import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Response,
    UploadFile,
    status,
)
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agents.claim_graph import (
    ClaimGraphDependencies,
    create_claim_graph,
    open_postgres_checkpointer,
)
from app.core.auth import get_current_user, require_role
from app.core.config import Settings, get_settings
from app.core.database import get_db_session
from app.core.guardrails import (
    AsyncRedisGuardrailsProtocol,
    enforce_claim_rate_limit,
    get_idempotent_claim_response,
    get_redis_client,
    store_idempotent_claim_response,
)
from app.core.regional import get_region_profile, normalize_currency_code
from app.models.claim import Claim, EvidenceItem, OutboxEvent, SettlementAuditRecord
from app.schemas.agent import (
    AuditTrailEntry,
    EvidenceInvestigationReport,
    HumanReviewDecision,
    PolicyCitation,
)
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    AdjusterDecisionRequest,
    ArtifactType,
    AuditVerificationResponse,
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
    ReviewQueueItem,
    ReviewQueueResponse,
    StoredArtifactResult,
)
from app.schemas.enums import UserRole
from app.schemas.extraction import ContradictionReport, UnifiedClaimFacts
from app.schemas.mcp_tools import (
    DeterministicPayoutResponse,
    ProvisionalSettlementResponse,
)
from app.services.audit_pdf import build_claim_audit_packet_pdf
from app.services.decision_trace import (
    build_decision_trace,
    build_fraud_score_breakdown,
    verify_claim_audit_digest,
)
from app.services.storage import StorageService, get_storage_service
from app.workers.tasks import process_claim_packet

_build_decision_trace = build_decision_trace
_build_fraud_score_breakdown = build_fraud_score_breakdown

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/claims", tags=["claims"])


@asynccontextmanager
async def _default_hitl_graph_context() -> AsyncIterator[CompiledStateGraph]:
    """Open compiled claim graph backed by PostgreSQL AsyncPostgresSaver."""
    async with open_postgres_checkpointer() as checkpointer:
        yield create_claim_graph(
            dependencies=ClaimGraphDependencies(),
            checkpointer=checkpointer,
        )


async def get_hitl_graph() -> AsyncIterator[CompiledStateGraph]:
    """FastAPI dependency yielding a compiled LangGraph instance for HITL resume."""
    async with _default_hitl_graph_context() as graph:
        yield graph


async def _schedule_claim_processing(
    claim_id: UUID,
    *,
    background_tasks: BackgroundTasks,
    settings: Settings,
) -> str:
    """Run claim processing inline or publish it to Celery according to settings."""
    claim_id_str = str(claim_id)
    if settings.inline_background_worker:
        task_id = str(uuid4())
        background_tasks.add_task(process_claim_packet, claim_id_str)
        return task_id

    task_result = await asyncio.to_thread(process_claim_packet.delay, claim_id_str)
    return str(task_result.id)


def _resolve_claimant_id(user: UserPublic) -> str:
    """Return the canonical claimant identifier bound to a CLAIMANT user."""
    return (user.claimant_id or "").strip() or user.email


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ClaimStatusResponse,
)
async def create_claim(
    domain: Annotated[ClaimDomain, Form(...)],
    background_tasks: BackgroundTasks,
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageService, Depends(get_storage_service)],
    redis_client: Annotated[AsyncRedisGuardrailsProtocol, Depends(get_redis_client)],
    settings: Annotated[Settings, Depends(get_settings)],
    claimant_id: Annotated[str | None, Form()] = None,
    policy_start_date: Annotated[str | None, Form()] = None,
    currency_code: Annotated[str | None, Form()] = None,
    region_code: Annotated[str | None, Form()] = None,
    asset_identifier: Annotated[str | None, Form()] = None,
    damage_photo: Annotated[UploadFile | None, File()] = None,
    invoice_bill: Annotated[UploadFile | None, File()] = None,
    voice_note: Annotated[UploadFile | None, File()] = None,
    policy_pdf: Annotated[UploadFile | None, File()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ClaimStatusResponse:
    """Ingest a claim packet, persist artifacts, and schedule claim processing."""
    normalized_idem_key = (
        idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
    )
    if normalized_idem_key is not None:
        cached_response = await get_idempotent_claim_response(
            redis_client,
            user_id=current_user.id,
            idempotency_key=normalized_idem_key,
        )
        if cached_response is not None:
            return cached_response

    await enforce_claim_rate_limit(redis_client, user_id=current_user.id)

    upload_slots: list[tuple[ArtifactType, UploadFile | None]] = [
        (ArtifactType.DAMAGE_PHOTO, damage_photo),
        (ArtifactType.INVOICE_BILL, invoice_bill),
        (ArtifactType.VOICE_NOTE, voice_note),
        (ArtifactType.POLICY_PDF, policy_pdf),
    ]
    provided_uploads = [
        (artifact_type, upload)
        for artifact_type, upload in upload_slots
        if upload is not None
    ]
    if not provided_uploads:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one evidence artifact file must be uploaded.",
        )

    if current_user.role == UserRole.CLAIMANT:
        bound_claimant_id: str | None = _resolve_claimant_id(current_user)
    else:
        bound_claimant_id = claimant_id.strip() if claimant_id and claimant_id.strip() else None

    region_profile = get_region_profile(region_code)
    resolved_region = region_profile.region_code
    resolved_currency = normalize_currency_code(
        currency_code if currency_code and currency_code.strip() else region_profile.default_currency
    )
    normalized_asset_id = (
        asset_identifier.strip() if asset_identifier and asset_identifier.strip() else None
    )

    claim = Claim(
        domain=domain,
        status=ClaimStatus.PENDING,
        claimant_id=bound_claimant_id,
        policy_start_date=policy_start_date.strip() if policy_start_date else None,
        currency_code=resolved_currency,
        region_code=resolved_region,
        asset_identifier=normalized_asset_id,
    )
    session.add(claim)
    await session.flush()

    uploaded_objects: list[StoredArtifactResult] = []
    try:
        for artifact_type, upload in provided_uploads:
            payload = await upload.read()
            if not payload:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Uploaded {artifact_type.value} file cannot be empty.",
                )
            content_type = upload.content_type or "application/octet-stream"
            filename = upload.filename or f"{artifact_type.value.lower()}.bin"
            stored = await storage.upload_artifact(
                claim_id=claim.id,
                artifact_type=artifact_type,
                filename=filename,
                content_type=content_type,
                data=payload,
            )
            uploaded_objects.append(stored)
            session.add(
                EvidenceItem(
                    claim_id=claim.id,
                    artifact_type=stored.artifact_type,
                    original_filename=stored.original_filename,
                    content_type=stored.content_type,
                    size_bytes=stored.size_bytes,
                    bucket=stored.bucket,
                    object_key=stored.object_key,
                    sha256_checksum=stored.sha256_checksum,
                    perceptual_hash=stored.perceptual_hash,
                )
            )
    except ValueError as exc:
        await session.rollback()
        for stored in uploaded_objects:
            await storage.delete_object(stored.object_key)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except Exception:
        await session.rollback()
        for stored in uploaded_objects:
            await storage.delete_object(stored.object_key)
        raise

    session.add(
        OutboxEvent(
            claim_id=claim.id,
            event_type="CLAIM_INGESTED_SYNC",
            payload_json={
                "claim_id": str(claim.id),
                "domain": domain.value,
                "currency_code": resolved_currency,
                "region_code": resolved_region,
                "asset_identifier": normalized_asset_id,
            },
            status="PENDING",
        )
    )

    await session.commit()

    claim.task_id = await _schedule_claim_processing(
        claim.id,
        background_tasks=background_tasks,
        settings=settings,
    )
    await session.commit()

    persisted_claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim.id)
    )
    if persisted_claim is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Persisted claim could not be reloaded.",
        )
    response = _claim_to_status_response(persisted_claim)
    if normalized_idem_key is not None:
        await store_idempotent_claim_response(
            redis_client,
            user_id=current_user.id,
            idempotency_key=normalized_idem_key,
            response=response,
        )
    return response


def _parse_payout_breakdown(
    raw: Mapping[str, object] | DeterministicPayoutResponse | None,
) -> DeterministicPayoutResponse | None:
    """Validate payout_breakdown, defaulting missing numeric fields for partial payloads."""
    if raw is None:
        return None
    if isinstance(raw, DeterministicPayoutResponse):
        return raw

    normalized: dict[str, object] = dict(raw)
    approved_payout = normalized.get("approved_payout")
    if "claimed_amount" not in normalized or normalized["claimed_amount"] is None:
        normalized["claimed_amount"] = (
            approved_payout if approved_payout is not None else 0.0
        )

    for field_name in (
        "excluded_items_total",
        "eligible_after_exclusions",
        "depreciation_pct",
        "depreciation_amount",
        "after_depreciation",
        "deductible_applied",
        "after_deductible",
        "coverage_cap",
        "cap_reduction",
        "approved_payout",
    ):
        if field_name not in normalized or normalized[field_name] is None:
            normalized[field_name] = 0.0

    return DeterministicPayoutResponse.model_validate(normalized)


def _claim_to_status_response(claim: Claim) -> ClaimStatusResponse:
    """Serialize an ORM Claim into ClaimStatusResponse with normalized payout_breakdown."""
    return ClaimStatusResponse.model_validate(
        {
            "claim_id": claim.id,
            "domain": claim.domain,
            "status": claim.status,
            "task_id": claim.task_id,
            "claimant_id": claim.claimant_id,
            "policy_start_date": claim.policy_start_date,
            "currency_code": getattr(claim, "currency_code", None) or "USD",
            "region_code": getattr(claim, "region_code", None) or "US",
            "fx_snapshot": getattr(claim, "fx_snapshot", None),
            "asset_identifier": getattr(claim, "asset_identifier", None),
            "requested_evidence_notes": getattr(claim, "requested_evidence_notes", None),
            "version": int(getattr(claim, "version", 1) or 1),
            "artifacts": claim.artifacts,
            "unified_facts": claim.unified_facts,
            "contradiction_report": claim.contradiction_report,
            "fraud_score": claim.fraud_score,
            "payout_breakdown": _parse_payout_breakdown(claim.payout_breakdown),
            "investigation_report": claim.investigation_report,
            "decision_trace": _build_decision_trace(claim),
            "fraud_score_breakdown": _build_fraud_score_breakdown(claim),
            "created_at": claim.created_at,
            "updated_at": claim.updated_at,
        }
    )


def _claim_to_queue_item(claim: Claim) -> ReviewQueueItem:
    facts = (
        UnifiedClaimFacts.model_validate(claim.unified_facts)
        if claim.unified_facts is not None
        else None
    )
    contradiction_report = (
        ContradictionReport.model_validate(claim.contradiction_report)
        if claim.contradiction_report is not None
        else None
    )
    payout = _parse_payout_breakdown(claim.payout_breakdown)
    fraud_score = (
        claim.fraud_score
        if claim.fraud_score is not None
        else (contradiction_report.overall_severity_score if contradiction_report else 0.0)
    )
    return ReviewQueueItem(
        claim_id=claim.id,
        domain=claim.domain,
        status=claim.status,
        claimant_id=claim.claimant_id,
        currency_code=getattr(claim, "currency_code", None) or "USD",
        region_code=getattr(claim, "region_code", None) or "US",
        fx_snapshot=getattr(claim, "fx_snapshot", None),
        asset_identifier=getattr(claim, "asset_identifier", None),
        requested_evidence_notes=getattr(claim, "requested_evidence_notes", None),
        version=int(getattr(claim, "version", 1) or 1),
        artifacts=[],
        unified_facts=facts,
        contradictions=list(contradiction_report.contradictions) if contradiction_report else [],
        contradiction_report=contradiction_report,
        fraud_score=fraud_score,
        payout_breakdown=payout,
        created_at=claim.created_at,
        updated_at=claim.updated_at,
    )


@router.get(
    "",
    response_model=ReviewQueueResponse,
)
async def list_all_claims(
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReviewQueueResponse:
    """Return claims scoped by role: all claims for ADJUSTER, own claims for CLAIMANT."""
    stmt = select(Claim).order_by(Claim.updated_at.desc())
    if current_user.role == UserRole.CLAIMANT:
        stmt = (
            select(Claim)
            .where(Claim.claimant_id == _resolve_claimant_id(current_user))
            .order_by(Claim.updated_at.desc())
        )
    claims_iter = await session.scalars(stmt)
    items = [_claim_to_queue_item(claim) for claim in claims_iter]
    return ReviewQueueResponse(items=items, total=len(items))


@router.get(
    "/review-queue",
    response_model=ReviewQueueResponse,
)
async def get_review_queue(
    _current_user: Annotated[UserPublic, Depends(require_role(UserRole.ADJUSTER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ReviewQueueResponse:
    """Return all claims currently paused at AWAITING_HUMAN_REVIEW (ADJUSTER only)."""
    claims_iter = await session.scalars(
        select(Claim)
        .where(Claim.status == ClaimStatus.AWAITING_HUMAN_REVIEW)
        .order_by(Claim.updated_at.desc())
    )
    items = [_claim_to_queue_item(claim) for claim in claims_iter]
    return ReviewQueueResponse(items=items, total=len(items))


def _apply_direct_adjuster_review(
    claim: Claim,
    *,
    payload: AdjusterDecisionRequest,
    reviewer_email: str,
    session: AsyncSession,
) -> EvidenceInvestigationReport:
    """Apply an adjuster review directly in PostgreSQL when no LangGraph checkpoint exists."""
    now = datetime.now(UTC)
    payout_breakdown = _parse_payout_breakdown(claim.payout_breakdown)
    provisional_payout = (
        payout_breakdown.approved_payout if payout_breakdown is not None else 0.0
    )

    if payload.decision == "REJECTED":
        decision_status: Literal[
            "AUTO_APPROVED",
            "HUMAN_APPROVED",
            "HUMAN_OVERRIDDEN",
            "REJECTED",
            "NEEDS_ADDITIONAL_EVIDENCE",
        ] = "REJECTED"
        final_payout = 0.0
    elif payload.decision == "OVERRIDDEN":
        decision_status = "HUMAN_OVERRIDDEN"
        final_payout = (
            round(payload.adjusted_amount, 2)
            if payload.adjusted_amount is not None
            else provisional_payout
        )
    elif payload.decision == "NEEDS_ADDITIONAL_EVIDENCE":
        decision_status = "NEEDS_ADDITIONAL_EVIDENCE"
        final_payout = provisional_payout
    else:
        decision_status = "HUMAN_APPROVED"
        final_payout = provisional_payout

    contradiction_report = (
        ContradictionReport.model_validate(claim.contradiction_report)
        if claim.contradiction_report is not None
        else None
    )
    unified_facts = (
        UnifiedClaimFacts.model_validate(claim.unified_facts)
        if claim.unified_facts is not None
        else None
    )
    fraud_score = (
        float(claim.fraud_score)
        if claim.fraud_score is not None
        else (contradiction_report.overall_severity_score if contradiction_report else 0.0)
    )

    existing_report = (
        claim.investigation_report if isinstance(claim.investigation_report, Mapping) else {}
    )
    raw_retrieval_conf = existing_report.get("retrieval_confidence", 0.0)
    retrieval_confidence = (
        float(raw_retrieval_conf)
        if isinstance(raw_retrieval_conf, (int, float))
        else 0.0
    )
    retrieval_confidence = max(0.0, min(1.0, retrieval_confidence))

    policy_citations = [
        PolicyCitation(
            clause_id=hit.clause_id,
            policy_id=hit.policy_id,
            page_number=hit.page_number,
            section_title=hit.section_title,
            relevance_score=hit.relevance_score,
            is_exclusion=hit.is_exclusion,
            coverage_limit=hit.coverage_limit,
        )
        for hit in (unified_facts.policy_hits if unified_facts is not None else [])
    ]

    prior_trail: list[AuditTrailEntry] = []
    raw_trail = existing_report.get("audit_trail")
    if isinstance(raw_trail, list):
        for entry in raw_trail:
            try:
                prior_trail.append(AuditTrailEntry.model_validate(entry))
            except (ValidationError, ValueError, TypeError) as exc:
                logger.debug("Skipping malformed prior audit trail entry: %s", exc)
                continue

    audit_id = uuid4()
    clean_notes = payload.reviewer_notes.strip()
    audit_notes = (
        f"Decision={decision_status}; reviewer_id={reviewer_email}; "
        f"fraud_score={fraud_score:.2f}; notes={clean_notes}"
    )
    canonical_payload = (
        f"{claim.id}|{decision_status}|{final_payout:.2f}|"
        f"{reviewer_email}|{now.isoformat()}|{audit_notes}"
    )
    record_hash = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    settlement_audit = ProvisionalSettlementResponse(
        audit_id=audit_id,
        claim_id=claim.id,
        approved_amount=final_payout,
        status=decision_status,
        audit_notes=audit_notes,
        record_hash=record_hash,
        recorded_at=now,
        idempotent_replay=False,
    )
    new_trail_entry = AuditTrailEntry(
        node="direct_adjuster_review",
        action="record_provisional_settlement",
        timestamp=now,
        details={
            "decision_status": decision_status,
            "human_decision": payload.decision,
            "reviewer_id": reviewer_email,
            "notes": clean_notes,
            "approved_payout": f"{final_payout:.2f}",
            "audit_id": str(audit_id),
            "record_hash": record_hash,
        },
    )

    session.add(
        SettlementAuditRecord(
            id=audit_id,
            claim_id=claim.id,
            approved_amount=final_payout,
            status=decision_status,
            audit_notes=audit_notes,
            record_hash=record_hash,
        )
    )

    security_risk_flag = bool(
        (contradiction_report.security_risk_flag if contradiction_report else False)
        or existing_report.get("security_risk_flag", False)
        or existing_report.get("injection_detected", False)
    )
    security_flags = list(
        contradiction_report.security_flags
        if contradiction_report and contradiction_report.security_flags
        else (existing_report.get("security_flags") or [])
    )

    requested_notes = (
        (payload.requested_evidence_notes or payload.reviewer_notes).strip()
        if payload.decision == "NEEDS_ADDITIONAL_EVIDENCE"
        else None
    )

    return EvidenceInvestigationReport(
        claim_id=claim.id,
        domain=claim.domain,
        decision_status=decision_status,
        approved_payout=final_payout,
        fraud_score=fraud_score,
        retrieval_confidence=retrieval_confidence,
        requires_human_review=True,
        human_decision=payload.decision,
        requested_evidence_notes=requested_notes,
        currency_code=getattr(claim, "currency_code", None) or "USD",
        region_code=getattr(claim, "region_code", None) or "US",
        injection_detected=security_risk_flag,
        security_risk_flag=security_risk_flag,
        security_flags=security_flags,
        policy_citations=policy_citations,
        contradictions=(
            list(contradiction_report.contradictions) if contradiction_report else []
        ),
        payout_breakdown=payout_breakdown,
        settlement_audit=settlement_audit,
        audit_trail=[*prior_trail, new_trail_entry],
        summary=(
            f"Claim {claim.id} concluded with {decision_status} for "
            f"${final_payout:.2f} by {reviewer_email} (fraud_score={fraud_score:.2f})."
        ),
        generated_at=now,
    )


@router.post(
    "/{claim_id}/review",
    response_model=EvidenceInvestigationReport,
)
async def submit_adjuster_review(
    claim_id: UUID,
    payload: AdjusterDecisionRequest,
    current_user: Annotated[UserPublic, Depends(require_role(UserRole.ADJUSTER))],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    graph: Annotated[CompiledStateGraph, Depends(get_hitl_graph)],
) -> EvidenceInvestigationReport:
    """Resume a paused LangGraph claim investigation via Command(resume=...) or apply directly."""
    claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim_id)
    )
    if claim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim {claim_id} not found.",
        )
    if claim.status != ClaimStatus.AWAITING_HUMAN_REVIEW:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Claim {claim_id} is in status {claim.status.value}, not AWAITING_HUMAN_REVIEW.",
        )

    current_version = int(getattr(claim, "version", 1) or 1)
    if payload.expected_version is not None and payload.expected_version != current_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Claim was modified by another adjuster; refresh and retry",
        )

    report: EvidenceInvestigationReport | None = None
    if payload.decision == "NEEDS_ADDITIONAL_EVIDENCE":
        report = _apply_direct_adjuster_review(
            claim,
            payload=payload,
            reviewer_email=current_user.email,
            session=session,
        )
    else:
        config = {"configurable": {"thread_id": str(claim_id)}}
        snapshot = None
        can_resume_graph = False
        try:
            snapshot = await graph.aget_state(config)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "LangGraph aget_state failed for claim %s; falling back to direct DB review: %s",
                claim_id,
                exc,
            )
        else:
            snapshot_next = getattr(snapshot, "next", None) if snapshot is not None else None
            snapshot_values = getattr(snapshot, "values", None) if snapshot is not None else None
            if snapshot_next and snapshot_values:
                can_resume_graph = True
            else:
                logger.warning(
                    "LangGraph checkpoint missing or has empty next state for claim %s; "
                    "falling back to direct DB review.",
                    claim_id,
                )

        if can_resume_graph:
            resume_payload = HumanReviewDecision(
                decision=payload.decision,
                reviewer_id=payload.reviewer_id or current_user.email,
                notes=payload.reviewer_notes,
                override_amount=payload.adjusted_amount,
            ).model_dump(mode="json")

            try:
                result = await graph.ainvoke(
                    Command(resume=resume_payload),
                    config=config,
                )
                raw_report = result.get("final_report") if isinstance(result, Mapping) else None
                if raw_report is not None:
                    report = EvidenceInvestigationReport.model_validate(raw_report)
                else:
                    logger.warning(
                        "LangGraph resume returned no final_report for claim %s; "
                        "falling back to direct DB review.",
                        claim_id,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "LangGraph ainvoke(Command(resume=...)) failed for claim %s; "
                    "falling back to direct DB review: %s",
                    claim_id,
                    exc,
                )

        if report is None:
            report = _apply_direct_adjuster_review(
                claim,
                payload=payload,
                reviewer_email=current_user.email,
                session=session,
            )

    next_version = current_version + 1
    if payload.expected_version is not None and isinstance(session, AsyncSession):
        occ_result = await session.execute(
            update(Claim)
            .where(Claim.id == claim_id, Claim.version == payload.expected_version)
            .values(version=next_version)
        )
        if getattr(occ_result, "rowcount", 1) == 0:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Claim was modified by another adjuster; refresh and retry",
            )

    if payload.decision == "NEEDS_ADDITIONAL_EVIDENCE":
        claim.status = ClaimStatus.NEEDS_ADDITIONAL_EVIDENCE
        claim.requested_evidence_notes = (
            payload.requested_evidence_notes or payload.reviewer_notes
        ).strip()
    else:
        claim.status = ClaimStatus.COMPLETED
        claim.requested_evidence_notes = None
    claim.version = next_version
    claim.investigation_report = report.model_dump(mode="json")
    claim.fraud_score = report.fraud_score
    if report.payout_breakdown is not None:
        claim.payout_breakdown = report.payout_breakdown.model_dump(mode="json")
    await session.commit()

    return report


@router.post(
    "/{claim_id}/evidence",
    response_model=ClaimStatusResponse,
)
async def upload_supplemental_evidence(
    claim_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    storage: Annotated[StorageService, Depends(get_storage_service)],
    settings: Annotated[Settings, Depends(get_settings)],
    damage_photo: Annotated[UploadFile | None, File()] = None,
    invoice_bill: Annotated[UploadFile | None, File()] = None,
    voice_note: Annotated[UploadFile | None, File()] = None,
    policy_pdf: Annotated[UploadFile | None, File()] = None,
) -> ClaimStatusResponse:
    """Allow claimants to upload supplemental evidence when a claim needs additional evidence."""
    claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim_id)
    )
    if claim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim {claim_id} not found.",
        )
    if (
        current_user.role == UserRole.CLAIMANT
        and claim.claimant_id != _resolve_claimant_id(current_user)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to modify this claim.",
        )
    if claim.status != ClaimStatus.NEEDS_ADDITIONAL_EVIDENCE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Claim {claim_id} is in status {claim.status.value}; "
                "supplemental uploads are only permitted in NEEDS_ADDITIONAL_EVIDENCE."
            ),
        )

    upload_slots: list[tuple[ArtifactType, UploadFile | None]] = [
        (ArtifactType.DAMAGE_PHOTO, damage_photo),
        (ArtifactType.INVOICE_BILL, invoice_bill),
        (ArtifactType.VOICE_NOTE, voice_note),
        (ArtifactType.POLICY_PDF, policy_pdf),
    ]
    provided_uploads = [
        (artifact_type, upload)
        for artifact_type, upload in upload_slots
        if upload is not None
    ]
    if not provided_uploads:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one supplemental evidence artifact must be uploaded.",
        )

    uploaded_objects: list[StoredArtifactResult] = []
    try:
        for artifact_type, upload in provided_uploads:
            payload_bytes = await upload.read()
            if not payload_bytes:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Uploaded {artifact_type.value} file cannot be empty.",
                )
            content_type = upload.content_type or "application/octet-stream"
            filename = upload.filename or f"{artifact_type.value.lower()}.bin"
            stored = await storage.upload_artifact(
                claim_id=claim.id,
                artifact_type=artifact_type,
                filename=filename,
                content_type=content_type,
                data=payload_bytes,
            )
            uploaded_objects.append(stored)
            session.add(
                EvidenceItem(
                    claim_id=claim.id,
                    artifact_type=stored.artifact_type,
                    original_filename=stored.original_filename,
                    content_type=stored.content_type,
                    size_bytes=stored.size_bytes,
                    bucket=stored.bucket,
                    object_key=stored.object_key,
                    sha256_checksum=stored.sha256_checksum,
                    perceptual_hash=stored.perceptual_hash,
                )
            )
    except ValueError as exc:
        await session.rollback()
        for stored in uploaded_objects:
            await storage.delete_object(stored.object_key)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except Exception:
        await session.rollback()
        for stored in uploaded_objects:
            await storage.delete_object(stored.object_key)
        raise

    claim.status = ClaimStatus.PENDING
    claim.version = int(getattr(claim, "version", 1) or 1) + 1
    session.add(
        OutboxEvent(
            claim_id=claim.id,
            event_type="SUPPLEMENTAL_EVIDENCE_UPLOADED",
            payload_json={
                "claim_id": str(claim.id),
                "uploaded_count": len(uploaded_objects),
            },
            status="PENDING",
        )
    )
    await session.commit()

    claim.task_id = await _schedule_claim_processing(
        claim.id,
        background_tasks=background_tasks,
        settings=settings,
    )
    await session.commit()

    refreshed = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim.id)
    )
    return _claim_to_status_response(refreshed or claim)


@router.get(
    "/{claim_id}/audit-packet",
    responses={200: {"content": {"application/pdf": {}}}},
)
async def download_audit_packet(
    claim_id: UUID,
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Generate and stream a cryptographically hashed Settlement Audit Packet PDF."""
    claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim_id)
    )
    if claim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim {claim_id} not found.",
        )
    if (
        current_user.role == UserRole.CLAIMANT
        and claim.claimant_id != _resolve_claimant_id(current_user)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this claim audit packet.",
        )

    audit_records: list[SettlementAuditRecord] = []
    try:
        rows = await session.scalars(
            select(SettlementAuditRecord)
            .where(SettlementAuditRecord.claim_id == claim_id)
            .order_by(SettlementAuditRecord.created_at.asc())
        )
        audit_records = [r for r in rows if isinstance(r, SettlementAuditRecord)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load settlement audit records for claim %s: %s", claim_id, exc)
        audit_records = []

    packet = await asyncio.to_thread(
        build_claim_audit_packet_pdf,
        claim,
        audit_records=audit_records,
    )
    return Response(
        content=packet.pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{packet.filename}"',
            "X-Audit-Payload-SHA256": packet.sha256_hash,
        },
    )


@router.get(
    "/{claim_id}/verify-audit",
    response_model=AuditVerificationResponse,
)
async def verify_claim_audit(
    claim_id: UUID,
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuditVerificationResponse:
    """Recompute and verify the canonical SHA-256 audit digest for a persisted claim."""
    claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim_id)
    )
    if claim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim {claim_id} not found.",
        )
    if (
        current_user.role == UserRole.CLAIMANT
        and claim.claimant_id != _resolve_claimant_id(current_user)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to verify this claim audit.",
        )

    audit_records: list[SettlementAuditRecord] = []
    try:
        rows = await session.scalars(
            select(SettlementAuditRecord)
            .where(SettlementAuditRecord.claim_id == claim_id)
            .order_by(SettlementAuditRecord.created_at.asc())
        )
        audit_records = [r for r in rows if isinstance(r, SettlementAuditRecord)]
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to load settlement audit records during verify-audit for %s: %s",
            claim_id,
            exc,
        )
        audit_records = []

    return verify_claim_audit_digest(claim, audit_records=audit_records)


@router.get(
    "/{claim_id}",
    response_model=ClaimStatusResponse,
)
async def get_claim(
    claim_id: UUID,
    current_user: Annotated[UserPublic, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ClaimStatusResponse:
    """Retrieve claim status and uploaded evidence metadata by claim ID."""
    claim = await session.scalar(
        select(Claim)
        .options(selectinload(Claim.artifacts))
        .where(Claim.id == claim_id)
    )
    if claim is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim {claim_id} not found.",
        )
    if (
        current_user.role == UserRole.CLAIMANT
        and claim.claimant_id != _resolve_claimant_id(current_user)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this claim.",
        )
    return _claim_to_status_response(claim)
