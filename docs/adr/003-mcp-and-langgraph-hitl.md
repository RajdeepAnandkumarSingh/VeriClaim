# ADR-003: MCP Tool Boundaries + PostgreSQL-Checkpointed LangGraph HITL over Direct Function Calls

## Status
Accepted

## Context
Autonomous claims agents need to query Neo4j fraud graphs, verify EXIF timelines, calculate payouts, and write immutable settlement records. Allowing an agent loop to call raw database/storage functions directly creates auditability gaps, weakens input validation, and risks duplicate settlement writes on retries. Additionally, high-risk or high-value claims (`fraud_score >= 0.65`, `eligible_payout >= $25,000`, or prompt-injection detection) cannot be auto-settled without human adjuster sign-off.

## Decision
1. **Standardized MCP Tool Servers (`backend/app/mcp_servers/`)**:
   - `claims_forensics_server.py` and `payout_ledger_server.py` expose auditable tools via the official `mcp` SDK (`MCPServer`).
   - Every tool enforces strict Pydantic v2 validation, returns structured error codes (`ERR_DUPLICATE_SETTLEMENT`, `ERR_MISSING_ARTIFACT`, `ERR_GRAPH_UNAVAILABLE`, `ERR_VALIDATION`), and enforces `(claim_id + step_id)` idempotency keys on `record_provisional_settlement`.
2. **Cyclic LangGraph Workflow with PostgreSQL Checkpointing (`backend/app/agents/claim_graph.py`)**:
   - Implements a cyclic Corrective RAG (CRAG) loop (`policy_retrieval_node -> crag_grader_node -> query_rewrite_node`).
   - Uses LangGraph native `interrupt()` in `hitl_gate_node` backed by `AsyncPostgresSaver` (`thread_id = claim_id`), pausing execution at `AWAITING_HUMAN_REVIEW` and resuming cleanly via `Command(resume=...)` from `POST /api/v1/claims/{claim_id}/review`.

## Consequences
- **Positive**: Idempotent, tamper-evident settlement ledger (`SHA-256` record hash), crash-safe HITL pause/resume across worker restarts, and clean separation between agent reasoning and external side effects.
- **Trade-off**: Requires managing PostgreSQL checkpointer tables alongside application ORM models.
