# VeriClaim Engineering Guidelines

## Repository Structure

- `backend/app/api/` — FastAPI routers, dependencies, and HTTP/WebSocket endpoints
- `backend/app/core/` — `pydantic-settings` configuration, logging, security, and shared utilities
- `backend/app/models/` — Async persistence/ORM models
- `backend/app/schemas/` — Pydantic v2 `BaseModel` request, response, and domain I/O contracts
- `backend/app/services/` — Async business logic, database/HTTP/S3 integrations
- `backend/app/workers/` — Background task workers and async job handlers
- `backend/app/agents/` — AI agent definitions, orchestration, and structured I/O
- `backend/app/mcp_servers/` — Model Context Protocol (MCP) server implementations
- `backend/tests/` — `pytest` unit and integration test suites mirroring `backend/app/`
- `evals/datasets/` — Evaluation datasets and fixtures
- `evals/benchmarks/` — Evaluation runners, metrics, and benchmark scripts
- `infra/docker/` — Dockerfiles and local Docker Compose stacks
- `infra/k8s/` — Kubernetes manifests and deployment configs
- `infra/grafana/` — Grafana dashboards, datasources, and provisioning configs
- `frontend/` — Frontend web application

## Mandatory Engineering Rules

All contributions and agent tasks in this repository MUST adhere to the rules in [`.agents/rules/standards.md`](.agents/rules/standards.md):

1. **Python 3.11+ with strict type hints**: Every function, method, class attribute, and module interface must be strictly typed.
2. **`uv` for package management**: Use `uv` for dependency resolution, virtual environments, and command execution (`uv sync`, `uv add`, `uv run`).
3. **Pydantic v2 `BaseModel` for all I/O contracts**: Define explicit Pydantic v2 `BaseModel` schemas for all API, service, worker, agent, and MCP tool inputs and outputs.
4. **`async`/`await` for all I/O**: Use non-blocking `async`/`await` for every database, HTTP, and S3/object-storage call.
5. **`pydantic-settings` for `.env` configuration**: Load all environment configuration through `pydantic-settings` `BaseSettings` subclasses with **zero hardcoded secrets**.
6. **Local-first open-source defaults**: Prefer open-source, self-hostable defaults that work locally without mandatory proprietary cloud services.
7. **`pytest` tests for every new module**: Add unit and integration tests under `backend/tests/` for every new module or feature.
