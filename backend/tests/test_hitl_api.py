from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Self
from uuid import UUID, uuid4

import pymupdf
import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver
from PIL import ExifTags, Image
from pydantic import ValidationError
from qdrant_client import AsyncQdrantClient

from app.agents.claim_graph import ClaimGraphDependencies, create_claim_graph
from app.api.claims import get_hitl_graph
from app.api.claims import router as claims_router
from app.core.auth import get_current_user
from app.core.config import Settings
from app.core.database import get_db_session
from app.main import app
from app.mcp_servers.claims_forensics_server import (
    check_duplicate_image_hash_impl,
    lookup_vendor_history_impl,
    verify_exif_timeline,
)
from app.mcp_servers.payout_ledger_server import (
    calculate_deterministic_payout,
    record_provisional_settlement_impl,
)
from app.models.claim import Claim, EvidenceItem, SettlementAuditRecord
from app.schemas.agent import EvidenceInvestigationReport
from app.schemas.auth import UserPublic
from app.schemas.claim import (
    AdjusterDecisionRequest,
    ArtifactType,
    ClaimDomain,
    ClaimStatus,
    ClaimStatusResponse,
    ReviewQueueResponse,
)
from app.schemas.enums import UserRole
from app.schemas.extraction import InvoiceExtraction, UnifiedClaimFacts
from app.schemas.mcp_tools import (
    DuplicateImageHashRequest,
    ProvisionalSettlementRequest,
    VendorHistoryRequest,
)
from app.services.contradiction_engine import ContradictionEngine
from app.services.evidence_graph import (
    FIND_IMAGE_HASH_CANDIDATES_CYPHER,
    INGEST_CLAIM_CYPHER,
    EvidenceGraphService,
)
from app.services.extractors.audio_extractor import AudioExtractor
from app.services.extractors.document_extractor import DocumentExtractor
from app.services.extractors.vision_extractor import VisionExtractor
from app.services.policy_rag import PolicyRagService
from app.workers.tasks import execute_claim_packet_pipeline


def _make_high_value_jpeg() -> bytes:
    """Create an in-memory JPEG with EXIF capture date matching the incident."""
    img = Image.new("RGB", (64, 64), color=(140, 60, 60))
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "Canon"
    exif[ExifTags.Base.Model] = "EOS R5"
    exif[ExifTags.Base.DateTime] = "2026:11:12 10:30:00"
    sub_ifd = exif.get_ifd(0x8769)
    sub_ifd[ExifTags.Base.DateTimeOriginal] = "2026:11:12 10:30:00"
    sub_ifd[ExifTags.Base.DateTimeDigitized] = "2026:11:12 10:30:00"
    buf = BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _make_high_value_invoice_pdf() -> bytes:
    """Create a high-value ($28,500) invoice PDF with bordered table rows."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((40, 50), "Vendor: Prestige Collision Center", fontsize=12)
    page.insert_text((40, 70), "Phone: +1-555-018-4400", fontsize=10)
    page.insert_text((40, 88), "GSTIN: 27PRESTIGE8811", fontsize=10)
    page.insert_text((40, 106), "Invoice Date: 2026-11-14", fontsize=10)

    col_x = [40, 280, 350, 445, 540]
    row_y = [140, 168, 196]
    rows = [
        ["Description", "Qty", "Unit Price", "Total"],
        ["Front Bumper Structural Assembly", "1", "$28,500.00", "$28,500.00"],
    ]
    for y in row_y:
        page.draw_line((col_x[0], y), (col_x[-1], y))
    for x in col_x:
        page.draw_line((x, row_y[0]), (x, row_y[-1]))
    for r_idx, row in enumerate(rows):
        text_y = row_y[r_idx] + 19
        for c_idx, cell in enumerate(row):
            page.insert_text((col_x[c_idx] + 6, text_y), cell, fontsize=10)

    page.insert_text((40, 230), "Grand Total: $28,500.00", fontsize=12)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_policy_pdf() -> bytes:
    """Create a multi-page policy PDF with coverage limits and deductible."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((40, 55), "Policy Number: POL-HITL-2026", fontsize=12)
    p1.insert_text((40, 75), "Policy Start Date: 2026-10-01", fontsize=10)
    p1.insert_text(
        (40, 105),
        "Section 1 Comprehensive Collision Coverage\n"
        "Covers front bumper structural assembly damage up to a limit of $40,000. Deductible is $500.",
        fontsize=10,
    )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


