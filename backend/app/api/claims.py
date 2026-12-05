import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    UploadFile,
    status,
)
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from sqlalchemy import select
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
from app.models.claim import Claim, EvidenceItem
from app.schemas.agent import EvidenceInvestigationReport, HumanReviewDecision
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    AdjusterDecisionRequest,
    ArtifactType,
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
    ReviewQueueItem,
    ReviewQueueResponse,
    StoredArtifactResult,
)
from app.schemas.enums import UserRole
from app.schemas.extraction import ContradictionReport, UnifiedClaimFacts
from app.schemas.mcp_tools import DeterministicPayoutResponse
from app.services.storage import StorageService, get_storage_service
from app.workers.tasks import process_claim_packet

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
    claimant_id: Annotated[str | None, Form()] = None,
    policy_start_date: Annotated[str | None, Form()] = None,
    damage_photo: Annotated[UploadFile | None, File()] = None,
    invoice_bill: Annotated[UploadFile | None, File()] = None,
    voice_note: Annotated[UploadFile | None, File()] = None,
    policy_pdf: Annotated[UploadFile | None, File()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    current_user: UserPublic = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    storage: StorageService = Depends(get_storage_service),
    redis_client: AsyncRedisGuardrailsProtocol = Depends(get_redis_client),
    settings: Settings = Depends(get_settings),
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

    claim = Claim(
        domain=domain,
        status=ClaimStatus.PENDING,
        claimant_id=bound_claimant_id,
        policy_start_date=policy_start_date.strip() if policy_start_date else None,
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
            "artifacts": claim.artifacts,
            "unified_facts": claim.unified_facts,
            "contradiction_report": claim.contradiction_report,
            "fraud_score": claim.fraud_score,
            "payout_breakdown": _parse_payout_breakdown(claim.payout_breakdown),
            "investigation_report": claim.investigation_report,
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
    current_user: UserPublic = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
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
    _current_user: UserPublic = Depends(require_role(UserRole.ADJUSTER)),
    session: AsyncSession = Depends(get_db_session),
) -> ReviewQueueResponse:
    """Return all claims currently paused at AWAITING_HUMAN_REVIEW (ADJUSTER only)."""
    claims_iter = await session.scalars(
        select(Claim)
        .where(Claim.status == ClaimStatus.AWAITING_HUMAN_REVIEW)
        .order_by(Claim.updated_at.desc())
    )
    items = [_claim_to_queue_item(claim) for claim in claims_iter]
    return ReviewQueueResponse(items=items, total=len(items))


@router.post(
    "/{claim_id}/review",
    response_model=EvidenceInvestigationReport,
)
async def submit_adjuster_review(
    claim_id: UUID,
    payload: AdjusterDecisionRequest,
    _current_user: UserPublic = Depends(require_role(UserRole.ADJUSTER)),
    session: AsyncSession = Depends(get_db_session),
    graph: CompiledStateGraph = Depends(get_hitl_graph),
) -> EvidenceInvestigationReport:
    """Resume a paused LangGraph claim investigation via Command(resume=...) and finalize."""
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

    resume_payload = HumanReviewDecision(
        decision=payload.decision,
        reviewer_id=payload.reviewer_id,
        notes=payload.reviewer_notes,
        override_amount=payload.adjusted_amount,
    ).model_dump(mode="json")

    result = await graph.ainvoke(
        Command(resume=resume_payload),
        config={"configurable": {"thread_id": str(claim_id)}},
    )
    raw_report = result.get("final_report")
    if raw_report is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="LangGraph resume did not produce a finalized EvidenceInvestigationReport.",
        )

    report = EvidenceInvestigationReport.model_validate(raw_report)
    claim.status = ClaimStatus.COMPLETED
    claim.investigation_report = report.model_dump(mode="json")
    claim.fraud_score = report.fraud_score
    if report.payout_breakdown is not None:
        claim.payout_breakdown = report.payout_breakdown.model_dump(mode="json")
    await session.commit()

    return report


@router.get(
    "/{claim_id}",
    response_model=ClaimStatusResponse,
)
async def get_claim(
    claim_id: UUID,
    current_user: UserPublic = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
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
