# hugegraph-mcp AGENTS.md

Module-specific guidance for AI agents. Root `../AGENTS.md` still applies; this file only adds rules that matter inside `hugegraph-mcp`.

## Module Focus

- This module owns the FastMCP server, transport/auth middleware, tool/resource/prompt contracts, read budgets, artifact storage, and durable write confirmation.
- `hugegraph-python-client` is the HugeGraph access boundary. Prefer adapting MCP-side code unless the client contract itself must change.
- See [docs/architecture.md](docs/architecture.md) for current capability boundaries and durable outcome semantics; do not duplicate long architecture prose here.

## Non-Negotiable Invariants

- **Auth, scope, and probe isolation**: Server-level tenant allowlists, required OAuth scopes, and read-only gates apply uniformly across tools, resources, and prompts regardless of `HUGEGRAPH_MCP_GRAPH_ROUTES`. When `HUGEGRAPH_MCP_GRAPH_ROUTES` is configured, fail closed at startup without an explicit `default` route. Unauthenticated health probes (`/healthz`, `/readyz`) are `GET`/`HEAD` only and must never overlap configured HTTP/SSE MCP paths.
- **Single authoritative write ledger**: Both `confirm_write_tool(plan_id)` and compatibility `(plan_hash, nonce, expires_at)` confirmations must resolve against `PlanStore` and execute through `WriteExecutor`. Caller resubmission must never mutate persisted payloads, and reconciliation (`reconciler.py`) must remain strictly read-only.
- **Capability boundaries and read-only defaults**: Operations without verified backend atomicity in `backend_capabilities.py` stay preview-only (no executable `plan_id`). Raw Gremlin execution stays disabled, including in admin mode.
- **Multi-instance consistency**: Under `PostgresPlanStore`, cross-instance resource invalidation must flow through the transactional `event_outbox` monotonic `seq` stream (`notifications.py` / `stores/postgres.py`). Local artifact storage (`artifacts/local.py`) must enforce owner/tenant isolation and atomic writes.
- **VID index physical target binding**: Local and remote VID indexes must bind to `(normalized graph_url, graphspace, graph)`. Never silently reuse, migrate, or delete pre-upgrade un-namespaced indexes.

## Code Search Anchors

- `hugegraph_mcp/server.py`, `runtime.py`, `config.py`, `graph_routes.py`, `target_context.py` - server lifecycle, routing, and target binding.
- `hugegraph_mcp/auth_middleware.py`, `authorization.py`, `oauth_verifier.py`, `guard.py` - HTTP/OAuth auth, tenant/scope enforcement, and read-only guards.
- `hugegraph_mcp/plan_store.py`, `confirmable_workflow.py`, `confirmation_policy.py`, `elicitation.py`, `write_contract.py`, `reconciler.py`, `backend_capabilities.py` - durable write planning, confirmation, execution, and reconciliation.
- `hugegraph_mcp/stores/`, `artifacts/`, `notifications.py`, `events.py`, `resources.py`, `resource_uri.py`, `prompts.py` - SQLite/PostgreSQL stores, outbox relay, artifacts, and MCP resources/prompts.
- `hugegraph_mcp/read_budget.py`, `pagination.py`, `cursor_store.py`, `projection.py`, `envelope.py` - bounded read execution and response shaping.
- `hugegraph_mcp/tool_registry.py`, `toolsets.py`, `tools/` - MCP tool registration and per-tool implementations.
- `tests/` and `tests/integration/` - offline unit/contract tests and live HugeGraph/PostgreSQL integration suites.

## Testing Expectations

- Any change to safety defaults, auth/routing, confirmation, or write paths must add or update tests covering read-only defaults, authorization, confirmation/idempotency, target revalidation, and failure paths.
- Name new test files after the capability or contract they verify (for example `test_auth_middleware.py` or `test_vid_ownership.py`), not after PR numbers or temporary implementation phases.
- Keep offline unit/contract tests deterministic and runnable without HugeGraph or PostgreSQL; mark real-service suites with `live`, `integration`, `real_hugegraph`, or `llm` markers as defined in `pyproject.toml`.
- Verify package distribution contracts (`tests/distribution_smoke.py`) when changing entrypoints, dependencies, or packaging metadata.

## Build & Test

From the repository root:

```bash
uv venv .venv-mcp
uv --no-config pip install --python .venv-mcp/bin/python -e ./hugegraph-python-client -e ./hugegraph-mcp "pytest>=9.2,<10"
.venv-mcp/bin/python -m pytest hugegraph-mcp -m "not live and not integration and not llm"
```

On Windows, use `.venv-mcp\Scripts\python.exe` in place of `.venv-mcp/bin/python`.

Optional live integration suites (run from `hugegraph-mcp/` with `postgres` extra installed and local HugeGraph/PostgreSQL running):

```bash
../.venv-mcp/bin/python -m pytest tests/integration/test_real_write_path.py -m real_hugegraph
../.venv-mcp/bin/python -m pytest tests/integration/test_live_v2_postgres_and_hugegraph.py tests/integration/test_postgres_outbox_regression.py -m integration
```

Before handoff, run from the repository root:

```bash
uv run --extra dev ruff format --check .
uv run --extra dev ruff check .
uv run --extra dev ty check --python .venv-mcp/bin/python hugegraph-mcp/hugegraph_mcp
```

## Style

- Use `uv` + `ruff` + `ty`. Exact Python version ranges, extras, and tool settings live in the root and module `pyproject.toml` files; do not duplicate them here.
- Keep Markdown docs focused on current contracts and failure boundaries; avoid PR links, commit hashes, timestamps, and chronological review logs.