class _DeterministicEmbedder:
    _TERMS: tuple[str, ...] = ("bumper", "structural", "collision", "deductible", "40000")

    def encode(
        self,
        sentences: list[str] | str,
        *,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        texts = [sentences] if isinstance(sentences, str) else list(sentences)
        return [
            [1.0 if term in text.lower() else 0.1 for term in self._TERMS]
            for text in texts
        ]


class _DeterministicReranker:
    def predict(self, sentences: list[tuple[str, str]]) -> Sequence[float]:
        # High positive logit so CRAG passes (>= 0.75) without extra retries.
        return [3.0 for _ in sentences]


class _FakeNeo4jResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, object]]:
        return list(self._rows)

    async def consume(self) -> None:
        return None


class _FakeNeo4jTx:
    def __init__(self, store: dict[str, dict[str, object]]) -> None:
        self._store = store

    async def run(
        self,
        query: str,
        parameters: Mapping[str, object] | None = None,
    ) -> _FakeNeo4jResult:
        params = parameters or {}
        if query == INGEST_CLAIM_CYPHER:
            cid = str(params["claim_id"])
            self._store[cid] = dict(params)
            return _FakeNeo4jResult([{"claim_id": cid}])
        if query == FIND_IMAGE_HASH_CANDIDATES_CYPHER:
            exclude = str(params.get("claim_id", ""))
            rows: list[dict[str, object]] = []
            for cid, data in self._store.items():
                if cid == exclude:
                    continue
                for img in data.get("image_hashes") or []:  # type: ignore[union-attr]
                    rows.append(
                        {
                            "matched_claim_id": cid,
                            "matched_phash": img["phash"],
                            "matched_sha256": img.get("sha256"),
                        }
                    )
            return _FakeNeo4jResult(rows)
        return _FakeNeo4jResult([])


class _FakeNeo4jSession:
    def __init__(self, store: dict[str, dict[str, object]]) -> None:
        self._store = store

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute_write(
        self,
        fn: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await fn(_FakeNeo4jTx(self._store), *args, **kwargs)

    async def execute_read(
        self,
        fn: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await fn(_FakeNeo4jTx(self._store), *args, **kwargs)


class _FakeNeo4jDriver:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, object]] = {}

    def session(self, **_kwargs: object) -> _FakeNeo4jSession:
        return _FakeNeo4jSession(self.store)

    async def close(self) -> None:
        return None


def test_adjuster_decision_request_validation() -> None:
    """Verify AdjusterDecisionRequest enforces OVERRIDDEN adjusted_amount and valid literals."""
    approved = AdjusterDecisionRequest(
        decision="APPROVED",
        adjusted_amount=None,
        reviewer_notes="Looks valid.",
    )
    assert approved.decision == "APPROVED"

    overridden = AdjusterDecisionRequest(
        decision="OVERRIDDEN",
        adjusted_amount=1500.0,
        reviewer_notes="Capped labor.",
    )
    assert overridden.adjusted_amount == 1500.0

    with pytest.raises(ValidationError):
        AdjusterDecisionRequest(
            decision="OVERRIDDEN",
            adjusted_amount=None,
            reviewer_notes="Missing amount should fail.",
        )


def test_review_queue_and_review_routes_registered() -> None:
    """Verify HITL API routes are registered with /review-queue ordered before /{claim_id}."""
    router_paths = [
        route.path
        for route in claims_router.routes
        if isinstance(route, APIRoute)
    ]
    assert "/claims/review-queue" in router_paths
    assert "/claims/{claim_id}/review" in router_paths
    assert router_paths.index("/claims/review-queue") < router_paths.index("/claims/{claim_id}")

    openapi_paths = set(app.openapi()["paths"].keys())
    assert "/api/v1/claims/review-queue" in openapi_paths
    assert "/api/v1/claims/{claim_id}/review" in openapi_paths


