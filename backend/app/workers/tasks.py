import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from functools import partial
from typing import TypeVar
from uuid import UUID

from celery import Celery
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.agents.claim_graph import (
    ClaimGraphDependencies,
    create_claim_graph,
    open_postgres_checkpointer,
)
from app.core.config import get_settings
from app.core.database import worker_session_scope
from app.core.regional import FXConversionSnapshot
from app.core.telemetry import record_pipeline_latency
from app.mcp_servers.claims_forensics_server import (
    check_duplicate_image_hash_impl,
    lookup_vendor_history_impl,
    verify_exif_timeline,
)
from app.mcp_servers.payout_ledger_server import (
    calculate_deterministic_payout,
    record_provisional_settlement_impl,
)
from app.models.claim import Claim, EvidenceItem, OutboxEvent
from app.schemas.agent import ClaimInvestigationState, EvidenceInvestigationReport
from app.schemas.claim import ArtifactType, ClaimProcessingResult, ClaimStatus
from app.schemas.extraction import (
    ContradictionFinding,
    ContradictionReport,
    ContradictionType,
    DamageAssessment,
    GraphFraudReport,
    InvoiceExtraction,
    PolicyClauseHit,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.schemas.mcp_tools import (
    DeterministicPayoutResponse,
    DuplicateImageHashRequest,
    ProvisionalSettlementRequest,
    VendorHistoryRequest,
)
from app.services.contradiction_engine import ContradictionEngine
from app.services.evidence_graph import EvidenceGraphService
from app.services.extractors.audio_extractor import AudioExtractor
from app.services.extractors.document_extractor import DocumentExtractor
from app.services.extractors.vision_extractor import VisionExtractor
from app.services.policy_rag import PolicyRagService
from app.services.storage import StorageService

_settings = get_settings()

_POLICY_START_DATE_PATTERN = re.compile(
    r"(?:Policy\s*Start\s*Date|Effective\s*Date|Inception\s*Date)\s*[:#-]?\s*"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}[/-][0-9]{1,2}[/-][0-9]{2,4})",
    re.IGNORECASE,
)

celery_app = Celery(
    "vericlaim",
    broker=_settings.celery_broker_url,
    backend=_settings.celery_result_backend,
)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
)


_T = TypeVar("_T")
_TRANSIENT_GEMINI_ERRORS: tuple[str, ...] = (
    "503",
    "429",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
)


