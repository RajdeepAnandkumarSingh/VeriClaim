# ADR-001: Hybrid Qdrant + BM25 + Neo4j GraphRAG over Vector-Only RAG

## Status
Accepted

## Context
VeriClaim verifies insurance and warranty claims against multi-page policy PDFs (`POLICY_PDF`) while simultaneously detecting cross-claim fraud rings (reused damage photos, shared vendor tax IDs/phones, and repeat claimants). Pure dense vector RAG struggles with two critical requirements:
1. **Exact statutory & numeric recall**: Dense embeddings frequently miss exact deductible amounts (`$500`), policy section codes, or exclusion identifiers.
2. **Multi-hop relational fraud detection**: Vector similarity cannot traverse relationships like `(:Claim)-[:BILLED_BY]->(:Vendor)<-[:BILLED_BY]-(:Claim)` or compute perceptual-hash Hamming distances across historical claims.

## Decision
We combine:
1. **Page-Aware Hybrid Policy RAG (`backend/app/services/policy_rag.py`)**:
   - Qdrant (`vericlaim_policies` collection) with `all-MiniLM-L6-v2` dense vectors for semantic coverage matching.
   - In-memory BM25 (`rank_bm25`) lexical index over the exact same page-aware chunks (`page_number`, `section_heading`, `policy_id`).
   - Reciprocal Rank Fusion (`k=60`) followed by `cross-encoder/ms-marco-MiniLM-L-6-v2` reranking.
   - Redis semantic query caching (`SemanticPolicyCache`, cosine similarity `>= 0.92`) to drop repeat policy lookup latency below 50ms.
2. **Neo4j Evidence Graph (`backend/app/services/evidence_graph.py`)**:
   - Models `(:Claim)`, `(:Claimant)`, `(:Vendor)`, `(:ImageHash)`, `(:DamagedPart)`, `(:InvoiceItem)`, and `(:PolicyClause)`.
   - Executes Cypher queries for perceptual hash reuse (`Hamming distance <= 5`) and vendor/claimant collusion.

## Consequences
- **Positive**: Exact page citations with high recall on statutory terms and deterministic multi-hop fraud ring detection.
- **Trade-off**: Higher operational footprint (Qdrant + Neo4j + Redis) mitigated locally via Docker Compose and in-memory test doubles for CI.
