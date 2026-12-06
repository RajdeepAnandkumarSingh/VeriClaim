import asyncio
import logging
import math
import re
from collections.abc import Sequence
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

import pymupdf
from qdrant_client import AsyncQdrantClient, models
from rank_bm25 import BM25Okapi

from app.core.config import Settings, get_settings
from app.schemas.extraction import PolicyChunk, PolicyClauseHit, PolicyIndexResult
from app.services.embeddings import (
    encode_texts_api_or_hash_sync,
    lightweight_rerank_pairs_sync,
)
from app.services.routing_cache import SemanticPolicyCache

logger = logging.getLogger(__name__)

_SECTION_HEADING_PATTERN = re.compile(
    r"^(?:"
    r"(?:Section|Article|Clause|Part|Exclusion|Schedule|Endorsement)\s+[A-Za-z0-9IVX.-]+"
    r"|\d+(?:\.\d+)*[.)]?\s+[A-Z][A-Za-z0-9\s,&/-]{2,80}"
    r"|[A-Z][A-Z0-9\s,&/-]{4,70}"
    r")(?:\s*[:\-–—].*)?$"
)
_EXCLUSION_CODE_PATTERN = re.compile(r"\b(?:EX|EXC)-\d+[A-Za-z0-9-]*\b", re.IGNORECASE)
_COVERAGE_LIMIT_PATTERN = re.compile(
    r"(?:limit|maximum|cap|up\s*to|coverage\s*of)\s*(?:of|:)?\s*[$₹€£]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_LEXICAL_TOKEN_PATTERN = re.compile(r"[a-z0-9]+(?:[-./][a-z0-9]+)*", re.IGNORECASE)
_DOLLAR_TOKEN_PATTERN = re.compile(r"[$₹€£]\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)")


class EmbeddingModelProtocol(Protocol):
    """Protocol for dense text embedding models (e.g., SentenceTransformer)."""

    def encode(
        self,
        sentences: list[str] | str,
        *,
        normalize_embeddings: bool = True,
    ) -> Sequence[Sequence[float]] | object:
        """Encode one or more text strings into dense embedding vectors."""
        ...


class CrossEncoderProtocol(Protocol):
    """Protocol for pairwise cross-encoder reranking models."""

    def predict(self, sentences: list[tuple[str, str]]) -> Sequence[float] | object:
        """Score query-document pairs for relevance."""
        ...


class _Bm25PolicyIndex:
    """In-memory BM25 lexical index paired with the exact indexed PolicyChunk list."""

    def __init__(self, chunks: Sequence[PolicyChunk]) -> None:
        self.chunks: list[PolicyChunk] = list(chunks)
        self.chunk_by_id: dict[str, PolicyChunk] = {
            chunk.chunk_id: chunk for chunk in self.chunks
        }
        tokenized_corpus = [
            tokenize_lexical(f"{chunk.section_heading}\n{chunk.text}")
            for chunk in self.chunks
        ]
        self.bm25: BM25Okapi | None = (
            BM25Okapi(tokenized_corpus) if tokenized_corpus else None
        )


def tokenize_lexical(text: str) -> list[str]:
    """Tokenize text while preserving statutory codes, hyphenated IDs, and amounts."""
    lowered = text.lower()
    tokens: list[str] = []

    for amount_match in _DOLLAR_TOKEN_PATTERN.findall(lowered):
        normalized_amount = amount_match.replace(",", "")
        tokens.append(normalized_amount)
        if "." in normalized_amount:
            tokens.append(normalized_amount.split(".", 1)[0])

    for match in _LEXICAL_TOKEN_PATTERN.findall(lowered):
        cleaned = match.strip(".-/")
        if not cleaned:
            continue
        compact = cleaned.replace(",", "")
        tokens.append(compact)
        if any(sep in compact for sep in ("-", ".", "/")):
            for sub in re.split(r"[-./]", compact):
                if sub:
                    tokens.append(sub)

    return tokens


def _parse_currency(raw: str | None) -> float | None:
    """Convert a formatted currency string into a float."""
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.]", "", raw.replace(",", ""))
    if not cleaned:
        return None
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def _is_section_heading(line: str) -> bool:
    """Return True when a line appears to be a policy section or exclusion heading."""
    stripped = line.strip()
    if not stripped or len(stripped) > 110:
        return False
    if _SECTION_HEADING_PATTERN.match(stripped):
        return True
    if stripped.endswith((".", "!", "?", ";", ",")):
        return False
    words = stripped.split()
    if not (1 <= len(words) <= 8):
        return False
    capitalized_words = sum(1 for word in words if word[0].isupper())
    return capitalized_words >= max(1, (len(words) + 1) // 2)


def _detect_exclusion(section_heading: str, text: str) -> bool:
    """Return True when the heading or body describes a policy exclusion."""
    combined = f"{section_heading}\n{text}".lower()
    if any(
        kw in combined
        for kw in ("exclusion", "excluded", "not covered", "void", "does not cover")
    ):
        return True
    return _EXCLUSION_CODE_PATTERN.search(combined) is not None


def _split_oversized_text(
    text: str,
    *,
    max_chunk_chars: int,
    overlap_chars: int,
) -> list[str]:
    """Split a long block into overlapping character windows on word boundaries."""
    cleaned = text.strip()
    if len(cleaned) <= max_chunk_chars:
        return [cleaned] if cleaned else []

    pieces: list[str] = []
    start = 0
    text_len = len(cleaned)
    while start < text_len:
        end = min(start + max_chunk_chars, text_len)
        if end < text_len:
            split_at = cleaned.rfind(" ", start + max_chunk_chars // 2, end)
            if split_at > start:
                end = split_at
        chunk_text = cleaned[start:end].strip()
        if chunk_text:
            pieces.append(chunk_text)
        if end >= text_len:
            break
        start = max(end - overlap_chars, start + 1)
    return pieces


def parse_policy_pdf_chunks(
    pdf_bytes: bytes,
    policy_id: str,
    *,
    max_chunk_chars: int = 800,
    overlap_chars: int = 100,
) -> tuple[int, list[PolicyChunk]]:
    """Parse POLICY_PDF bytes page-by-page into page-aware PolicyChunk records."""
    if not policy_id.strip():
        raise ValueError("policy_id must be a non-empty string.")

    chunks: list[PolicyChunk] = []
    global_chunk_index = 0

    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        page_count = len(doc)
        active_heading = "General Policy Terms"

        for page_number, page in enumerate(doc, start=1):
            raw_blocks = page.get_text("blocks")
            sorted_blocks = sorted(raw_blocks, key=lambda blk: (round(blk[1], 1), round(blk[0], 1)))
            page_text_blocks: list[str] = []
            for blk in sorted_blocks:
                block_text = str(blk[4]).strip()
                if block_text:
                    page_text_blocks.append(block_text)

            if not page_text_blocks:
                fallback_text = page.get_text("text").strip()
                if fallback_text:
                    page_text_blocks = [
                        part.strip()
                        for part in re.split(r"\n\s*\n", fallback_text)
                        if part.strip()
                    ]

            current_heading = active_heading if page_number > 1 else f"Page {page_number}"
            pending_segments: list[tuple[str, str]] = []

            for block in page_text_blocks:
                lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
                if not lines:
                    continue

                if _is_section_heading(lines[0]):
                    current_heading = lines[0][:120]
                    active_heading = current_heading
                    body_lines = lines[1:]
                    body_text = "\n".join(body_lines).strip() if body_lines else lines[0]
                else:
                    body_text = "\n".join(lines).strip()

                if not body_text:
                    continue

                if (
                    pending_segments
                    and pending_segments[-1][0] == current_heading
                    and len(pending_segments[-1][1]) + len(body_text) + 2 <= max_chunk_chars
                ):
                    prev_heading, prev_text = pending_segments[-1]
                    pending_segments[-1] = (prev_heading, f"{prev_text}\n\n{body_text}")
                else:
                    pending_segments.append((current_heading, body_text))

            for section_heading, segment_text in pending_segments:
                sub_chunks = _split_oversized_text(
                    segment_text,
                    max_chunk_chars=max_chunk_chars,
                    overlap_chars=overlap_chars,
                )
                for piece in sub_chunks:
                    limit_match = _COVERAGE_LIMIT_PATTERN.search(piece)
                    coverage_limit = (
                        _parse_currency(limit_match.group(1)) if limit_match else None
                    )
                    is_exclusion = _detect_exclusion(section_heading, piece)
                    chunk_id = str(
                        uuid5(
                            NAMESPACE_URL,
                            f"{policy_id}:p{page_number}:c{global_chunk_index}",
                        )
                    )
                    chunks.append(
                        PolicyChunk(
                            chunk_id=chunk_id,
                            policy_id=policy_id,
                            page_number=page_number,
                            section_heading=section_heading,
                            chunk_index=global_chunk_index,
                            text=piece,
                            coverage_limit=coverage_limit,
                            is_exclusion=is_exclusion,
                        )
                    )
                    global_chunk_index += 1

    return page_count, chunks


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[str]],
    *,
    rrf_k: int = 60,
) -> list[tuple[str, float]]:
    """Merge ranked ID sequences via Reciprocal Rank Fusion (1 / (k + rank))."""
    scores: dict[str, float] = {}
    for ranked_ids in ranked_lists:
        for rank, item_id in enumerate(ranked_ids, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + (1.0 / (rrf_k + rank))

    return sorted(scores.items(), key=lambda pair: pair[1], reverse=True)


def _sigmoid_score(raw_score: float) -> float:
    """Normalize an unbounded cross-encoder logit into [0.0, 1.0]."""
    if raw_score >= 60.0:
        return 1.0
    if raw_score <= -60.0:
        return 0.0
    normalized = 1.0 / (1.0 + math.exp(-raw_score))
    return round(min(max(normalized, 0.0), 1.0), 6)


def _to_float_vectors(raw_vectors: object) -> list[list[float]]:
    """Convert numpy/tensor/list embedding output into pure Python float lists."""
    if hasattr(raw_vectors, "tolist"):
        converted = raw_vectors.tolist()  # type: ignore[union-attr]
        return [[float(val) for val in row] for row in converted]
    return [[float(val) for val in row] for row in raw_vectors]  # type: ignore[union-attr]


def _to_float_scores(raw_scores: object) -> list[float]:
    """Convert numpy/tensor/list cross-encoder output into pure Python floats."""
    if hasattr(raw_scores, "tolist"):
        converted = raw_scores.tolist()  # type: ignore[union-attr]
        return [float(val) for val in converted]
    return [float(val) for val in raw_scores]  # type: ignore[union-attr]


def _load_sentence_transformer_sync(model_name: str) -> EmbeddingModelProtocol:
    """Load SentenceTransformer locally, falling back to offline HuggingFace cache."""
    from sentence_transformers import SentenceTransformer

    try:
        return SentenceTransformer(model_name, device="cpu")
    except (OSError, RuntimeError, ValueError):
        return SentenceTransformer(model_name, device="cpu", local_files_only=True)


def _load_cross_encoder_sync(model_name: str) -> CrossEncoderProtocol:
    """Load CrossEncoder locally, falling back to offline HuggingFace cache."""
    from sentence_transformers import CrossEncoder

    try:
        return CrossEncoder(model_name, device="cpu")
    except (OSError, RuntimeError, ValueError):
        return CrossEncoder(model_name, device="cpu", local_files_only=True)


def _bm25_search_sync(
    index: _Bm25PolicyIndex,
    query: str,
    limit: int,
) -> list[str]:
    """Rank policy chunks lexically using BM25Okapi and return ordered chunk_ids."""
    if index.bm25 is None or not index.chunks:
        return []
    query_tokens = tokenize_lexical(query)
    if not query_tokens:
        return []

    raw_scores = index.bm25.get_scores(query_tokens)
    scored_indices = [
        (idx, float(score))
        for idx, score in enumerate(raw_scores)
        if float(score) > 0.0
    ]
    scored_indices.sort(key=lambda pair: pair[1], reverse=True)
    return [index.chunks[idx].chunk_id for idx, _score in scored_indices[:limit]]


class PolicyRagService:
    """Page-aware Hybrid RAG service combining Qdrant dense vectors, BM25, RRF, and Cross-Encoder reranking.

    Prefers ``QDRANT_URL`` + ``QDRANT_API_KEY`` when ``QDRANT_URL`` is set
    (Qdrant Cloud), falling back to ``QDRANT_HOST:QDRANT_HTTP_PORT`` for local
    Docker.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        qdrant_client: AsyncQdrantClient | None = None,
        embedding_model: EmbeddingModelProtocol | None = None,
        reranker_model: CrossEncoderProtocol | None = None,
        semantic_cache: SemanticPolicyCache | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._owns_qdrant_client = qdrant_client is None
        if qdrant_client is not None:
            self._qdrant = qdrant_client
        elif self._settings.qdrant_cloud_url.strip():
            self._qdrant = AsyncQdrantClient(
                url=self._settings.qdrant_url,
                api_key=self._settings.qdrant_api_key.strip() or None,
            )
        else:
            self._qdrant = AsyncQdrantClient(url=self._settings.qdrant_url)
        self._collection_name = self._settings.qdrant_policy_collection
        self._embedding_model = embedding_model
        self._reranker_model = reranker_model
        self._bm25_indices: dict[str, _Bm25PolicyIndex] = {}
        self.last_cache_hit: bool = False
        self._owns_semantic_cache = semantic_cache is None and self._settings.semantic_cache_enabled
        self._semantic_cache: SemanticPolicyCache | None = (
            semantic_cache
            if semantic_cache is not None
            else (
                SemanticPolicyCache(
                    settings=self._settings,
                    embedding_model=embedding_model,
                    encode_fn=self._encode_texts_sync,
                )
                if self._settings.semantic_cache_enabled
                else None
            )
        )

    async def close(self) -> None:
        """Close the managed AsyncQdrantClient and SemanticPolicyCache connections if owned."""
        if self._owns_qdrant_client:
            await self._qdrant.close()
        if self._owns_semantic_cache and self._semantic_cache is not None:
            await self._semantic_cache.close()

    def _get_embedding_model_sync(self) -> EmbeddingModelProtocol:
        if self._embedding_model is None:
            self._embedding_model = _load_sentence_transformer_sync(
                self._settings.embedding_model_name
            )
        return self._embedding_model

    def _get_reranker_model_sync(self) -> CrossEncoderProtocol:
        if self._reranker_model is None:
            self._reranker_model = _load_cross_encoder_sync(
                self._settings.reranker_model_name
            )
        return self._reranker_model

    def _encode_texts_sync(self, texts: list[str]) -> list[list[float]]:
        if self._settings.use_api_embeddings:
            return encode_texts_api_or_hash_sync(texts, settings=self._settings)

        model = self._get_embedding_model_sync()
        raw = model.encode(texts, normalize_embeddings=True)
        return _to_float_vectors(raw)

    def _rerank_pairs_sync(self, pairs: list[tuple[str, str]]) -> list[float]:
        if self._settings.use_api_embeddings:
            return lightweight_rerank_pairs_sync(pairs, settings=self._settings)

        model = self._get_reranker_model_sync()
        raw = model.predict(pairs)
        return _to_float_scores(raw)

    async def _ensure_collection(self, vector_size: int) -> None:
        """Ensure the Qdrant vericlaim_policies collection exists with cosine distance."""
        exists = await self._qdrant.collection_exists(self._collection_name)
        if not exists:
            await self._qdrant.create_collection(
                collection_name=self._collection_name,
                vectors_config=models.VectorParams(
                    size=vector_size,
                    distance=models.Distance.COSINE,
                ),
            )
            try:
                await self._qdrant.create_payload_index(
                    collection_name=self._collection_name,
                    field_name="policy_id",
                    field_schema=models.PayloadSchemaType.KEYWORD,
                )
            except Exception as exc:  # noqa: BLE001
                # In-memory Qdrant clients do not require remote payload index creation.
                logger.debug("Skipping payload index creation on Qdrant client: %s", exc)

    async def _hydrate_bm25_from_qdrant(self, policy_id: str) -> _Bm25PolicyIndex | None:
        """Reconstruct a BM25 index from persisted Qdrant payloads if missing in memory."""
        if not await self._qdrant.collection_exists(self._collection_name):
            return None

        policy_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="policy_id",
                    match=models.MatchValue(value=policy_id),
                )
            ]
        )
        chunks: list[PolicyChunk] = []
        offset: int | str | None = None

        while True:
            records, next_offset = await self._qdrant.scroll(
                collection_name=self._collection_name,
                scroll_filter=policy_filter,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for record in records:
                if record.payload:
                    chunks.append(PolicyChunk.model_validate(record.payload))
            if next_offset is None:
                break
            offset = next_offset  # type: ignore[assignment]

        if not chunks:
            return None

        chunks.sort(key=lambda item: item.chunk_index)
        bm25_index = _Bm25PolicyIndex(chunks)
        self._bm25_indices[policy_id] = bm25_index
        return bm25_index

    async def index_policy(self, policy_id: str, pdf_bytes: bytes) -> PolicyIndexResult:
        """Chunk a POLICY_PDF page-by-page and build both Qdrant dense and BM25 sparse indices."""
        page_count, chunks = await asyncio.to_thread(
            parse_policy_pdf_chunks,
            pdf_bytes,
            policy_id,
        )
        if not chunks:
            self._bm25_indices[policy_id] = _Bm25PolicyIndex([])
            return PolicyIndexResult(
                policy_id=policy_id,
                collection_name=self._collection_name,
                page_count=page_count,
                chunks_indexed=0,
                chunks=[],
            )

        texts_to_embed = [f"{chunk.section_heading}\n{chunk.text}" for chunk in chunks]
        vectors = await asyncio.to_thread(self._encode_texts_sync, texts_to_embed)
        if len(vectors) != len(chunks):
            raise ValueError("Embedding count does not match chunk count.")

        await self._ensure_collection(len(vectors[0]))

        policy_filter = models.Filter(
            must=[
                models.FieldCondition(
                    key="policy_id",
                    match=models.MatchValue(value=policy_id),
                )
            ]
        )
        await self._qdrant.delete(
            collection_name=self._collection_name,
            points_selector=models.FilterSelector(filter=policy_filter),
        )

        points = [
            models.PointStruct(
                id=chunk.chunk_id,
                vector=vector,
                payload=chunk.model_dump(mode="python"),
            )
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        await self._qdrant.upsert(
            collection_name=self._collection_name,
            points=points,
            wait=True,
        )

        self._bm25_indices[policy_id] = _Bm25PolicyIndex(chunks)
        if self._semantic_cache is not None:
            await self._semantic_cache.invalidate_policy(policy_id)
        return PolicyIndexResult(
            policy_id=policy_id,
            collection_name=self._collection_name,
            page_count=page_count,
            chunks_indexed=len(chunks),
            chunks=chunks,
        )

    async def _dense_search(
        self,
        policy_id: str,
        query: str,
        limit: int,
    ) -> tuple[list[str], dict[str, PolicyChunk]]:
        """Run dense vector search against Qdrant filtered by policy_id."""
        if not await self._qdrant.collection_exists(self._collection_name):
            return [], {}

        query_vectors = await asyncio.to_thread(self._encode_texts_sync, [query])
        query_vector = query_vectors[0]

        response = await self._qdrant.query_points(
            collection_name=self._collection_name,
            query=query_vector,
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="policy_id",
                        match=models.MatchValue(value=policy_id),
                    )
                ]
            ),
            limit=limit,
            with_payload=True,
        )

        ranked_ids: list[str] = []
        chunk_map: dict[str, PolicyChunk] = {}
        for point in response.points:
            if not point.payload:
                continue
            chunk = PolicyChunk.model_validate(point.payload)
            ranked_ids.append(chunk.chunk_id)
            chunk_map[chunk.chunk_id] = chunk
        return ranked_ids, chunk_map

    async def _sparse_search(
        self,
        bm25_index: _Bm25PolicyIndex | None,
        query: str,
        limit: int,
    ) -> list[str]:
        """Run BM25 lexical search in a worker thread."""
        if bm25_index is None:
            return []
        return await asyncio.to_thread(_bm25_search_sync, bm25_index, query, limit)

    async def retrieve_policy_clauses(
        self,
        policy_id: str,
        query: str,
        top_k: int = 5,
    ) -> list[PolicyClauseHit]:
        """Retrieve policy clauses via Redis semantic cache, or parallel Qdrant + BM25 + RRF + reranking."""
        self.last_cache_hit = False
        if top_k <= 0 or not query.strip():
            return []

        if self._semantic_cache is not None:
            cache_result = await self._semantic_cache.lookup(
                policy_id,
                query,
                top_k=top_k,
            )
            if cache_result.cache_hit:
                self.last_cache_hit = True
                return cache_result.hits

        bm25_index = self._bm25_indices.get(policy_id)
        if bm25_index is None:
            bm25_index = await self._hydrate_bm25_from_qdrant(policy_id)

        candidate_limit = max(top_k * 4, 20)
        (dense_ids, dense_chunks), sparse_ids = await asyncio.gather(
            self._dense_search(policy_id, query, candidate_limit),
            self._sparse_search(bm25_index, query, candidate_limit),
        )

        chunk_lookup: dict[str, PolicyChunk] = {}
        if bm25_index is not None:
            chunk_lookup.update(bm25_index.chunk_by_id)
        chunk_lookup.update(dense_chunks)

        if not dense_ids and not sparse_ids:
            return []

        fused = reciprocal_rank_fusion(
            [dense_ids, sparse_ids],
            rrf_k=self._settings.policy_rrf_k,
        )
        rerank_limit = max(top_k * 3, 15)
        candidate_chunks: list[tuple[PolicyChunk, float]] = []
        for chunk_id, rrf_score in fused[:rerank_limit]:
            chunk = chunk_lookup.get(chunk_id)
            if chunk is not None:
                candidate_chunks.append((chunk, rrf_score))

        if not candidate_chunks:
            return []

        pairs = [
            (query, f"{chunk.section_heading}\n{chunk.text}")
            for chunk, _rrf_score in candidate_chunks
        ]
        raw_rerank_scores = await asyncio.to_thread(self._rerank_pairs_sync, pairs)
        if len(raw_rerank_scores) != len(candidate_chunks):
            raise ValueError("Cross-encoder score count does not match candidate count.")

        scored_hits = [
            (chunk, float(rerank_score), rrf_score)
            for (chunk, rrf_score), rerank_score in zip(
                candidate_chunks, raw_rerank_scores, strict=True
            )
        ]
        scored_hits.sort(key=lambda item: (item[1], item[2]), reverse=True)

        hits = [
            PolicyClauseHit(
                clause_id=chunk.chunk_id,
                policy_id=chunk.policy_id,
                page_number=chunk.page_number,
                section_title=chunk.section_heading,
                clause_text=chunk.text,
                coverage_limit=chunk.coverage_limit,
                relevance_score=_sigmoid_score(rerank_score),
                is_exclusion=chunk.is_exclusion,
            )
            for chunk, rerank_score, _rrf_score in scored_hits[:top_k]
        ]
        if self._semantic_cache is not None and hits:
            await self._semantic_cache.store(policy_id, query, hits)
        return hits


async def retrieve_policy_clauses(
    policy_id: str,
    query: str,
    top_k: int = 5,
    *,
    service: PolicyRagService | None = None,
) -> list[PolicyClauseHit]:
    """Convenience entrypoint delegating hybrid policy retrieval to PolicyRagService."""
    if service is not None:
        return await service.retrieve_policy_clauses(policy_id, query, top_k=top_k)

    managed_service = PolicyRagService()
    try:
        return await managed_service.retrieve_policy_clauses(policy_id, query, top_k=top_k)
    finally:
        await managed_service.close()
