# VeriClaim Evaluation Scorecard (PASS)

- **Dataset Version**: `1.0.0` (30 cases)
- **Generated At (UTC)**: `2026-11-28T20:13:18.539809+00:00`
- **Quality Gates**: `PASS` (Fraud Recall >= 0.85, Payout MAE <= 1.0)

## 1. Extraction & OCR Accuracy

| Metric | Value |
| --- | ---: |
| Field Precision | 1.0000 |
| Field Recall | 1.0000 |
| Invoice Total Exact Match | 1.0000 |
| Invoice Date Exact Match | 1.0000 |
| Line Item & Field CER | 0.0000 |

## 2. Retrieval & Grounding

_Scorer Mode: `offline_deterministic`_

| Metric | Value |
| --- | ---: |
| Policy Clause Hit Rate@3 | 1.0000 |
| Mean Reciprocal Rank (MRR) | 1.0000 |
| Ragas Faithfulness | 1.0000 |
| Ragas Context Recall | 0.7369 |

## 3. Fraud & Payout Quality

| Metric | Value |
| --- | ---: |
| True Positives / False Positives | 18 / 0 |
| True Negatives / False Negatives | 12 / 0 |
| Fraud Precision | 1.0000 |
| Fraud Recall | 1.0000 |
| Fraud F1-Score | 1.0000 |
| False-Positive Rate (FPR) | 0.0000 |
| Deterministic Payout MAE (USD) | 0.0000 |

## 4. Stage-by-Stage Latency & Cost

| Stage | p50 (ms) | p95 (ms) |
| --- | ---: | ---: |
| Extraction (PDF/OCR) | 27.17 | 35.77 |
| Hybrid RAG + Neo4j | 3.85 | 6.32 |
| LangGraph Audit | 27.88 | 43.65 |
| **End-to-End** | **61.97** | **77.10** |

- **Estimated Cost per Claim**: `$0.002780`
- **LOCAL_SLM Routing Share**: `40.00%`
