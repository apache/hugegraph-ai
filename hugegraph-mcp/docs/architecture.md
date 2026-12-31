# Architecture and Roadmap

HugeGraph MCP provides structured graph inspection and queries, schema-aware
write previews, and a durable confirmation protocol. See the [README](../README.md)
for installation, tools, configuration, and the public write contract.

## Components

```mermaid
flowchart LR
    T[Typed MCP tools] --> R[Graph and schema readers]
    T --> P[Planner]
    P --> S[(SQLite / PostgreSQL plan store)]
    S --> E[Write executor]
    E --> A[Supported backend adapters]
    E --> S
    S --> Q[Status and read-only reconciliation]
    Q --> R
    Q --> S
```

- **Tools and planners** validate schemas, resolve stable backend IDs, and build
  immutable plans. A write uses the targets approved during preview; it does not
  re-evaluate mutable property predicates. Unsupported writes return previews
  without an executable `plan_id`.
- **Plan store** persists the approved payload, ordered operations, optional
  compatibility confirmation locators (`legacy_nonce_digest`, `legacy_plan_hash`,
  `legacy_expires_at`), dependencies, attempts, and receipts in a single
  authoritative store. Both `confirm_write_tool(plan_id)` and legacy
  `(plan_hash, nonce, expires_at)` confirmations resolve against `PlanStore`
  and execute through `WriteExecutor`; caller resubmission cannot mutate the
  persisted payload. SQLite supports one write-capable MCP instance;
  multi-instance deployments use `PostgresPlanStore` with transactional
  `event_outbox` relay on a single monotonic `seq` version space.
  Pre-v2 consumed confirmations without reliable receipts migrate once to an
  unknown outcome rather than being treated as success or rejection.
- **Executor** validates adapter availability before claiming a plan. Durable
  leases, owner tokens, and per-attempt fencing protect claims and receipt writes
  against concurrent confirmation and stale workers. Repeated confirmation
  returns recorded state without issuing another write.
- **Reconciliation** reads backend state and updates receipts. It never repeats
  a mutation. Seeing the expected state after a dispatched request does not
  prove that the old request cannot commit later.

Backend IDs represent logical identity. A deployment requiring protection
against delete-and-recreate with the same ID needs a backend-enforced version
check; a process-local lock cannot supply that guarantee.

## Current Capability Boundaries

| Operation | Current behavior | Requirement for broader support |
|---|---|---|
| Structured graph reads | Available with `ReadBudget`, cursor pagination, field projection, and item/byte output guards | Backend execution budgets remain separate |
| Schema inspection | Available; `inspect_schema_tool` and `hugegraph://.../schema` bound summary/raw payloads and emit SHA-256 fingerprints | Per-label filtering remains available |
| Schema creation & append | One `create_property_key`, `create_vertex_label`, `create_edge_label`, `append_vertex_label`, or `append_edge_label` per confirmed plan | Additional schema operations (`eliminate`, `drop`, indexes) need explicit adapters and outcome verification |
| Exact edge deletion | Confirmable using a persisted edge ID | Other backend profiles require verification |
| Vertex/edge creation and graph import | Preview-only | Atomic create-if-absent and stable edge identity |
| Property mutation | Preview-only | Backend compare-and-set of expected and desired state |
| Isolated vertex deletion | Preview-only | Atomic enforcement of the no-incident-edge precondition |
| Raw Gremlin execution | Disabled, including admin mode | Read-only principal, server evaluation timeout and result cap, and streaming response-byte limit |

The current write capability profile and its evidence cover HugeGraph
1.7.0/RocksDB. This supported deployment does not provide verified atomic
creation or property CAS through the current client. Its isolated-delete
concurrency probe can remove a concurrently added edge, so a successful ordered
test is insufficient to enable that operation. See
[`backend_capabilities.py`](../hugegraph_mcp/backend_capabilities.py) and
[`test_real_write_path.py`](../tests/integration/test_real_write_path.py).

Output item/byte checks and `ReadBudget` (derived from `HUGEGRAPH_READ_TIMEOUT_SECONDS`, `HUGEGRAPH_MCP_MAX_RESULT_ITEMS`, and `HUGEGRAPH_MCP_MAX_RESULT_BYTES`) bound MCP tool output, while `hugegraph-python-client` enforces streaming response byte caps and request deadlines. Connection, read, write, and AI timeouts are configured separately.

