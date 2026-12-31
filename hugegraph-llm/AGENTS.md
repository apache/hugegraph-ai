# hugegraph-llm AGENTS.md

Module-specific guidance for AI agents. Root `../AGENTS.md` still applies; this file only adds rules that matter inside `hugegraph-llm`.

## Module Focus

- This module owns GraphRAG, knowledge graph construction, and Text2Gremlin behavior.
- Prefer changes in the owning layer first. If a fix crosses API, flow, node, operator, model, prompt, or index boundaries, preserve the existing contract or update tests for the new contract explicitly.
- `hugegraph-python-client` is the HugeGraph access boundary. Prefer adapting LLM-side code unless the client contract is actually wrong.

## Testing Expectations

- Any code change must add or update tests that exercise the changed behavior, regression risk, or failure path.
- For pipeline changes, cover the relevant flow, node, or operator contract instead of only testing a helper in isolation.
- For API or request/response changes, cover the public model or endpoint behavior.
- For prompt or Text2Gremlin changes, preserve and test the expected output contract, especially Gremlin-only fenced output when callers depend on it.
- External-service tests may be skipped only through explicit, traceable skip controls. Do not hide failures by silently swallowing HugeGraph, LLM provider, or vector DB connection errors.

## Code Search Anchors

- `src/hugegraph_llm/api/` and `src/hugegraph_llm/api/models/` - FastAPI endpoints and request/response models.
- `src/hugegraph_llm/flows/`, `src/hugegraph_llm/nodes/`, and `src/hugegraph_llm/operators/` - pipeline orchestration and executable units.
- `src/hugegraph_llm/config/` and `src/hugegraph_llm/resources/` - runtime config and prompt resources.
- `src/hugegraph_llm/indices/` - vector index implementations and backends.
- `src/tests/` - unit, integration, and contract tests for this module.

## Build & Test

Run from the repository root. See the [LLM workflow](../.github/workflows/hugegraph-llm.yml) for CI setup.
Select unit and contract tests by [marker](../docs/quality/test-taxonomy.md) across the full tree. Some contract tests live under `integration/`.

```bash
uv sync --extra llm --extra vectordb --extra dev
SKIP_EXTERNAL_SERVICES=true uv run --no-sync pytest hugegraph-llm/src/tests \
  -m "not integration and not hugegraph and not smoke and not external" -v --tb=short
```

For the boundary and smoke tests, configure a disposable HugeGraph server first. The command below fails if the server is unavailable.

```bash
HUGEGRAPH_REQUIRED=true SKIP_EXTERNAL_SERVICES=false uv run --no-sync pytest hugegraph-llm/src/tests \
  -m "(integration and hugegraph) or smoke" -v --tb=short
```

- Append `--collect-only` to either pytest command to inspect the selection without running tests.
- Use narrower `pytest` targets while iterating, but finish with coverage that matches the touched behavior.
- For Python code changes, run root `uv run --extra dev ruff format --check .` and `uv run --extra dev ruff check .` before handoff.

## LLM-specific Rules

- Preserve Text2Gremlin prompt/output contracts unless the task explicitly changes them.
- Keep GraphRAG retrieval, KG construction, and Text2Gremlin paths behaviorally separate; shared helpers should not blur pipeline semantics.
- Do not introduce a new LLM, embedding, reranker, or vector DB dependency without wiring it through existing config patterns.
- Treat HugeGraph Server, LLM providers, and vector databases as external services with explicit configuration and explicit test skip behavior.

## Style

- Python is `>=3.12,<3.15` for this module.
- Use `uv` for dependency management; do not document or rely on ad hoc `pip install` workflows.
- The default toolchain is uv + Ruff + ty. Versions come from the root `pyproject.toml`; lint/type settings come from the applicable `pyproject.toml`. Do not duplicate rule sets here.
