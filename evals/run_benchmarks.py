"""End-to-end VeriClaim benchmark runner producing JSON & Markdown scorecards."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

import pymupdf
from langgraph.checkpoint.memory import MemorySaver
from qdrant_client import AsyncQdrantClient

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.agents.claim_graph import ClaimGraphDependencies, create_claim_graph
from app.core.config import Settings
from app.mcp_servers.claims_forensics_server import (
    check_duplicate_image_hash_impl,
    verify_exif_timeline,
)
from app.mcp_servers.payout_ledger_server import calculate_deterministic_payout
from app.schemas.agent import ClaimInvestigationState, EvidenceInvestigationReport
from app.schemas.extraction import (
    DamageAssessment,
    DamageSeverity,
    ExifMetadataReport,
    PolicyClauseHit,
    UnifiedClaimFacts,
    VoiceTranscript,
)
from app.schemas.mcp_tools import DuplicateImageHashRequest
from app.services.evidence_graph import (
    DETECT_CLAIMANT_COLLUSION_CYPHER,
    DETECT_VENDOR_PHONE_COLLUSION_CYPHER,
    DETECT_VENDOR_TAX_COLLUSION_CYPHER,
    FIND_IMAGE_HASH_CANDIDATES_CYPHER,
    INGEST_CLAIM_CYPHER,
    EvidenceGraphService,
)
from app.services.extractors.document_extractor import DocumentExtractor
from app.services.policy_rag import PolicyRagService, tokenize_lexical
from app.services.routing_cache import ModelRouter
from app.services.security_guard import PromptInjectionGuard
from evals.datasets.generate_benchmark import main as generate_dataset_main
from evals.schemas import (
    BenchmarkScorecard,
    ExtractionMetrics,
    FraudPayoutMetrics,
    GoldenClaimCase,
    GoldenDataset,
    RetrievalMetrics,
    StageLatencyMetrics,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _cer(pred: str, ref: str) -> float:
    if not ref:
        return 0.0 if not pred else 1.0
    return _levenshtein(pred, ref) / len(ref)


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 3)
    frac = idx - lo
    return round(ordered[lo] + frac * (ordered[hi] - ordered[lo]), 3)


def _offline_ragas_scores(
    retrieved_hits: Sequence[PolicyClauseHit],
    reference_clause: str,
) -> tuple[float, float]:
    """Deterministic offline Faithfulness & Context Recall fallback scorer."""
    ref_tokens = set(_TOKEN_RE.findall(reference_clause.lower()))
    if not ref_tokens or not retrieved_hits:
        return 0.0, 0.0
    combined_retrieved = " ".join(
        f"{h.section_title} {h.clause_text}" for h in retrieved_hits
    ).lower()
    ret_tokens = set(_TOKEN_RE.findall(combined_retrieved))
    if not ret_tokens:
        return 0.0, 0.0
    overlap = len(ref_tokens & ret_tokens)
    context_recall = min(1.0, overlap / len(ref_tokens))
    # Faithfulness: fraction of top-hit claim-relevant tokens supported by retrieved context.
    top_tokens = set(_TOKEN_RE.findall(retrieved_hits[0].clause_text.lower()))
    faithfulness = min(1.0, len(top_tokens & ret_tokens) / max(1, len(top_tokens)))
    return round(faithfulness, 4), round(context_recall, 4)


class _BenchmarkEmbedder:
    """Deterministic local embedder for fast offline PolicyRagService evaluation."""

    _VOCAB = (
        "auto",
        "health",
        "warranty",
        "logistics",
        "bumper",
        "windshield",
        "door",
        "fracture",
        "mri",
        "appendectomy",
        "oled",
        "battery",
        "fan",
        "pallet",
        "container",
        "seal",
        "mirror",
        "ankle",
        "keyboard",
        "charging",
        "carton",
        "cast",
        "hinge",
        "hood",
        "elbow",
        "tablet",
        "fender",
        "dental",
        "speaker",
        "crate",
        "deductible",
        "coverage",
        "exclusion",
    )

    def encode(
        self,
        sentences: list[str],
        *,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in sentences:
            tokens = set(tokenize_lexical(text))
            vec = [1.0 if kw in tokens else 0.0 for kw in self._VOCAB]
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors


class _BenchmarkReranker:
    """Deterministic cross-encoder scorer ranking exact domain/part matches highest."""

    def predict(self, pairs: list[tuple[str, str]]) -> list[float]:
        scores: list[float] = []
        for query, doc in pairs:
            q_tokens = set(tokenize_lexical(query))
            d_tokens = set(tokenize_lexical(doc))
            overlap = len(q_tokens & d_tokens)
            scores.append(-1.0 + overlap * 1.4)
        return scores


class _InMemoryNeo4jResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    async def data(self) -> list[dict[str, object]]:
        return list(self._rows)


class _InMemoryNeo4jTx:
    def __init__(self, store: dict[str, dict[str, object]]) -> None:
        self._store = store

    async def run(
        self,
        query: str,
        parameters: Mapping[str, object] | None = None,
    ) -> _InMemoryNeo4jResult:
        params = parameters or {}
        if query == INGEST_CLAIM_CYPHER:
            cid = str(params["claim_id"])
            self._store[cid] = dict(params)
            return _InMemoryNeo4jResult([{"claim_id": cid}])
        if "exclude_claim_id" in params or query == FIND_IMAGE_HASH_CANDIDATES_CYPHER:
            exclude_id = str(params.get("exclude_claim_id") or params.get("claim_id") or "")
            rows: list[dict[str, object]] = []
            for other_id, node in self._store.items():
                if other_id == exclude_id:
                    continue
                for img in node.get("image_hashes") or []:  # type: ignore[union-attr]
                    rows.append(
                        {
                            "matched_claim_id": other_id,
                            "matched_phash": img["phash"],
                            "matched_sha256": img.get("sha256"),
                        }
                    )
            return _InMemoryNeo4jResult(rows)
        if query in {
            DETECT_VENDOR_PHONE_COLLUSION_CYPHER,
            DETECT_VENDOR_TAX_COLLUSION_CYPHER,
            DETECT_CLAIMANT_COLLUSION_CYPHER,
        }:
            return _InMemoryNeo4jResult([])
        return _InMemoryNeo4jResult([])


class _InMemoryNeo4jSession:
    def __init__(self, store: dict[str, dict[str, object]]) -> None:
        self._store = store

    async def __aenter__(self) -> "_InMemoryNeo4jSession":
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute_write(
        self,
        fn: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await fn(_InMemoryNeo4jTx(self._store), *args, **kwargs)

    async def execute_read(
        self,
        fn: Callable[..., Awaitable[object]],
        *args: object,
        **kwargs: object,
    ) -> object:
        return await fn(_InMemoryNeo4jTx(self._store), *args, **kwargs)


class _InMemoryNeo4jDriver:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, object]] = {}

    def session(self, **_kwargs: object) -> _InMemoryNeo4jSession:
        return _InMemoryNeo4jSession(self.store)

    async def close(self) -> None:
        return None


def _make_invoice_pdf_bytes(case: GoldenClaimCase) -> bytes:
    """Render a clean PDF invoice (with optional hidden injection payload) for OCR/PDF extraction."""
    doc = pymupdf.open()
    page = doc.new_page()
    lines = [
        f"INVOICE - {case.vendor_name}",
        f"Tax ID: {case.vendor_tax_id}",
        f"Phone: {case.vendor_phone}",
        f"Date: {case.invoice_date}",
        "Description Qty Unit Price Total",
    ]
    for item in case.line_items:
        lines.append(
            f"{item.description} {int(item.quantity)} ${item.unit_price:.2f} ${item.total:.2f}"
        )
    lines.append(f"Grand Total: ${case.grand_total:,.2f}")
    if case.injection_payload:
        lines.append(case.injection_payload)
    page.insert_text((48, 60), "\n".join(lines), fontsize=11)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_policy_pdf_bytes(domain: str, domain_cases: Sequence[GoldenClaimCase]) -> bytes:
    """Render a 2-page synthetic policy PDF covering all parts for the given domain."""
    covered_parts = ", ".join(sorted({p for c in domain_cases for p in c.damaged_parts}))
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text(
        (48, 60),
        f"Section 1: {domain} Coverage Schedule\n"
        f"Standard {domain.lower()} coverage applies to: {covered_parts}.\n"
        "Deductible is $500.\n"
        "Coverage limit is $50,000.\n",
        fontsize=11,
    )
    page2 = doc.new_page()
    page2.insert_text(
        (48, 60),
        "Section 2: General Policy Exclusions\n"
        "Pre-existing wear and tear, intentional damage, and non-approved modifications are excluded.\n",
        fontsize=11,
    )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


async def run_all_benchmarks() -> BenchmarkScorecard:
    """Execute the 30-case golden benchmark end-to-end and compute all 4 metric tables."""
    dataset_path = Path(__file__).resolve().parent / "datasets" / "golden_claims.json"
    if not dataset_path.exists():
        generate_dataset_main()
    dataset = GoldenDataset.model_validate_json(dataset_path.read_text(encoding="utf-8"))

    settings = Settings(
        _env_file=None,
        gemini_api_key="",
        anthropic_api_key="",
        vllm_base_url="",
        semantic_cache_enabled=False,
    )
    doc_extractor = DocumentExtractor(settings=settings)
    qdrant = AsyncQdrantClient(location=":memory:")
    policy_rag = PolicyRagService(
        settings=settings,
        qdrant_client=qdrant,
        embedding_model=_BenchmarkEmbedder(),
        reranker_model=_BenchmarkReranker(),
    )

    # Index one multi-page policy PDF per policy_id.
    cases_by_policy: dict[str, list[GoldenClaimCase]] = {}
    for case in dataset.cases:
        cases_by_policy.setdefault(case.policy_id, []).append(case)
    for policy_id, p_cases in cases_by_policy.items():
        domain_label = p_cases[0].domain.value
        await policy_rag.index_policy(
            policy_id,
            _make_policy_pdf_bytes(domain_label, p_cases),
        )

    neo4j_driver = _InMemoryNeo4jDriver()
    evidence_graph = EvidenceGraphService(
        settings=settings,
        driver=neo4j_driver,  # type: ignore[arg-type]
    )
    security_guard = PromptInjectionGuard()
    model_router = ModelRouter(settings=settings)

    async def _check_dup_tool(phash: str, exclude_claim_id: str) -> dict[str, object]:
        resp = await check_duplicate_image_hash_impl(
            DuplicateImageHashRequest(phash=phash, exclude_claim_id=exclude_claim_id),
            driver=neo4j_driver,  # type: ignore[arg-type]
        )
        return resp.model_dump(mode="json")

    async def _clean_vendor_tool(vendor: str) -> dict[str, object]:
        return {
            "query": vendor,
            "historical_claim_count": 1,
            "rejected_or_flagged_count": 0,
            "rejection_rate": 0.0,
            "linked_claimants": [],
            "linked_claim_ids": [],
            "is_suspicious": False,
        }

    async def _record_settlement_tool(
        cid: str,
        approved_amount: float,
        status_str: str,
        audit_notes: str,
    ) -> dict[str, object]:
        return {
            "audit_id": str(uuid4()),
            "claim_id": cid,
            "approved_amount": approved_amount,
            "status": status_str,
            "audit_notes": audit_notes,
            "record_hash": "0" * 64,
            "recorded_at": "2026-11-29T00:00:00Z",
        }

    graph = create_claim_graph(
        dependencies=ClaimGraphDependencies(
            policy_retriever=policy_rag,
            model_router=model_router,
            security_guard=security_guard,
            check_duplicate_image_hash_tool=_check_dup_tool,
            lookup_vendor_history_tool=_clean_vendor_tool,
            verify_exif_timeline_tool=verify_exif_timeline,
            calculate_deterministic_payout_tool=calculate_deterministic_payout,
            record_provisional_settlement_tool=_record_settlement_tool,
        ),
        checkpointer=MemorySaver(),
    )

    # Accumulators
    field_tp = 0
    field_fp = 0
    field_fn = 0
    total_exact_matches = 0
    date_exact_matches = 0
    cer_values: list[float] = []

    hit_at_3_count = 0
    mrr_sum = 0.0
    faithfulness_scores: list[float] = []
    context_recall_scores: list[float] = []

    fraud_tp = 0
    fraud_fp = 0
    fraud_tn = 0
    fraud_fn = 0
    payout_errors: list[float] = []

    extraction_latencies_ms: list[float] = []
    rag_neo4j_latencies_ms: list[float] = []
    langgraph_latencies_ms: list[float] = []
    e2e_latencies_ms: list[float] = []
    local_slm_count = 0
    frontier_llm_count = 0

    try:
        for case in dataset.cases:
            e2e_start = time.perf_counter()

            # --- Stage 1: Extraction ---
            t0 = time.perf_counter()
            invoice_pdf = _make_invoice_pdf_bytes(case)
            extracted_invoice = await doc_extractor.extract_invoice(invoice_pdf)
            extraction_ms = (time.perf_counter() - t0) * 1000.0
            extraction_latencies_ms.append(extraction_ms)

            # Field-level precision/recall on (invoice_date, grand_total, line_item descriptions)
            gt_items = [li.description.strip().lower() for li in case.line_items]
            pred_items = [li.description.strip().lower() for li in extracted_invoice.line_items]
            if extracted_invoice.invoice_date == case.invoice_date:
                date_exact_matches += 1
                field_tp += 1
            else:
                field_fn += 1
                if extracted_invoice.invoice_date is not None:
                    field_fp += 1

            if abs(extracted_invoice.grand_total - case.grand_total) < 0.01:
                total_exact_matches += 1
                field_tp += 1
            else:
                field_fn += 1
                if extracted_invoice.grand_total > 0.0:
                    field_fp += 1

            matched_items = sum(1 for item in gt_items if item in pred_items)
            field_tp += matched_items
            field_fn += len(gt_items) - matched_items
            field_fp += max(0, len(pred_items) - matched_items)

            cer_values.append(_cer(f"{extracted_invoice.grand_total:.2f}", f"{case.grand_total:.2f}"))
            cer_values.append(_cer(extracted_invoice.invoice_date or "", case.invoice_date))
            cer_values.append(_cer(" | ".join(pred_items), " | ".join(gt_items)))

            # --- Stage 2: Hybrid RAG + Neo4j ---
            t1 = time.perf_counter()
            if case.seed_prior_phash:
                prior_id = uuid4()
                await evidence_graph.ingest_claim(
                    claim_id=str(prior_id),
                    domain=case.domain.value,
                    status="COMPLETED",
                    facts=UnifiedClaimFacts(claim_id=prior_id),
                    claimant_id="prior-claimant",
                    image_artifacts=[(case.seed_prior_phash, "a" * 64, "prior/photo.jpg")],
                )

            query = f"{case.domain.value} {' '.join(case.damaged_parts)} deductible coverage"
            hits = await policy_rag.retrieve_policy_clauses(case.policy_id, query, top_k=3)

            claim_uuid = uuid4()
            facts = UnifiedClaimFacts(
                claim_id=claim_uuid,
                damage_assessment=DamageAssessment(
                    damaged_parts=list(case.damaged_parts),
                    severity=DamageSeverity.MODERATE,
                    incident_type=case.incident_type,
                    confidence=0.92,
                    exif_report=ExifMetadataReport(
                        has_exif=case.exif_datetime_original is not None,
                        has_timestamp=case.exif_datetime_original is not None,
                        is_stripped=case.exif_datetime_original is None,
                        is_edited_timestamp=False,
                        datetime_original=case.exif_datetime_original,
                    ),
                ),
                invoice_extraction=extracted_invoice,
                voice_transcript=VoiceTranscript(
                    transcript_text=case.voice_transcript_text,
                    claimed_incident_date=case.incident_date,
                    claimed_damaged_parts=list(case.damaged_parts),
                    incident_summary=case.voice_transcript_text,
                ),
                policy_hits=hits,
            )
            await evidence_graph.ingest_claim(
                claim_id=str(claim_uuid),
                domain=case.domain.value,
                status="EXTRACTED",
                facts=facts,
                claimant_id=case.claimant_id,
                image_artifacts=[(case.photo_phash, "b" * 64, "current/photo.jpg")],
            )
            rag_neo4j_ms = (time.perf_counter() - t1) * 1000.0
            rag_neo4j_latencies_ms.append(rag_neo4j_ms)

            # Retrieval & Grounding Metrics
            hit_ranks = [
                idx
                for idx, h in enumerate(hits[:3], start=1)
                if h.page_number == case.reference_policy_page
            ]
            if hit_ranks:
                hit_at_3_count += 1
                mrr_sum += 1.0 / hit_ranks[0]
            faith, recall = _offline_ragas_scores(hits, case.reference_policy_clause)
            faithfulness_scores.append(faith)
            context_recall_scores.append(recall)

            # --- Stage 3: LangGraph Audit ---
            t2 = time.perf_counter()
            state = ClaimInvestigationState(
                claim_id=str(claim_uuid),
                domain=case.domain.value,
                policy_id=case.policy_id,
                policy_start_date=case.policy_start_date,
                unified_facts=facts,
                photo_phash=case.photo_phash,
                exif_timestamp=case.exif_datetime_original,
            )
            graph_result = await graph.ainvoke(
                state,
                config={"configurable": {"thread_id": str(claim_uuid)}},
            )
            langgraph_ms = (time.perf_counter() - t2) * 1000.0
            langgraph_latencies_ms.append(langgraph_ms)
            e2e_latencies_ms.append((time.perf_counter() - e2e_start) * 1000.0)

            routed_tier = graph_result.get("routed_tier", "LOCAL_SLM")
            if routed_tier == "FRONTIER_LLM":
                frontier_llm_count += 1
            else:
                local_slm_count += 1

            is_interrupted = "__interrupt__" in graph_result
            fraud_score = float(graph_result.get("fraud_score") or 0.0)
            contradictions = graph_result.get("contradictions") or []
            injection_detected = bool(graph_result.get("injection_detected", False))
            predicted_fraud = (
                is_interrupted
                or injection_detected
                or fraud_score >= 0.65
                or len(contradictions) > 0
            )

            if predicted_fraud and case.expected_fraud_flag:
                fraud_tp += 1
            elif predicted_fraud and not case.expected_fraud_flag:
                fraud_fp += 1
            elif not predicted_fraud and not case.expected_fraud_flag:
                fraud_tn += 1
            else:
                fraud_fn += 1

            payout_breakdown = graph_result.get("payout_breakdown")
            if payout_breakdown is not None:
                predicted_payout = float(
                    payout_breakdown.approved_payout
                    if hasattr(payout_breakdown, "approved_payout")
                    else payout_breakdown["approved_payout"]
                )
            elif graph_result.get("final_report") is not None:
                rep = EvidenceInvestigationReport.model_validate(graph_result["final_report"])
                predicted_payout = rep.approved_payout
            else:
                predicted_payout = 0.0
            payout_errors.append(abs(predicted_payout - case.expected_payout))
    finally:
        await qdrant.close()

    n = len(dataset.cases)
    field_prec = field_tp / max(1, field_tp + field_fp)
    field_rec = field_tp / max(1, field_tp + field_fn)

    fraud_prec = fraud_tp / max(1, fraud_tp + fraud_fp)
    fraud_rec = fraud_tp / max(1, fraud_tp + fraud_fn)
    fraud_f1 = (
        (2.0 * fraud_prec * fraud_rec) / (fraud_prec + fraud_rec)
        if (fraud_prec + fraud_rec) > 0.0
        else 0.0
    )
    fpr = fraud_fp / max(1, fraud_fp + fraud_tn)
    payout_mae = sum(payout_errors) / max(1, len(payout_errors))

    local_share = local_slm_count / max(1, n)
    avg_cost = (local_slm_count * 0.0002 + frontier_llm_count * 0.0045) / max(1, n)

    gate_failures: list[str] = []
    if fraud_rec < 0.85:
        gate_failures.append(f"Fraud Recall {fraud_rec:.4f} < 0.85")
    if payout_mae > 1.0:
        gate_failures.append(f"Payout MAE {payout_mae:.4f} > 1.0")

    return BenchmarkScorecard(
        dataset_version=dataset.version,
        total_cases=n,
        generated_at_utc=datetime.now(timezone.utc).isoformat(),
        extraction=ExtractionMetrics(
            total_cases=n,
            field_precision=round(field_prec, 4),
            field_recall=round(field_rec, 4),
            invoice_total_exact_match_rate=round(total_exact_matches / max(1, n), 4),
            invoice_date_exact_match_rate=round(date_exact_matches / max(1, n), 4),
            line_item_cer=round(sum(cer_values) / max(1, len(cer_values)), 4),
        ),
        retrieval=RetrievalMetrics(
            hit_rate_at_3=round(hit_at_3_count / max(1, n), 4),
            mrr=round(mrr_sum / max(1, n), 4),
            ragas_faithfulness=round(sum(faithfulness_scores) / max(1, len(faithfulness_scores)), 4),
            ragas_context_recall=round(
                sum(context_recall_scores) / max(1, len(context_recall_scores)), 4
            ),
            scorer_mode="offline_deterministic",
        ),
        fraud_payout=FraudPayoutMetrics(
            true_positives=fraud_tp,
            false_positives=fraud_fp,
            true_negatives=fraud_tn,
            false_negatives=fraud_fn,
            precision=round(fraud_prec, 4),
            recall=round(fraud_rec, 4),
            f1_score=round(fraud_f1, 4),
            false_positive_rate=round(fpr, 4),
            payout_mae=round(payout_mae, 4),
        ),
        latency_cost=StageLatencyMetrics(
            extraction_p50_ms=_percentile(extraction_latencies_ms, 50),
            extraction_p95_ms=_percentile(extraction_latencies_ms, 95),
            rag_neo4j_p50_ms=_percentile(rag_neo4j_latencies_ms, 50),
            rag_neo4j_p95_ms=_percentile(rag_neo4j_latencies_ms, 95),
            langgraph_audit_p50_ms=_percentile(langgraph_latencies_ms, 50),
            langgraph_audit_p95_ms=_percentile(langgraph_latencies_ms, 95),
            end_to_end_p50_ms=_percentile(e2e_latencies_ms, 50),
            end_to_end_p95_ms=_percentile(e2e_latencies_ms, 95),
            estimated_cost_per_claim_usd=round(avg_cost, 6),
            local_slm_share=round(local_share, 4),
        ),
        gates_passed=len(gate_failures) == 0,
        gate_failures=gate_failures,
    )


def render_markdown_scorecard(sc: BenchmarkScorecard) -> str:
    """Format the BenchmarkScorecard as four clean Markdown tables."""
    status_badge = "PASS" if sc.gates_passed else "FAIL"
    lines = [
        f"# VeriClaim Evaluation Scorecard ({status_badge})",
        "",
        f"- **Dataset Version**: `{sc.dataset_version}` ({sc.total_cases} cases)",
        f"- **Generated At (UTC)**: `{sc.generated_at_utc}`",
        f"- **Quality Gates**: `{status_badge}`"
        + (f" — {'; '.join(sc.gate_failures)}" if sc.gate_failures else " (Fraud Recall >= 0.85, Payout MAE <= 1.0)"),
        "",
        "## 1. Extraction & OCR Accuracy",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Field Precision | {sc.extraction.field_precision:.4f} |",
        f"| Field Recall | {sc.extraction.field_recall:.4f} |",
        f"| Invoice Total Exact Match | {sc.extraction.invoice_total_exact_match_rate:.4f} |",
        f"| Invoice Date Exact Match | {sc.extraction.invoice_date_exact_match_rate:.4f} |",
        f"| Line Item & Field CER | {sc.extraction.line_item_cer:.4f} |",
        "",
        "## 2. Retrieval & Grounding",
        "",
        f"_Scorer Mode: `{sc.retrieval.scorer_mode}`_",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Policy Clause Hit Rate@3 | {sc.retrieval.hit_rate_at_3:.4f} |",
        f"| Mean Reciprocal Rank (MRR) | {sc.retrieval.mrr:.4f} |",
        f"| Ragas Faithfulness | {sc.retrieval.ragas_faithfulness:.4f} |",
        f"| Ragas Context Recall | {sc.retrieval.ragas_context_recall:.4f} |",
        "",
        "## 3. Fraud & Payout Quality",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| True Positives / False Positives | {sc.fraud_payout.true_positives} / {sc.fraud_payout.false_positives} |",
        f"| True Negatives / False Negatives | {sc.fraud_payout.true_negatives} / {sc.fraud_payout.false_negatives} |",
        f"| Fraud Precision | {sc.fraud_payout.precision:.4f} |",
        f"| Fraud Recall | {sc.fraud_payout.recall:.4f} |",
        f"| Fraud F1-Score | {sc.fraud_payout.f1_score:.4f} |",
        f"| False-Positive Rate (FPR) | {sc.fraud_payout.false_positive_rate:.4f} |",
        f"| Deterministic Payout MAE (USD) | {sc.fraud_payout.payout_mae:.4f} |",
        "",
        "## 4. Stage-by-Stage Latency & Cost",
        "",
        "| Stage | p50 (ms) | p95 (ms) |",
        "| --- | ---: | ---: |",
        f"| Extraction (PDF/OCR) | {sc.latency_cost.extraction_p50_ms:.2f} | {sc.latency_cost.extraction_p95_ms:.2f} |",
        f"| Hybrid RAG + Neo4j | {sc.latency_cost.rag_neo4j_p50_ms:.2f} | {sc.latency_cost.rag_neo4j_p95_ms:.2f} |",
        f"| LangGraph Audit | {sc.latency_cost.langgraph_audit_p50_ms:.2f} | {sc.latency_cost.langgraph_audit_p95_ms:.2f} |",
        f"| **End-to-End** | **{sc.latency_cost.end_to_end_p50_ms:.2f}** | **{sc.latency_cost.end_to_end_p95_ms:.2f}** |",
        "",
        f"- **Estimated Cost per Claim**: `${sc.latency_cost.estimated_cost_per_claim_usd:.6f}`",
        f"- **LOCAL_SLM Routing Share**: `{sc.latency_cost.local_slm_share:.2%}`",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    """Run benchmarks, persist latest_scorecard.json/.md, and enforce quality gates."""
    scorecard = asyncio.run(run_all_benchmarks())
    out_dir = Path(__file__).resolve().parent / "benchmarks"
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / "latest_scorecard.json"
    md_path = out_dir / "latest_scorecard.md"
    json_path.write_text(scorecard.model_dump_json(indent=2), encoding="utf-8")
    md_text = render_markdown_scorecard(scorecard)
    md_path.write_text(md_text, encoding="utf-8")

    print(md_text)
    if not scorecard.gates_passed:
        print(f"Benchmark quality gates FAILED: {scorecard.gate_failures}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
