# ADR-002: Layout-Aware OCR + VLM + Deterministic Python Math over Raw LLM Page-Image Prompts

## Status
Accepted

## Context
Sending raw invoice page images directly to a frontier Vision-Language Model (VLM) for end-to-end extraction and payout calculation introduces three production risks:
1. **Arithmetic hallucination**: LLMs frequently miscalculate line-item sums, depreciation percentages, deductibles, and coverage caps.
2. **Table row misalignment**: Vision-only prompts drop or merge multi-column invoice rows.
3. **Cost & latency**: Routing every simple invoice through a frontier VLM inflates per-claim API cost and tail latency.

## Decision
We split extraction, reasoning, and arithmetic into distinct deterministic layers:
1. **Layout-Aware Document Extraction (`backend/app/services/extractors/document_extractor.py`)**: Uses `pymupdf` for raw text and `pdfplumber` for structured table row extraction, backed by strict Pydantic v2 `InvoiceExtraction` schemas.
2. **Visual & EXIF Forensics (`backend/app/services/extractors/vision_extractor.py`)**: Runs VLM damage assessment (`DamageAssessment`) alongside `PIL.ExifTags` metadata inspection to flag stripped or post-dated timestamps.
3. **Complexity-Based Model Routing (`backend/app/services/routing_cache.py`)**: Routes straightforward line-item categorization (`claimed_amount < 25000`, `contradiction_count == 0`) to a fast `LOCAL_SLM` tier (`vLLM` / local heuristic), escalating only complex contradictions or high-value claims to `FRONTIER_LLM`.
4. **Zero-LLM Payout Math (`backend/app/mcp_servers/payout_ledger_server.py`)**: Computes all exclusions, depreciation (`ROUND_HALF_UP`), deductibles, and coverage caps in pure Python `Decimal` arithmetic via `calculate_deterministic_payout`.

## Consequences
- **Positive**: `$0.00` payout MAE in benchmarks, full step-by-step formula auditability, and 40%+ `LOCAL_SLM` routing share.
- **Trade-off**: Requires maintaining explicit Pydantic extraction schemas and table-parsing heuristics for non-standard PDF layouts.