@pytest.mark.asyncio
async def test_hitl_review_queue_and_adjuster_approval_e2e() -> None:
    """Simulate a flagged high-value claim pausing in review-queue and resuming on APPROVED."""
    claim_id = uuid4()
    older_claim_id = uuid4()
    now = datetime.now(UTC)

    photo_bytes = _make_high_value_jpeg()
    invoice_bytes = _make_high_value_invoice_pdf()
    policy_bytes = _make_policy_pdf()
    voice_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "

    objects: dict[str, bytes] = {
        "claims/hitl/photo.jpg": photo_bytes,
        "claims/hitl/invoice.pdf": invoice_bytes,
        "claims/hitl/voice.wav": voice_bytes,
        "claims/hitl/policy.pdf": policy_bytes,
    }

    class _MemoryStorage:
        async def get_object_bytes(self, object_key: str) -> bytes:
            return objects[object_key]

    claim_record = Claim(
        id=claim_id,
        domain=ClaimDomain.AUTO,
        status=ClaimStatus.PENDING,
        claimant_id="claimant-highvalue-01",
        created_at=now,
        updated_at=now,
        artifacts=[
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.DAMAGE_PHOTO,
                original_filename="front_bumper_damage.jpg",
                content_type="image/jpeg",
                size_bytes=len(photo_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/hitl/photo.jpg",
                sha256_checksum="a" * 64,
                perceptual_hash="f0f0f0f0f0f0f0f3",
                created_at=now,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.INVOICE_BILL,
                original_filename="invoice.pdf",
                content_type="application/pdf",
                size_bytes=len(invoice_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/hitl/invoice.pdf",
                sha256_checksum="b" * 64,
                perceptual_hash=None,
                created_at=now,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.VOICE_NOTE,
                original_filename="voice.wav",
                content_type="audio/wav",
                size_bytes=len(voice_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/hitl/voice.wav",
                sha256_checksum="c" * 64,
                perceptual_hash=None,
                created_at=now,
            ),
            EvidenceItem(
                id=uuid4(),
                claim_id=claim_id,
                artifact_type=ArtifactType.POLICY_PDF,
                original_filename="policy.pdf",
                content_type="application/pdf",
                size_bytes=len(policy_bytes),
                bucket="vericlaim-evidence",
                object_key="claims/hitl/policy.pdf",
                sha256_checksum="d" * 64,
                perceptual_hash=None,
                created_at=now,
            ),
        ],
    )

    claims_db: dict[UUID, Claim] = {claim_id: claim_record}
    audits_db: list[SettlementAuditRecord] = []

    class _ScalarIter:
        def __init__(self, items: list[Claim]) -> None:
            self._items = items

        def __iter__(self):
            return iter(self._items)

    class _InMemoryDbSession:
        def __init__(self) -> None:
            self.commits = 0

        async def scalar(self, stmt: object) -> Claim | None:
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]
            for cid, rec in claims_db.items():
                if str(cid) in compiled or cid.hex in compiled:
                    return rec
            return None

        async def scalars(self, stmt: object) -> _ScalarIter:
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))  # type: ignore[attr-defined]
            if "AWAITING_HUMAN_REVIEW" in compiled:
                return _ScalarIter(
                    [
                        rec
                        for rec in claims_db.values()
                        if rec.status == ClaimStatus.AWAITING_HUMAN_REVIEW
                    ]
                )
            return _ScalarIter(list(claims_db.values()))

        def add(self, obj: object) -> None:
            if isinstance(obj, SettlementAuditRecord):
                audits_db.append(obj)

        async def commit(self) -> None:
            claim_record.updated_at = datetime.now(UTC)
            self.commits += 1

    @asynccontextmanager
    async def _fake_scope() -> AsyncIterator[_InMemoryDbSession]:
        yield _InMemoryDbSession()

    class _FakeWhisperModel:
        def transcribe(
            self,
            _audio_path: str,
            beam_size: int = 1,
            vad_filter: bool = True,
        ) -> tuple[list[SimpleNamespace], SimpleNamespace]:
            return (
                [
                    SimpleNamespace(
                        text="My front bumper was hit on 2026-11-12 causing structural damage."
                    )
                ],
                SimpleNamespace(language="en"),
            )

    settings = Settings(_env_file=None, gemini_api_key="")
    qdrant_client = AsyncQdrantClient(location=":memory:")
    policy_rag = PolicyRagService(
        settings=settings,
        qdrant_client=qdrant_client,
        embedding_model=_DeterministicEmbedder(),
        reranker_model=_DeterministicReranker(),
    )
    neo4j_driver = _FakeNeo4jDriver()
    evidence_graph = EvidenceGraphService(
        settings=settings,
        driver=neo4j_driver,  # type: ignore[arg-type]
    )
    # Seed an older claim with near-duplicate perceptual hash (distance 2) to flag fraud as well.
    await evidence_graph.ingest_claim(
        claim_id=str(older_claim_id),
        domain="AUTO",
        status="COMPLETED",
        facts=UnifiedClaimFacts(
            claim_id=older_claim_id,
            invoice_extraction=InvoiceExtraction(vendor_name="Other Shop"),
        ),
        claimant_id="other-claimant",
        image_artifacts=[("f0f0f0f0f0f0f0f0", "e" * 64, "claims/older/photo.jpg")],
    )

    shared_checkpointer = MemorySaver()

    async def _check_dup_tool(phash: str, exclude_claim_id: str) -> dict[str, object]:
        resp = await check_duplicate_image_hash_impl(
            DuplicateImageHashRequest(phash=phash, exclude_claim_id=exclude_claim_id),
            driver=neo4j_driver,  # type: ignore[arg-type]
        )
        return resp.model_dump(mode="json")

    async def _lookup_vendor_tool(vendor_id_or_phone: str) -> dict[str, object]:
        resp = await lookup_vendor_history_impl(
            VendorHistoryRequest(vendor_id_or_phone=vendor_id_or_phone),
            driver=neo4j_driver,  # type: ignore[arg-type]
            session_scope_factory=_fake_scope,  # type: ignore[arg-type]
        )
        return resp.model_dump(mode="json")

    async def _record_settlement_tool(
        cid: str,
        approved_amount: float,
        status_str: str,
        audit_notes: str,
    ) -> dict[str, object]:
        resp = await record_provisional_settlement_impl(
            ProvisionalSettlementRequest(
                claim_id=cid,  # type: ignore[arg-type]
                approved_amount=approved_amount,
                status=status_str,
                audit_notes=audit_notes,
            ),
            session_scope_factory=_fake_scope,  # type: ignore[arg-type]
        )
        return resp.model_dump(mode="json")

    graph_deps = ClaimGraphDependencies(
        policy_retriever=policy_rag,
        contradiction_engine=ContradictionEngine(),
        check_duplicate_image_hash_tool=_check_dup_tool,
        lookup_vendor_history_tool=_lookup_vendor_tool,
        verify_exif_timeline_tool=verify_exif_timeline,
        calculate_deterministic_payout_tool=calculate_deterministic_payout,
        record_provisional_settlement_tool=_record_settlement_tool,
    )

    async def _override_db_session() -> AsyncIterator[_InMemoryDbSession]:
        yield _InMemoryDbSession()

    async def _override_hitl_graph():
        yield create_claim_graph(dependencies=graph_deps, checkpointer=shared_checkpointer)

    async def _override_adjuster() -> UserPublic:
        return UserPublic(
            id=uuid4(),
            email="adjuster@vericlaim.demo",
            full_name="Demo Adjuster",
            role=UserRole.ADJUSTER,
            claimant_id=None,
        )

    app.dependency_overrides[get_db_session] = _override_db_session
    app.dependency_overrides[get_hitl_graph] = _override_hitl_graph
    app.dependency_overrides[get_current_user] = _override_adjuster

    try:
        # 1. Worker processes claim: extraction + RAG + Neo4j + LangGraph -> pauses at AWAITING_HUMAN_REVIEW
        worker_result = await execute_claim_packet_pipeline(
            str(claim_id),
            session_scope_factory=_fake_scope,  # type: ignore[arg-type]
            storage_service=_MemoryStorage(),  # type: ignore[arg-type]
            vision_extractor=VisionExtractor(settings=settings),
            document_extractor=DocumentExtractor(settings=settings),
            audio_extractor=AudioExtractor(
                settings=settings,
                model_factory=lambda _s, _d, _c: _FakeWhisperModel(),  # type: ignore[arg-type,return-value]
            ),
            policy_rag_service=policy_rag,
            evidence_graph_service=evidence_graph,
            checkpointer=shared_checkpointer,
            graph_dependencies=graph_deps,
            strict_mode=True,
        )

        assert worker_result.warnings == []
        assert worker_result.status == ClaimStatus.AWAITING_HUMAN_REVIEW
        assert worker_result.requires_human_review is True
        assert worker_result.payout_breakdown is not None
        assert worker_result.payout_breakdown.approved_payout == 28000.0  # $28,500 - $500 deductible
        assert len(audits_db) == 0

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 2. Fetch HITL review queue
            queue_resp = await client.get("/api/v1/claims/review-queue")
            assert queue_resp.status_code == 200, queue_resp.text
            queue_data = ReviewQueueResponse.model_validate(queue_resp.json())
            assert queue_data.total == 1
            assert queue_data.items[0].claim_id == claim_id
            assert queue_data.items[0].status == ClaimStatus.AWAITING_HUMAN_REVIEW
            assert queue_data.items[0].unified_facts is not None
            assert queue_data.items[0].contradiction_report is not None
            assert queue_data.items[0].fraud_score >= 0.65
            assert queue_data.items[0].payout_breakdown is not None
            assert queue_data.items[0].payout_breakdown.approved_payout == 28000.0

            # 3. Adjuster approves claim -> resumes paused LangGraph thread via Command(resume=...)
            review_resp = await client.post(
                f"/api/v1/claims/{claim_id}/review",
                json={
                    "decision": "APPROVED",
                    "adjusted_amount": None,
                    "reviewer_notes": "Verified structural assembly repair & approved payout.",
                    "reviewer_id": "adjuster-42",
                },
            )
            assert review_resp.status_code == 200, review_resp.text
            report = EvidenceInvestigationReport.model_validate(review_resp.json())
            assert report.claim_id == claim_id
            assert report.decision_status == "HUMAN_APPROVED"
            assert report.human_decision == "APPROVED"
            assert report.approved_payout == 28000.0
            assert report.requires_human_review is True
            assert report.settlement_audit is not None
            assert report.settlement_audit.status == "HUMAN_APPROVED"
            assert len(audits_db) == 1

            # 4. Review queue is now empty and claim status is COMPLETED
            post_queue = await client.get("/api/v1/claims/review-queue")
            assert post_queue.status_code == 200
            assert ReviewQueueResponse.model_validate(post_queue.json()).total == 0

            claim_resp = await client.get(f"/api/v1/claims/{claim_id}")
            assert claim_resp.status_code == 200
            final_claim = ClaimStatusResponse.model_validate(claim_resp.json())
            assert final_claim.status == ClaimStatus.COMPLETED
            assert final_claim.investigation_report is not None

            # 5. Re-reviewing completed claim returns 409 Conflict; unknown ID returns 404
            conflict_resp = await client.post(
                f"/api/v1/claims/{claim_id}/review",
                json={"decision": "APPROVED", "reviewer_notes": "Duplicate"},
            )
            assert conflict_resp.status_code == 409

            missing_resp = await client.post(
                f"/api/v1/claims/{uuid4()}/review",
                json={"decision": "APPROVED", "reviewer_notes": "Missing"},
            )
            assert missing_resp.status_code == 404
    finally:
        app.dependency_overrides.clear()
        await qdrant_client.close()