async def _with_retry(
    coro_fn: Callable[[], Awaitable[_T]],
    attempts: int = 3,
    base_delay: float = 2.0,
) -> _T:
    """Retry an async operation with exponential backoff on transient Gemini API errors."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1.")
    for attempt in range(attempts):
        try:
            return await coro_fn()
        except Exception as exc:
            err_str = str(exc)
            is_transient = any(token in err_str for token in _TRANSIENT_GEMINI_ERRORS)
            if not is_transient or attempt >= attempts - 1:
                raise
            delay = base_delay * (2**attempt)
            print(
                f"Transient Gemini API error (attempt {attempt + 1}/{attempts}); "
                f"retrying in {delay:.1f}s: {exc!r}",
                flush=True,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("Retry loop exited unexpectedly.")


def _extract_policy_start_date(raw_text: str) -> str | None:
    """Extract normalized YYYY-MM-DD policy start/effective date from policy text."""
    match = _POLICY_START_DATE_PATTERN.search(raw_text)
    if not match:
        return None
    candidate = match.group(1).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return candidate


def _build_policy_query(
    *,
    damage_assessment: DamageAssessment | None,
    invoice_extraction: InvoiceExtraction | None,
    voice_transcript: VoiceTranscript | None,
) -> str:
    """Compose a hybrid RAG query from extracted multimodal claim facts."""
    terms: list[str] = []
    if damage_assessment is not None:
        terms.extend(damage_assessment.damaged_parts)
        if damage_assessment.incident_type:
            terms.append(damage_assessment.incident_type)
    if invoice_extraction is not None:
        terms.extend(item.description for item in invoice_extraction.line_items)
    if voice_transcript is not None:
        terms.extend(voice_transcript.claimed_damaged_parts)
        if voice_transcript.incident_summary:
            terms.append(voice_transcript.incident_summary)

    query = " ".join(part.strip() for part in terms if part and part.strip()).strip()
    return query or "coverage limits deductible exclusions"


@asynccontextmanager
async def _resolve_worker_checkpointer(
    *,
    provided_checkpointer: BaseCheckpointSaver | None,
    strict_mode: bool,
    warnings: list[str],
) -> AsyncIterator[BaseCheckpointSaver]:
    """Yield injected checkpointer, or AsyncPostgresSaver with MemorySaver fallback if non-strict."""
    if provided_checkpointer is not None:
        yield provided_checkpointer
        return

    try:
        async with open_postgres_checkpointer() as pg_saver:
            yield pg_saver
            return
    except Exception as exc:
        if strict_mode:
            raise
        warnings.append(f"Postgres checkpointer unavailable, using MemorySaver: {exc}")
        yield MemorySaver()


def _build_worker_graph_dependencies(
    *,
    policy_rag: PolicyRagService,
    detector: ContradictionEngine,
    evidence_graph: EvidenceGraphService,
    scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    neo4j_available: bool,
    strict_mode: bool,
    warnings: list[str],
) -> ClaimGraphDependencies:
    """Wire LangGraph dependencies to worker services and MCP implementations."""

    async def _check_dup_tool(phash: str, exclude_claim_id: str) -> dict[str, object]:
        if not neo4j_available:
            return {
                "phash": phash,
                "exclude_claim_id": exclude_claim_id,
                "max_hamming_distance": 5,
                "is_duplicate_found": False,
                "match_count": 0,
                "matches": [],
            }
        try:
            resp = await check_duplicate_image_hash_impl(
                DuplicateImageHashRequest(phash=phash, exclude_claim_id=exclude_claim_id),
                driver=evidence_graph._driver,
            )
            return resp.model_dump(mode="json")
        except Exception as exc:
            if strict_mode:
                raise
            warnings.append(f"MCP check_duplicate_image_hash degraded: {exc}")
            return {
                "phash": phash,
                "exclude_claim_id": exclude_claim_id,
                "max_hamming_distance": 5,
                "is_duplicate_found": False,
                "match_count": 0,
                "matches": [],
            }

    async def _lookup_vendor_tool(vendor_id_or_phone: str) -> dict[str, object]:
        if not neo4j_available:
            return {
                "query": vendor_id_or_phone,
                "vendor_names": [],
                "historical_claim_count": 0,
                "rejected_or_flagged_count": 0,
                "rejection_rate": 0.0,
                "linked_claim_ids": [],
                "linked_claimants": [],
                "is_suspicious": False,
            }
        try:
            resp = await lookup_vendor_history_impl(
                VendorHistoryRequest(vendor_id_or_phone=vendor_id_or_phone),
                driver=evidence_graph._driver,
                session_scope_factory=scope_factory,
            )
            return resp.model_dump(mode="json")
        except Exception as exc:
            if strict_mode:
                raise
            warnings.append(f"MCP lookup_vendor_history degraded: {exc}")
            return {
                "query": vendor_id_or_phone,
                "vendor_names": [],
                "historical_claim_count": 0,
                "rejected_or_flagged_count": 0,
                "rejection_rate": 0.0,
                "linked_claim_ids": [],
                "linked_claimants": [],
                "is_suspicious": False,
            }

    async def _record_settlement_tool(
        claim_id: str,
        approved_amount: float,
        status: str,
        audit_notes: str,
    ) -> dict[str, object]:
        resp = await record_provisional_settlement_impl(
            ProvisionalSettlementRequest(
                claim_id=claim_id,  # type: ignore[arg-type]
                approved_amount=approved_amount,
                status=status,
                audit_notes=audit_notes,
            ),
            session_scope_factory=scope_factory,
        )
        return resp.model_dump(mode="json")

    return ClaimGraphDependencies(
        policy_retriever=policy_rag,
        contradiction_engine=detector,
        check_duplicate_image_hash_tool=_check_dup_tool,
        lookup_vendor_history_tool=_lookup_vendor_tool,
        verify_exif_timeline_tool=verify_exif_timeline,
        calculate_deterministic_payout_tool=calculate_deterministic_payout,
        record_provisional_settlement_tool=_record_settlement_tool,
    )


async def record_outbox_event(
    session: AsyncSession,
    *,
    claim_id: UUID,
    event_type: str,
    payload_json: dict[str, object],
    status: str = "PENDING",
    retry_count: int = 0,
    last_error: str | None = None,
) -> OutboxEvent:
    """Append a transactional outbox event inside the active database session."""
    event = OutboxEvent(
        claim_id=claim_id,
        event_type=event_type,
        payload_json=payload_json,
        status=status,
        retry_count=retry_count,
        last_error=last_error,
    )
    session.add(event)
    return event


async def route_poison_pill_to_manual_triage(
    session: AsyncSession,
    *,
    claim: Claim,
    previous_status: ClaimStatus,
    transitions: list[ClaimStatus],
    reason: str,
    retry_count: int,
) -> ClaimProcessingResult:
    """Move a poison-pill claim into FAILED_MANUAL_TRIAGE and record dead-letter outbox event."""
    claim.status = ClaimStatus.FAILED_MANUAL_TRIAGE
    claim.version = int(getattr(claim, "version", 1) or 1) + 1
    transitions.append(ClaimStatus.FAILED_MANUAL_TRIAGE)
    await record_outbox_event(
        session,
        claim_id=claim.id,
        event_type="POISON_PILL_EXTRACTION",
        payload_json={
            "claim_id": str(claim.id),
            "domain": claim.domain.value,
            "reason": reason[:500],
        },
        status="DEAD_LETTER",
        retry_count=retry_count,
        last_error=reason[:1000],
    )
    await session.commit()
    return ClaimProcessingResult(
        claim_id=claim.id,
        previous_status=previous_status,
        status=ClaimStatus.FAILED_MANUAL_TRIAGE,
        transitions=transitions,
        requires_human_review=True,
        warnings=[reason],
    )


async def execute_claim_packet_pipeline(
    claim_id: str,
    *,
    session_scope_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
    storage_service: StorageService | None = None,
    vision_extractor: VisionExtractor | None = None,
    document_extractor: DocumentExtractor | None = None,
    audio_extractor: AudioExtractor | None = None,
    policy_rag_service: PolicyRagService | None = None,
    evidence_graph_service: EvidenceGraphService | None = None,
    contradiction_engine: ContradictionEngine | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    graph_dependencies: ClaimGraphDependencies | None = None,
    strict_mode: bool = False,
) -> ClaimProcessingResult:
    """Run extraction, policy RAG, Neo4j graph, contradiction check, and LangGraph workflow."""
    claim_uuid = UUID(claim_id)
    pipeline_started = time.perf_counter()
    transitions: list[ClaimStatus] = []
    warnings: list[str] = []

    scope_factory = session_scope_factory or worker_session_scope
    storage = storage_service or StorageService()
    vision = vision_extractor or VisionExtractor()
    docs = document_extractor or DocumentExtractor()
    audio = audio_extractor or AudioExtractor()
    owns_policy_rag = policy_rag_service is None
    policy_rag = policy_rag_service or PolicyRagService()
    owns_graph = evidence_graph_service is None
    evidence_graph = evidence_graph_service or EvidenceGraphService()
    detector = contradiction_engine or ContradictionEngine()

    try:
        async with scope_factory() as session:
            claim = await session.scalar(
                select(Claim)
                .options(selectinload(Claim.artifacts))
                .where(Claim.id == claim_uuid)
            )
            if claim is None:
                raise ValueError(f"Claim {claim_id} was not found.")

            previous_status = claim.status
            transitions.append(previous_status)

            claim.status = ClaimStatus.EXTRACTING
            await session.commit()
            transitions.append(ClaimStatus.EXTRACTING)

            artifacts_by_type: dict[ArtifactType, list[EvidenceItem]] = {}
            for artifact in claim.artifacts:
                artifacts_by_type.setdefault(artifact.artifact_type, []).append(artifact)

            damage_assessment: DamageAssessment | None = None
            invoice_extraction: InvoiceExtraction | None = None
            voice_transcript: VoiceTranscript | None = None
            policy_hits: list[PolicyClauseHit] = []
            resolved_policy_start_date = claim.policy_start_date
            resolved_policy_id = ""
            image_artifacts_meta: list[tuple[str | None, str | None, str]] = []

            # 1. DAMAGE_PHOTO extraction
            for photo_item in artifacts_by_type.get(ArtifactType.DAMAGE_PHOTO, []):
                image_artifacts_meta.append(
                    (photo_item.perceptual_hash, photo_item.sha256_checksum, photo_item.object_key)
                )
                if damage_assessment is not None:
                    continue
                try:
                    photo_bytes = await storage.get_object_bytes(photo_item.object_key)
                    damage_assessment = await _with_retry(
                        partial(
                            vision.extract,
                            photo_bytes,
                            filename=photo_item.original_filename,
                            content_type=photo_item.content_type,
                        )
                    )
                except Exception as exc:
                    if strict_mode:
                        raise
                    warnings.append(f"DAMAGE_PHOTO extraction failed: {exc}")
                    print(f"EXTRACTION ERROR: {exc!r}", flush=True)

            # 2. INVOICE_BILL extraction
            for invoice_item in artifacts_by_type.get(ArtifactType.INVOICE_BILL, []):
                try:
                    invoice_bytes = await storage.get_object_bytes(invoice_item.object_key)
                    invoice_extraction = await _with_retry(
                        partial(docs.extract_invoice, invoice_bytes)
                    )
                    break
                except Exception as exc:
                    if strict_mode:
                        raise
                    warnings.append(f"INVOICE_BILL extraction failed: {exc}")
                    print(f"EXTRACTION ERROR: {exc!r}", flush=True)

            # 3. VOICE_NOTE transcription & claim extraction
            for voice_item in artifacts_by_type.get(ArtifactType.VOICE_NOTE, []):
                try:
                    voice_bytes = await storage.get_object_bytes(voice_item.object_key)
                    voice_transcript = await _with_retry(
                        partial(
                            audio.extract,
                            voice_bytes,
                            filename=voice_item.original_filename,
                        )
                    )
                    break
                except Exception as exc:
                    if strict_mode:
                        raise
                    warnings.append(f"VOICE_NOTE extraction failed: {exc}")
                    print(f"EXTRACTION ERROR: {exc!r}", flush=True)

            # 4. POLICY_PDF parsing, Policy Hybrid RAG indexing, and clause retrieval
            qdrant_sync_error: str | None = None
            for policy_item in artifacts_by_type.get(ArtifactType.POLICY_PDF, []):
                try:
                    policy_bytes = await storage.get_object_bytes(policy_item.object_key)
                    policy_doc = await docs.extract_policy(policy_bytes)
                    if resolved_policy_start_date is None and policy_doc.raw_text:
                        resolved_policy_start_date = _extract_policy_start_date(policy_doc.raw_text)
                        if resolved_policy_start_date:
                            claim.policy_start_date = resolved_policy_start_date

                    resolved_policy_id = policy_doc.policy_number or f"policy-{claim_uuid}"
                    try:
                        await policy_rag.index_policy(resolved_policy_id, policy_bytes)
                        query = _build_policy_query(
                            damage_assessment=damage_assessment,
                            invoice_extraction=invoice_extraction,
                            voice_transcript=voice_transcript,
                        )
                        policy_hits = await policy_rag.retrieve_policy_clauses(
                            resolved_policy_id,
                            query,
                            top_k=5,
                        )
                    except Exception as rag_exc:
                        if strict_mode:
                            raise
                        qdrant_sync_error = str(rag_exc)
                        warnings.append(f"Policy RAG indexing/retrieval degraded: {rag_exc}")
                        policy_hits = policy_doc.clauses[:5]
                    break
                except Exception as exc:
                    if strict_mode:
                        raise
                    warnings.append(f"POLICY_PDF extraction failed: {exc}")

            raw_fx = getattr(claim, "fx_snapshot", None)
            parsed_fx = FXConversionSnapshot.model_validate(raw_fx) if raw_fx else None
            claim_currency = getattr(claim, "currency_code", None) or "USD"
            claim_region = getattr(claim, "region_code", None) or "US"
            claim_asset_id = getattr(claim, "asset_identifier", None)

            if (
                len(claim.artifacts) > 0
                and damage_assessment is None
                and invoice_extraction is None
                and voice_transcript is None
                and not policy_hits
            ):
                return await route_poison_pill_to_manual_triage(
                    session,
                    claim=claim,
                    previous_status=previous_status,
                    transitions=transitions,
                    reason="; ".join(warnings) or "All artifact extractions failed after max retries.",
                    retry_count=3,
                )

            unified_facts = UnifiedClaimFacts(
                claim_id=claim_uuid,
                damage_assessment=damage_assessment,
                invoice_extraction=invoice_extraction,
                voice_transcript=voice_transcript,
                policy_hits=policy_hits,
                currency_code=claim_currency,
                region_code=claim_region,
                fx_snapshot=parsed_fx,
                asset_identifier=claim_asset_id,
            )

            # 5. Neo4j Universal Evidence Graph ingestion & cross-claim fraud queries
            graph_fraud_report: GraphFraudReport | None = None
            neo4j_available = True
            neo4j_sync_error: str | None = None
            try:
                graph_fraud_report = await evidence_graph.ingest_and_analyze(
                    claim_id=str(claim_uuid),
                    domain=claim.domain.value,
                    status=ClaimStatus.EXTRACTED.value,
                    facts=unified_facts,
                    claimant_id=claim.claimant_id,
                    asset_identifier=claim_asset_id,
                    image_artifacts=image_artifacts_meta,
                )
            except Exception as exc:
                if strict_mode:
                    raise
                neo4j_available = False
                neo4j_sync_error = str(exc)
                warnings.append(f"Neo4j evidence graph analysis skipped: {exc}")

            await record_outbox_event(
                session,
                claim_id=claim_uuid,
                event_type="CLAIM_GRAPH_AND_RAG_SYNC",
                payload_json={
                    "claim_id": str(claim_uuid),
                    "policy_id": resolved_policy_id,
                    "neo4j_synced": neo4j_available,
                    "qdrant_synced": qdrant_sync_error is None,
                },
                status="COMPLETED" if (neo4j_available and qdrant_sync_error is None) else "PENDING",
                retry_count=0 if (neo4j_available and qdrant_sync_error is None) else 1,
                last_error=neo4j_sync_error or qdrant_sync_error,
            )

            # 6. Cross-Modal Contradiction Detection
            contradiction_report: ContradictionReport = detector.evaluate(
                claim_id=claim_uuid,
                damage_assessment=damage_assessment,
                invoice_extraction=invoice_extraction,
                voice_transcript=voice_transcript,
                policy_start_date=resolved_policy_start_date,
                claim_created_at=claim.created_at,
                graph_fraud_report=graph_fraud_report,
            )

            # 7. Persist UnifiedClaimFacts + baseline ContradictionReport & EXTRACTED state
            claim.unified_facts = unified_facts.model_dump(mode="json")
            claim.contradiction_report = contradiction_report.model_dump(mode="json")
            claim.status = ClaimStatus.EXTRACTED
            await session.commit()
            transitions.append(ClaimStatus.EXTRACTED)

            # 8. Invoke cyclic LangGraph investigation workflow with thread_id = str(claim_uuid)
            primary_photo_phash = next(
                (phash for phash, _sha, _key in image_artifacts_meta if phash),
                None,
            )
            primary_exif_timestamp = (
                damage_assessment.exif_report.datetime_original
                if damage_assessment is not None and damage_assessment.exif_report is not None
                else None
            )

            deps = graph_dependencies or _build_worker_graph_dependencies(
                policy_rag=policy_rag,
                detector=detector,
                evidence_graph=evidence_graph,
                scope_factory=scope_factory,
                neo4j_available=neo4j_available,
                strict_mode=strict_mode,
                warnings=warnings,
            )

            initial_state = ClaimInvestigationState(
                claim_id=str(claim_uuid),
                domain=claim.domain.value,
                policy_id=resolved_policy_id,
                policy_start_date=resolved_policy_start_date,
                claim_created_at=claim.created_at,
                currency_code=claim_currency,
                region_code=claim_region,
                asset_identifier=claim_asset_id,
                unified_facts=unified_facts,
                contradictions=list(contradiction_report.contradictions),
                policy_hits=policy_hits,
                photo_phash=primary_photo_phash,
                exif_timestamp=primary_exif_timestamp,
            )

            async with _resolve_worker_checkpointer(
                provided_checkpointer=checkpointer,
                strict_mode=strict_mode,
                warnings=warnings,
            ) as active_checkpointer:
                compiled_graph = create_claim_graph(
                    dependencies=deps,
                    checkpointer=active_checkpointer,
                )
                graph_result = await compiled_graph.ainvoke(
                    initial_state,
                    config={"configurable": {"thread_id": str(claim_uuid)}},
                )

            raw_contradictions = graph_result.get("contradictions") or []
            validated_contradictions = [
                ContradictionFinding.model_validate(item) for item in raw_contradictions
            ]
            fraud_score = float(graph_result.get("fraud_score") or 0.0)
            security_risk_flag = bool(
                graph_result.get("security_risk_flag")
                or graph_result.get("injection_detected")
            )
            security_flags = [str(flag) for flag in (graph_result.get("security_flags") or [])]
            if security_risk_flag and not security_flags:
                security_flags = ["OWASP_LLM01_DETECTED"]

            fraud_findings = [
                finding
                for finding in validated_contradictions
                if finding.contradiction_type
                not in {
                    ContradictionType.EVIDENCE_QUALITY_WARNING,
                    ContradictionType.PROMPT_INJECTION,
                }
            ]

            raw_payout = graph_result.get("payout_breakdown")
            payout_breakdown = (
                DeterministicPayoutResponse.model_validate(raw_payout)
                if raw_payout is not None
                else None
            )

            updated_facts = unified_facts.model_copy(
                update={
                    "policy_hits": [
                        PolicyClauseHit.model_validate(hit)
                        for hit in (graph_result.get("policy_hits") or policy_hits)
                    ]
                }
            )
            updated_contradiction_report = ContradictionReport(
                claim_id=claim_uuid,
                contradictions=validated_contradictions,
                overall_severity_score=round(
                    max(contradiction_report.overall_severity_score, fraud_score),
                    4,
                ),
                is_flagged=bool(
                    contradiction_report.is_flagged
                    or fraud_score >= 0.65
                    or len(fraud_findings) >= 2
                ),
                security_risk_flag=security_risk_flag,
                security_flags=security_flags,
                graph_fraud_report=graph_fraud_report,
                summary=(
                    contradiction_report.summary
                    if len(validated_contradictions) == len(contradiction_report.contradictions)
                    else f"Detected {len(fraud_findings)} contradiction/fraud signal(s): "
                    + "; ".join(c.title for c in fraud_findings)
                ),
            )

            is_interrupted = "__interrupt__" in graph_result
            final_report: EvidenceInvestigationReport | None = None

            if is_interrupted:
                claim.status = ClaimStatus.AWAITING_HUMAN_REVIEW
                transitions.append(ClaimStatus.AWAITING_HUMAN_REVIEW)
                requires_human_review = True
            else:
                raw_report = graph_result.get("final_report")
                if raw_report is not None:
                    final_report = EvidenceInvestigationReport.model_validate(raw_report)
                    claim.investigation_report = final_report.model_dump(mode="json")
                claim.status = ClaimStatus.COMPLETED
                transitions.append(ClaimStatus.COMPLETED)
                requires_human_review = False

            claim.unified_facts = updated_facts.model_dump(mode="json")
            claim.contradiction_report = updated_contradiction_report.model_dump(mode="json")
            claim.fraud_score = fraud_score
            claim.payout_breakdown = (
                payout_breakdown.model_dump(mode="json")
                if payout_breakdown is not None
                else None
            )
            await session.commit()
            record_pipeline_latency(
                claim.domain.value,
                time.perf_counter() - pipeline_started,
            )

            return ClaimProcessingResult(
                claim_id=claim_uuid,
                previous_status=previous_status,
                status=claim.status,
                transitions=transitions,
                unified_facts=updated_facts,
                contradiction_report=updated_contradiction_report,
                fraud_score=fraud_score,
                payout_breakdown=payout_breakdown,
                investigation_report=final_report,
                requires_human_review=requires_human_review,
                warnings=warnings,
            )
    finally:
        if owns_policy_rag:
            await policy_rag.close()
        if owns_graph:
            await evidence_graph.close()


@celery_app.task(name="vericlaim.process_claim_packet")
def process_claim_packet(claim_id: str) -> dict[str, object]:
    """Celery task entrypoint for asynchronous claim packet extraction and investigation."""
    result = asyncio.run(execute_claim_packet_pipeline(claim_id))
    return result.model_dump(mode="json")
