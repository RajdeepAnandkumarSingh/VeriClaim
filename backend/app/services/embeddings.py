import hashlib
import logging
import math
import re
from collections.abc import Sequence

from google import genai
from google.genai import types

from app.core.config import Settings

logger = logging.getLogger(__name__)

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")


def _l2_normalize(vector: Sequence[float]) -> list[float]:
    """Return an L2-normalized copy of a vector (or zeros if norm is zero)."""
    norm_sq = sum(val * val for val in vector)
    if norm_sq <= 0.0:
        return [0.0 for _ in vector]
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [float(val) * inv_norm for val in vector]


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def deterministic_hash_embed(
    texts: Sequence[str],
    *,
    dimensions: int = 384,
) -> list[list[float]]:
    """Compute deterministic L2-normalized feature-hashed embeddings without PyTorch."""
    if dimensions <= 0:
        raise ValueError("Embedding dimensions must be positive.")

    vectors: list[list[float]] = []
    for text in texts:
        vec = [0.0] * dimensions
        tokens = _TOKEN_PATTERN.findall(text.lower())
        features = list(tokens)
        if len(tokens) >= 2:
            features.extend(
                f"{tokens[idx]}_{tokens[idx + 1]}" for idx in range(len(tokens) - 1)
            )
        for feature in features:
            digest = hashlib.sha256(feature.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % dimensions
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[bucket] += sign
        vectors.append(_l2_normalize(vec))
    return vectors


def encode_texts_api_or_hash_sync(
    texts: Sequence[str],
    *,
    settings: Settings,
) -> list[list[float]]:
    """Embed texts via Gemini Embeddings API, falling back to deterministic hash embeddings."""
    if not texts:
        return []

    dimensions = settings.api_embedding_dimensions
    api_key = settings.gemini_api_key.strip()
    if api_key:
        try:
            client = genai.Client(api_key=api_key)
            response = client.models.embed_content(
                model=settings.gemini_embedding_model,
                contents=list(texts),
                config=types.EmbedContentConfig(output_dimensionality=dimensions),
            )
            embeddings = getattr(response, "embeddings", None) or []
            vectors = [
                _l2_normalize([float(val) for val in (getattr(emb, "values", None) or [])])
                for emb in embeddings
            ]
            if len(vectors) == len(texts) and all(len(v) == dimensions for v in vectors):
                return vectors
            logger.warning(
                "Gemini embed_content returned unexpected shape (%d vectors for %d texts); "
                "falling back to deterministic hash embeddings.",
                len(vectors),
                len(texts),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Gemini API embedding failed (%s); falling back to deterministic hash embeddings.",
                exc,
            )

    return deterministic_hash_embed(texts, dimensions=dimensions)


def lightweight_rerank_pairs_sync(
    pairs: Sequence[tuple[str, str]],
    *,
    settings: Settings,
) -> list[float]:
    """Score (query, document) pairs using lightweight cosine + lexical overlap without PyTorch."""
    if not pairs:
        return []

    unique_queries: list[str] = []
    seen_queries: set[str] = set()
    docs: list[str] = []
    for query, doc in pairs:
        if query not in seen_queries:
            seen_queries.add(query)
            unique_queries.append(query)
        docs.append(doc)

    all_texts = unique_queries + docs
    all_vectors = encode_texts_api_or_hash_sync(all_texts, settings=settings)
    query_vectors = {
        query: vec for query, vec in zip(unique_queries, all_vectors[: len(unique_queries)], strict=True)
    }
    doc_vectors = all_vectors[len(unique_queries) :]

    scores: list[float] = []
    for (query, doc), doc_vec in zip(pairs, doc_vectors, strict=True):
        q_vec = query_vectors[query]
        cos_score = _cosine_similarity(q_vec, doc_vec)
        q_tokens = set(_TOKEN_PATTERN.findall(query.lower()))
        d_tokens = set(_TOKEN_PATTERN.findall(doc.lower()))
        lexical_recall = (
            len(q_tokens & d_tokens) / len(q_tokens) if q_tokens else 0.0
        )
        # Scale into logit-like range suitable for _sigmoid_score
        scores.append((cos_score * 4.0) + (lexical_recall * 4.0) - 1.0)
    return scores
