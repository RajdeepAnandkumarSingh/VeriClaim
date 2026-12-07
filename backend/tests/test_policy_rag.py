import math
import re
from collections.abc import Sequence

import pymupdf
import pytest
from qdrant_client import AsyncQdrantClient

import app.services.policy_rag as policy_rag_module
from app.core.config import Settings
from app.schemas.extraction import PolicyClauseHit
from app.services.policy_rag import (
    PolicyRagService,
    parse_policy_pdf_chunks,
    reciprocal_rank_fusion,
    retrieve_policy_clauses,
    tokenize_lexical,
)


def _make_multipage_policy_pdf() -> bytes:
    """Generate a 4-page sample POLICY_PDF with distinct headings, codes, and limits."""
    doc = pymupdf.open()
    pages_content = [
        (
            "Section 1 Declarations & Deductible",
            (
                "Policy Number: POL-AUTO-2026-01.\n"
                "Standard Collision Deductible is $1,500 per occurrence under "
                "Section 14(b) of the Motor Vehicle Insurance Act."
            ),
        ),
        (
            "Section 2 Collision & Comprehensive Coverage",
            (
                "Covers physical impact damage to front bumper, windshield, and "
                "headlight assemblies up to a maximum limit of $35,000 per claim."
            ),
        ),
        (
            "Section 3 Statutory Exclusions",
            (
                "Exclusion Code EX-402: Pre-existing rust, mechanical wear and tear, "
                "and commercial rideshare operation without Endorsement R-9 are "
                "strictly excluded and not covered."
            ),
        ),
        (
            "Section 4 Roadside & Rental Reimbursement",
            (
                "Emergency towing is covered up to a limit of $500 per incident and "
                "rental car reimbursement is capped at $50 per day for up to 10 days."
            ),
        ),
    ]

    for heading, body in pages_content:
        page = doc.new_page(width=595, height=842)
        page.insert_text((40, 60), heading, fontsize=13)
        page.insert_text((40, 95), body, fontsize=10)

    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_secondary_policy_pdf() -> bytes:
    """Generate a second policy PDF to verify strict policy_id filtering in Qdrant."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((40, 60), "Section 1 Health Deductible", fontsize=13)
    page.insert_text(
        (40, 95),
        "Exclusion Code EX-999: Cosmetic dental procedures are excluded. Deductible is $250.",
        fontsize=10,
    )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


class _DeterministicKeywordEmbedder:
    """Offline dense embedding test double preserving semantic keyword similarity."""

    _CONCEPTS: tuple[tuple[str, ...], ...] = (
        ("deductible", "1500", "14", "declarations", "act", "statutory"),
        ("collision", "bumper", "windshield", "headlight", "35000", "impact"),
        ("exclusion", "ex-402", "ex", "402", "rust", "wear", "rideshare", "r-9"),
        ("towing", "roadside", "rental", "500", "reimbursement"),
        ("health", "dental", "cosmetic", "ex-999", "250"),
    )

    def encode(
        self,
        sentences: list[str] | str,
        *,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        texts = [sentences] if isinstance(sentences, str) else list(sentences)
        vectors: list[list[float]] = []
        for text in texts:
            lowered = text.lower()
            vec = [0.05] * len(self._CONCEPTS)
            for idx, keywords in enumerate(self._CONCEPTS):
                hits = sum(1.0 for kw in keywords if kw in lowered)
                vec[idx] += hits
            if normalize_embeddings:
                norm = math.sqrt(sum(v * v for v in vec)) or 1.0
                vec = [v / norm for v in vec]
            vectors.append(vec)
        return vectors


class _DeterministicCrossEncoder:
    """Offline pairwise cross-encoder test double scoring query-clause token overlap."""

    def predict(self, sentences: list[tuple[str, str]]) -> Sequence[float]:
        scores: list[float] = []
        for query, doc_text in sentences:
            q_tokens = set(tokenize_lexical(query))
            d_tokens = set(tokenize_lexical(doc_text))
            overlap = len(q_tokens & d_tokens)
            # Boost exact phrase/code matches like EX-402 or 1500.
            exact_codes = re.findall(r"\b(?:ex-\d+|\$?[0-9,]+)\b", query.lower())
            code_bonus = sum(
                3.0 for code in exact_codes if code.lstrip("$").replace(",", "") in doc_text.lower().replace(",", "")
            )
            scores.append(-2.0 + overlap * 1.5 + code_bonus)
        return scores


def test_page_aware_chunking_preserves_page_numbers_and_headings() -> None:
    """Verify PyMuPDF page-by-page parsing preserves exact page_number, section_heading, and policy_id."""
    pdf_bytes = _make_multipage_policy_pdf()
    page_count, chunks = parse_policy_pdf_chunks(pdf_bytes, policy_id="POL-AUTO-2026-01")

    assert page_count == 4
    assert len(chunks) == 4
    assert [chunk.page_number for chunk in chunks] == [1, 2, 3, 4]
    assert all(chunk.policy_id == "POL-AUTO-2026-01" for chunk in chunks)
    assert chunks[0].section_heading == "Section 1 Declarations & Deductible"
    assert chunks[1].section_heading == "Section 2 Collision & Comprehensive Coverage"
    assert chunks[1].coverage_limit == 35000.0
    assert chunks[2].section_heading == "Section 3 Statutory Exclusions"
    assert chunks[2].is_exclusion is True
    assert chunks[3].section_heading == "Section 4 Roadside & Rental Reimbursement"
    assert chunks[3].coverage_limit == 500.0


def test_reciprocal_rank_fusion_and_lexical_tokenizer() -> None:
    """Verify RRF (k=60) consensus ranking and statutory/code lexical tokenization."""
    tokens = tokenize_lexical("Exclusion Code EX-402 and Deductible $1,500 under Section 14(b)")
    assert "ex-402" in tokens
    assert "1500" in tokens
    assert "14" in tokens

    fused = reciprocal_rank_fusion(
        [
            ["chunk-a", "chunk-b", "chunk-c"],
            ["chunk-b", "chunk-d", "chunk-a"],
        ],
        rrf_k=60,
    )
    score_map = dict(fused)
    assert math.isclose(score_map["chunk-a"], (1.0 / 61.0) + (1.0 / 63.0))
    assert math.isclose(score_map["chunk-b"], (1.0 / 62.0) + (1.0 / 61.0))
    assert fused[0][0] == "chunk-b"


@pytest.mark.asyncio
async def test_api_embedding_mode_skips_local_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        use_api_embeddings=True,
        api_embedding_dimensions=2,
        semantic_cache_enabled=False,
    )
    qdrant_client = AsyncQdrantClient(location=":memory:")
    service = PolicyRagService(settings=settings, qdrant_client=qdrant_client)
    encoded_settings: list[Settings] = []
    reranked_settings: list[Settings] = []

    def fake_encode(texts: list[str], *, settings: Settings) -> list[list[float]]:
        encoded_settings.append(settings)
        return [[1.0, 0.0] for _ in texts]

    def fake_rerank(
        pairs: list[tuple[str, str]], *, settings: Settings
    ) -> list[float]:
        reranked_settings.append(settings)
        return [0.5 for _ in pairs]

    def fail_local_load(_model_name: str) -> object:
        pytest.fail("API embedding mode must not load local transformer models.")

    monkeypatch.setattr(
        policy_rag_module, "encode_texts_api_or_hash_sync", fake_encode
    )
    monkeypatch.setattr(
        policy_rag_module, "lightweight_rerank_pairs_sync", fake_rerank
    )
    monkeypatch.setattr(
        policy_rag_module, "_load_sentence_transformer_sync", fail_local_load
    )
    monkeypatch.setattr(
        policy_rag_module, "_load_cross_encoder_sync", fail_local_load
    )

    try:
        assert service._encode_texts_sync(["policy clause"]) == [[1.0, 0.0]]
        assert service._rerank_pairs_sync([("query", "clause")]) == [0.5]
        assert encoded_settings == [settings]
        assert reranked_settings == [settings]
    finally:
        await qdrant_client.close()


@pytest.mark.asyncio
async def test_policy_rag_hybrid_retrieval_exact_page_citations() -> None:
    """Index multi-page policy PDF into Qdrant + BM25 and verify exact page retrieval."""
    settings = Settings(_env_file=None, qdrant_policy_collection="vericlaim_policies")
    qdrant_client = AsyncQdrantClient(location=":memory:")
    service = PolicyRagService(
        settings=settings,
        qdrant_client=qdrant_client,
        embedding_model=_DeterministicKeywordEmbedder(),
        reranker_model=_DeterministicCrossEncoder(),
    )

    try:
        primary_pdf = _make_multipage_policy_pdf()
        secondary_pdf = _make_secondary_policy_pdf()

        index_result = await service.index_policy("POL-AUTO-2026-01", primary_pdf)
        await service.index_policy("POL-HEALTH-2026-99", secondary_pdf)

        assert index_result.policy_id == "POL-AUTO-2026-01"
        assert index_result.collection_name == "vericlaim_policies"
        assert index_result.page_count == 4
        assert index_result.chunks_indexed == 4
        assert await qdrant_client.collection_exists("vericlaim_policies")

        # 1. Exact exclusion code query -> must hit Page 3
        exclusion_hits: list[PolicyClauseHit] = await retrieve_policy_clauses(
            "POL-AUTO-2026-01",
            "EX-402 commercial rideshare wear and tear exclusion",
            top_k=2,
            service=service,
        )
        assert len(exclusion_hits) == 2
        assert exclusion_hits[0].policy_id == "POL-AUTO-2026-01"
        assert exclusion_hits[0].page_number == 3
        assert exclusion_hits[0].is_exclusion is True
        assert "EX-402" in exclusion_hits[0].clause_text
        assert 0.0 <= exclusion_hits[0].relevance_score <= 1.0

        # 2. Exact statutory / deductible amount query -> must hit Page 1
        deductible_hits = await service.retrieve_policy_clauses(
            "POL-AUTO-2026-01",
            "Section 14(b) $1,500 deductible",
            top_k=2,
        )
        assert deductible_hits[0].page_number == 1
        assert "$1,500" in deductible_hits[0].clause_text

        # 3. Semantic collision bumper repair query -> must hit Page 2
        collision_hits = await service.retrieve_policy_clauses(
            "POL-AUTO-2026-01",
            "front bumper and headlight impact repair limit",
            top_k=2,
        )
        assert collision_hits[0].page_number == 2
        assert collision_hits[0].coverage_limit == 35000.0

        # 4. Hydration path: clear in-memory BM25 cache and ensure Qdrant scroll restores it
        service._bm25_indices.clear()
        towing_hits = await service.retrieve_policy_clauses(
            "POL-AUTO-2026-01",
            "emergency towing and rental car reimbursement",
            top_k=2,
        )
        assert towing_hits[0].page_number == 4
        assert all(hit.policy_id == "POL-AUTO-2026-01" for hit in towing_hits)
    finally:
        await qdrant_client.close()