Large extraction payloads and preview artifacts are persisted atomically under `HUGEGRAPH_MCP_STATE_DIR` via `LocalArtifactStore` (`artifact://{artifact_id}` / `artifact://{artifact_id}/parts/{part_id}`), with owner/tenant isolation and bounded TTL cleanup. In multi-instance deployments using `PostgresPlanStore`, mount a shared read-write volume at `HUGEGRAPH_MCP_STATE_DIR` across all instances so artifacts created on one instance remain accessible from any other instance. Server-level tenant allowlists (`HUGEGRAPH_MCP_ALLOWED_TENANTS`), required OAuth scopes (`HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES`), and readonly gates apply uniformly across tools, resources, and prompts regardless of `HUGEGRAPH_MCP_GRAPH_ROUTES`; when `HUGEGRAPH_MCP_GRAPH_ROUTES` is configured, an explicit `default` route is required (fail-closed at startup). On HTTP/SSE transports, unauthenticated health probes (`/healthz`, `/readyz`) are restricted to `GET`/`HEAD`, and startup rejects any `HUGEGRAPH_MCP_HTTP_PATH` or SSE `FASTMCP_MESSAGE_PATH` that collides with probe paths, overlaps across SSE/message routes, or uses route templates. Local stdio deployments can optionally enable `HUGEGRAPH_MCP_CONFIRMATION_MODE=elicitation`, which prompts interactively via MCP elicitation, stores approval records in memory, and disables legacy direct-confirm and direct admin write paths.

Resource update notifications are delivered via `resources/subscribe` (`2025-11-25` MCP protocol) and `OutboxEventRelay` keeps per-instance resource caches invalidated in real time across PostgreSQL replicas. MCP `2026-07-28` `subscriptions/listen` and durable cross-instance Streamable HTTP `event_store` replay are tracked as follow-up work.

VID refresh uses `POST /v1/vid-embeddings/refresh`, validating expected target fields under the runtime configuration lock before running the flow (never falling back to the legacy unversioned route), and `UpdateVidEmbeddingsFlow` snapshots one immutable graph connection per refresh run across fetch and index build. All GraphSpaces (including `DEFAULT`) bind local and remote VID indexes (`graph_vids_pt_<target_hash>`) to the physical target `(normalized graph_url, graphspace, graph)`. Local FAISS indexes strictly require valid `vid_index_meta.json` ownership metadata (`graph`, `graphspace`, normalized `graph_url`, `backend`, `index_generation >= 1`); remote stores (Milvus / Qdrant) allow fresh replicas without a local sidecar to read the target-bound remote collection (`coverage_status="ready"`, `index_generation=0`) while still failing closed if a local sidecar is present and corrupt or mismatched. Pre-upgrade un-namespaced legacy `graph_vids` or unbound `graph_vids_ns` indexes are never silently reused, migrated, or deleted, and report `coverage_status="missing"` until explicitly rebuilt via `refresh_vid_embeddings_tool` / `POST /v1/vid-embeddings/refresh`.

## Durable Outcomes

| Status | Meaning |
|---|---|
| `APPLIED` / `ALREADY_APPLIED` | Desired state is proven, or was already present for the operation |
| `REJECTED` | The backend proves no mutation occurred |
| `CONFLICT` | The approved precondition no longer holds |
| `PARTIAL` | Some operations succeeded and the complete workflow did not |
| `UNKNOWN` | A commit may have occurred, but its outcome is unproven |

Schema manager construction, request, response parsing, and verification share
one ambiguity boundary. Transport errors never by themselves prove rejection.
Crash recovery exposes unfinished execution as unknown. Reconciliation can mark
an operation retryable only when its durable record proves it was never claimed;
claimed requests remain unknown while an in-flight commit cannot be excluded.
Internal resume skips completed operations and requires that evidence. There is
no public resume tool or automatic replay of `PARTIAL`/`UNKNOWN` writes.

## Next Work

1. **Validate the aligned release.** Client and MCP versions are synchronized
   from the root release version, together with MCP's client dependency minimum.
   Run `"${PYTHON_FOR_RELEASE:-python3}" scripts/version.py check`, then validate distribution, public
   index installation, and a real service following the [publishing guide](releasing.md).
2. **Enable additional writes only with backend support.** Add the atomic
   primitives listed above and prove them with two-client concurrency tests for
   each supported backend. Imports must preserve operation dependencies,
   returned vertex IDs, and explicit partial outcomes.
3. **Define receipt retention policies.** Add archival or retention policies for
   resolved `PlanStore` records without silently discarding unresolved
   `UNKNOWN` or `PARTIAL` records.
4. **Complete protocol migration.** Retire the all-or-nothing legacy
   `plan_hash`/`nonce`/`expires_at` locator after its documented compatibility
   release; keep new integrations on plan-ID tools.
5. **Extend query execution deliberately.** Keep raw execution disabled until
   all hard-budget requirements are enforced. Add MCP to the workspace type-check
   gate once its baseline is established.

Use the [integration checklist](integration.md) for real-server acceptance.
Changes to write behavior also require migration, fault-injection, and
concurrency tests that assert backend data and durable receipts together.
