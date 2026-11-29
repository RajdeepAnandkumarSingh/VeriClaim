---
trigger: always_on
---

# VeriClaim Mandatory Engineering Standards

These rules are mandatory for all tasks, code edits, scripts, and infrastructure changes in the VeriClaim workspace.

## 1. Python Runtime & Strict Type Hints
- Target **Python 3.11+**.
- Use strict, complete type annotations on all functions, methods, async coroutines, class fields, and return values (including `-> None`).
- Prefer `collections.abc` types (`Sequence`, `Mapping`, `AsyncIterator`), PEP 604 unions (`X | Y`), and typed `Enum` / `Literal` / `NewType` constructs.
- Avoid `Any` unless explicitly justified and documented; code must pass strict static type checking.

## 2. Package & Environment Management (`uv`)
- Use **`uv`** exclusively for Python package management, lockfiles (`uv.lock`), virtual environments, and running tools (`uv add`, `uv sync`, `uv run pytest`, etc.).
- Do not use `pip`, `pipenv`, or `poetry` workflows or hardcode global Python paths.

## 3. I/O Contracts (Pydantic v2 `BaseModel`)
- Every external and inter-module I/O boundary (HTTP API requests/responses, service inputs/outputs, worker job payloads, agent state/results, MCP tool arguments/returns, and eval records) MUST be modeled with **Pydantic v2 `BaseModel`** (`pydantic>=2.0`).
- Use Pydantic v2 idioms (`model_validate`, `model_dump`, `Field`, `ConfigDict`, `field_validator`, `model_validator`). Never use deprecated Pydantic v1 APIs (`.dict()`, `.parse_obj()`, `class Config:`).
- Do not pass raw untyped `dict[str, Any]` payloads across service, API, agent, or MCP boundaries.

## 4. Asynchronous I/O (`async`/`await`)
- All **database**, **HTTP**, and **S3 / object storage** operations MUST use `async`/`await` with async-native drivers/clients (e.g., `sqlalchemy[asyncio]` / `asyncpg`, `httpx.AsyncClient`, `aioboto3` / async S3 clients).
- Never call blocking synchronous I/O (`requests`, `urllib`, `boto3` sync calls, blocking `time.sleep`, or sync DB drivers) inside async code paths.

## 5. Configuration & Secrets (`pydantic-settings`)
- All application and worker configuration MUST be loaded from `.env` / environment variables using **`pydantic-settings`** (`BaseSettings`, `SettingsConfigDict`).
- **Zero hardcoded secrets**: Never hardcode API keys, passwords, tokens, connection strings with credentials, or private keys in source files, tests, or infra configs. Use `.env.example` with safe placeholder values and keep `.env` gitignored.

## 6. Local-First Open-Source Defaults
- Default all infrastructure, databases, object storage, queues, LLM/embedding endpoints, and observability to **local-first open-source** tools (e.g., PostgreSQL, Redis, MinIO for S3, local Docker Compose, Prometheus/Grafana, OpenTelemetry) so VeriClaim runs out of the box on a local developer machine without proprietary cloud dependencies.
- Keep cloud/hosted providers optional and swappable behind clean config and interface abstractions.

## 7. Testing (`pytest`)
- Every new Python module under `backend/app/` (and eval/tooling modules where applicable) MUST have corresponding **`pytest` unit and/or integration tests** in `backend/tests/`.
- Use `pytest-asyncio` for testing async functions, endpoints, workers, agents, and MCP servers, and use mocked/local-first test doubles where external services are not running.
- Run the relevant `pytest` suite after edits and ensure all tests pass before completing any task.