async def test_submit_adjuster_review_falls_back_when_checkpoint_invalid_or_empty() -> None:
    """Verify POST /{claim_id}/review falls back to direct DB updates instead of 500."""
    from app.schemas.agent import ClaimInvestigationState

    now = datetime.now(UTC)
    adjuster = UserPublic(
        id=uuid4(),
        email="adjuster@vericlaim.demo",
        role=UserRole.ADJUSTER,
        full_name="Senior Adjuster",
    )

    def _make_claim(cid: UUID) -> Claim:
        return Claim(
            id=cid,
            domain=ClaimDomain.AUTO,
            status=ClaimStatus.AWAITING_HUMAN_REVIEW,
            claimant_id="claimant-fallback-01",
            fraud_score=0.25,
            payout_breakdown={
                "claim_id": str(cid),
                "approved_payout": 1350.0,
                "capped_amount": 1850.0,
                "deductible_applied": 500.0,
                "depreciation_applied": 0.0,
                "rejected_amount": 0.0,
                "line_item_decisions": [],
                "calculation_notes": "Provisional payout before HITL review.",
            },
            investigation_report={
                "claim_id": str(cid),
                "domain": "AUTO",
                "decision_status": "AWAITING_HUMAN_REVIEW",
                "approved_payout": 1350.0,
                "fraud_score": 0.25,
                "retrieval_confidence": 0.9,
                "requires_human_review": True,
                "audit_trail": [],
                "summary": "Awaiting review",
                "generated_at": now.isoformat(),
            },
            created_at=now,
            updated_at=now,
            artifacts=[],
        )

    class _SessionStub:
        def __init__(self, target_claim: Claim, audits: list[SettlementAuditRecord]) -> None:
            self._claim = target_claim
            self._audits = audits

        async def scalar(self, _stmt: object) -> Claim | None:
            return self._claim

        def add(self, obj: object) -> None:
            if isinstance(obj, SettlementAuditRecord):
                self._audits.append(obj)

        async def commit(self) -> None:
            self._claim.updated_at = datetime.now(UTC)

    # Case 1: aget_state raises Pydantic ValidationError (empty/corrupt checkpoint)
    cid_1 = uuid4()
    claim_1 = _make_claim(cid_1)
    audits_1: list[SettlementAuditRecord] = []

    class _ValidationErrorGraph:
        async def aget_state(self, _config: object) -> object:
            ClaimInvestigationState.model_validate({})
            raise AssertionError("unreachable")

        async def ainvoke(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("ainvoke should not be called when aget_state fails")

    # Case 2: aget_state returns empty snapshot.next
    cid_2 = uuid4()
    claim_2 = _make_claim(cid_2)
    audits_2: list[SettlementAuditRecord] = []

    class _EmptyNextGraph:
        async def aget_state(self, _config: object) -> SimpleNamespace:
            return SimpleNamespace(values={"claim_id": str(cid_2)}, next=())

        async def ainvoke(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("ainvoke should not be called when snapshot.next is empty")

    # Case 3: ainvoke raises runtime exception during resume
    cid_3 = uuid4()
    claim_3 = _make_claim(cid_3)
    audits_3: list[SettlementAuditRecord] = []

    class _FailingInvokeGraph:
        async def aget_state(self, _config: object) -> SimpleNamespace:
            return SimpleNamespace(values={"claim_id": str(cid_3)}, next=("hitl_gate",))

        async def ainvoke(self, *_args: object, **_kwargs: object) -> object:
            raise RuntimeError("Transient checkpoint resume failure")

    scenarios = [
        (
            cid_1,
            claim_1,
            audits_1,
            _ValidationErrorGraph(),
            {"decision": "APPROVED", "adjusted_amount": None, "reviewer_notes": "Fallback approve"},
            "HUMAN_APPROVED",
            1350.0,
        ),
        (
            cid_2,
            claim_2,
            audits_2,
            _EmptyNextGraph(),
            {"decision": "OVERRIDDEN", "adjusted_amount": 900.0, "reviewer_notes": "Adjusted payout"},
            "HUMAN_OVERRIDDEN",
            900.0,
        ),
        (
            cid_3,
            claim_3,
            audits_3,
            _FailingInvokeGraph(),
            {"decision": "REJECTED", "adjusted_amount": None, "reviewer_notes": "Denied on audit"},
            "REJECTED",
            0.0,
        ),
    ]

    def _bind(value: object) -> Callable[[], object]:
        return lambda: value

    for cid, target_claim, audits, fake_graph, req_json, expected_status, expected_payout in scenarios:
        session_stub = _SessionStub(target_claim, audits)
        app.dependency_overrides[get_current_user] = _bind(adjuster)
        app.dependency_overrides[get_db_session] = _bind(session_stub)
        app.dependency_overrides[get_hitl_graph] = _bind(fake_graph)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                resp = await client.post(f"/api/v1/claims/{cid}/review", json=req_json)
        finally:
            app.dependency_overrides.clear()

        assert resp.status_code == 200, resp.text
        report = EvidenceInvestigationReport.model_validate(resp.json())
        assert target_claim.status == ClaimStatus.COMPLETED
        assert report.decision_status == expected_status
        assert report.human_decision == req_json["decision"]
        assert report.approved_payout == expected_payout
        assert len(audits) == 1
        assert audits[0].approved_amount == expected_payout
        assert adjuster.email in audits[0].audit_notes
        assert len(report.audit_trail) == 1
        assert report.audit_trail[0].details["reviewer_id"] == adjuster.email
        assert report.audit_trail[0].details["notes"] == req_json["reviewer_notes"]
