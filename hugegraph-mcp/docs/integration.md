# Integration Checklist

Use this checklist to validate the current write-safety contract against a disposable HugeGraph Server from the configured CI image. Never use a production graph. The recorded 1.7.0 capability evidence remains historical evidence; testing a newer server does not enable additional writes.

## 1. Start an Isolated Server

Run from the repository root in a POSIX shell. Create the MCP environment first:

```bash
uv venv --python 3.12 .venv-mcp
uv --no-config pip install --python .venv-mcp -e ./hugegraph-python-client -e ./hugegraph-mcp

docker pull hugegraph/hugegraph:latest
docker run --rm -d --name hg-mcp-check -e PASSWORD=admin -p 127.0.0.1:18080:8080 hugegraph/hugegraph:latest
until curl -fsS http://127.0.0.1:18080/versions >/dev/null; do sleep 1; done
HUGEGRAPH_URL=http://127.0.0.1:18080 bash scripts/check_hugegraph.sh "$(.venv-mcp/bin/python scripts/version.py get version)" hg-mcp-check

export HUGEGRAPH_URL=http://127.0.0.1:18080
export HUGEGRAPH_GRAPH_PATH=DEFAULT/hugegraph
export HUGEGRAPH_USER=admin
export HUGEGRAPH_PASSWORD=admin
export HUGEGRAPH_MCP_TOOLSET=core
export HUGEGRAPH_MCP_READONLY=false
export HUGEGRAPH_MCP_ALLOW_AI=false
export HUGEGRAPH_MCP_ADMIN_MODE=false
export HUGEGRAPH_MCP_PLAN_STORE=sqlite
export HUGEGRAPH_MCP_WRITE_INSTANCE_COUNT=1
export HUGEGRAPH_MCP_STATE_DIR=/tmp/hg-mcp-plan-store
export HUGEGRAPH_CONNECT_TIMEOUT_SECONDS=0.5
export HUGEGRAPH_READ_TIMEOUT_SECONDS=15
export HUGEGRAPH_WRITE_TIMEOUT_SECONDS=15

```

The environment installs both packages from this checkout. Keep commands relative
to the repository root. For Windows setup, see the [README](../README.md#developer-notes);
the shell and Docker examples in this checklist use POSIX syntax.

By default, the server uses stdio and does not listen on a network address.
The MCP client launches the server as a child and holds its stdin/stdout pipes.
If you tried [Streamable HTTP](../README.md#optional-read-only-streamable-http), unset the transport variable first.
The child inherits your environment. Run this check from the repository root:

```bash
unset HUGEGRAPH_MCP_TRANSPORT
.venv-mcp/bin/python hugegraph-mcp/examples/stdio_check.py --interactive
```

The client launches `sys.executable -m hugegraph_mcp.server`, initializes the session,
checks real graph availability, and lists tools. It then accepts one `tools/call` JSON object per input line.
Paste each JSON block below as one line. Keep the client running while reviewing returned IDs and use another terminal for fixture seeding.
Replace `<RUN_ID>` with one unique suffix and preserve exact IDs returned
by the server. Each JSON block is the `tools/call` name and arguments payload.

Clean up after validation:

```bash
docker stop hg-mcp-check
rm -rf -- /tmp/hg-mcp-plan-store
```

## 2. Inspect the Contract

```json
{
  "name": "inspect_graph_tool",
  "arguments": {"include_raw_schema": false, "include_counts": false}
}
```

Require `ok=true`, `data.readonly=false`, `data.toolset="core"`, and `data.mcp_tool_contract_version="2.0"`. Confirm that the MCP client lists all 16 core tools, including `confirm_write_tool`, `get_write_status_tool`, and `reconcile_write_tool`.

## 3. Create Schema One Object Per Plan

A confirmable schema plan contains exactly one create operation. Repeat the dry-run and confirmation sequence below in dependency order:

1. `create_property_key` for `mcp_check_name_<RUN_ID>`.
2. `create_property_key` for `mcp_check_note_<RUN_ID>`.
3. `create_vertex_label` for `mcp_check_person_<RUN_ID>`.
4. `create_edge_label` for `mcp_check_knows_<RUN_ID>`.

Example dry-run for the first object:

```json
{
  "name": "apply_schema_tool",
  "arguments": {
    "mode": "dry_run",
    "operations": [
      {
        "type": "create_property_key",
        "name": "mcp_check_name_<RUN_ID>",
        "data_type": "TEXT",
        "cardinality": "SINGLE"
      }
    ]
  }
}
```

Require `ok=true`, `data.valid=true`, `data.confirmable=true`, `data.status="ISSUED"`, and a non-empty `data.plan_id`. Confirm only the returned ID:

```json
{
  "name": "confirm_write_tool",
  "arguments": {"plan_id": "<PLAN_ID>"}
}
```

Require `ok=true` and `data.status="APPLIED"`. Query its durable result:

```json
{
  "name": "get_write_status_tool",
  "arguments": {"plan_id": "<PLAN_ID>"}
}
```

Require `data.status="APPLIED"`. Repeating `confirm_write_tool` with the same ID must return the recorded terminal result without creating the object twice.

Use the same sequence for the remaining schema objects. Their operation bodies are:

```json
{"type":"create_property_key","name":"mcp_check_note_<RUN_ID>","data_type":"TEXT","cardinality":"SINGLE"}
```

```json
{"type":"create_vertex_label","name":"mcp_check_person_<RUN_ID>","properties":["mcp_check_name_<RUN_ID>","mcp_check_note_<RUN_ID>"],"primary_keys":["mcp_check_name_<RUN_ID>"],"nullable_keys":["mcp_check_note_<RUN_ID>"]}
```

```json
{"type":"create_edge_label","name":"mcp_check_knows_<RUN_ID>","source_label":"mcp_check_person_<RUN_ID>","target_label":"mcp_check_person_<RUN_ID>"}
```

Verify the final vertex label:

```json
{
  "name": "inspect_schema_tool",
  "arguments": {
    "filter_kind": "vertex_label",
    "filter_name": "mcp_check_person_<RUN_ID>",
    "include_relations": true,
    "include_index_labels": true
  }
}
```

Also submit a dry-run containing two schema operations:

```json
{
  "name": "apply_schema_tool",
  "arguments": {
    "mode": "dry_run",
    "operations": [
      {"type":"create_property_key","name":"mcp_check_extra_a_<RUN_ID>","data_type":"TEXT","cardinality":"SINGLE"},
      {"type":"create_property_key","name":"mcp_check_extra_b_<RUN_ID>","data_type":"TEXT","cardinality":"SINGLE"}
    ]
  }
}
```

Require `data.valid=false` and an error explaining that a confirmable schema plan must contain exactly one create operation.

## 4. Verify Import Is Preview-Only

Dry-run:

```json
{
  "name": "import_graph_data_tool",
  "arguments": {
    "mode": "ingest",
    "graph_data": {
      "vertices": [
        {"label":"mcp_check_person_<RUN_ID>","properties":{"mcp_check_name_<RUN_ID>":"Alice"}},
        {"label":"mcp_check_person_<RUN_ID>","properties":{"mcp_check_name_<RUN_ID>":"Bob"}}
      ],
      "edges": [
        {
          "label":"mcp_check_knows_<RUN_ID>",
          "source_label":"mcp_check_person_<RUN_ID>",
          "source":{"mcp_check_name_<RUN_ID>":"Alice"},
          "target_label":"mcp_check_person_<RUN_ID>",
          "target":{"mcp_check_name_<RUN_ID>":"Bob"}
        }
      ]
    }
  }
}
```

Require `ok=true`, `data.confirmable=false`, `data.preview_only=true`, and no
`data.plan_id`. The warnings must explain that atomic vertex and edge
create-if-absent capabilities are not verified for this backend. Preserve the
returned `plan_hash`, `plan_context.nonce`, and numeric
`plan_context.expires_at`, then repeat the same ingest request with
`dry_run=false`, `confirm=true`, and that complete legacy locator. Require
`ok=false`, `error.type="FEATURE_DISABLED"`, and verify that neither vertex nor
edge was created. Do not call `confirm_write_tool` for an import preview because
there is no canonical plan to confirm.

The remaining checks need disposable fixtures but must not weaken the public MCP
import boundary. Seed them directly through the sibling Python client after the
preview-only assertion:

```bash
export RUN_ID=<RUN_ID>
.venv-mcp/bin/python - <<'PY'
import os

from pyhugegraph.client import PyHugeClient

suffix = os.environ["RUN_ID"]
name_key = f"mcp_check_name_{suffix}"
person_label = f"mcp_check_person_{suffix}"
knows_label = f"mcp_check_knows_{suffix}"
client = PyHugeClient(
    url="http://127.0.0.1:18080",
    graph="hugegraph",
    graphspace="DEFAULT",
    user="admin",
    pwd="admin",
)
graph = client.graph()
alice = graph.add_vertex(person_label, {name_key: "Alice"})
bob = graph.add_vertex(person_label, {name_key: "Bob"})
edge = graph.add_edge(knows_label, alice.id, bob.id, {})
print({"alice_id": alice.id, "bob_id": bob.id, "edge_id": edge.id})
PY
```

Locate Alice and preserve the returned backend ID:

```json
{
  "name": "query_graph_data_tool",
  "arguments": {
    "target": "vertex",
    "operation": "page",
    "label": "mcp_check_person_<RUN_ID>",
    "limit": 10
  }
}
```

Require two vertices and copy Alice's exact `items[].id` value. Do not construct a backend ID from the label or primary key.

## 5. Verify Preview-Only Operations

### Property mutation

```json
{
  "name": "mutate_graph_properties_tool",
  "arguments": {
    "target": "vertex",
    "operation": "append",
    "id": "<ALICE_VERTEX_ID>",
    "properties": {"mcp_check_note_<RUN_ID>": "preview-only"},
    "dry_run": true
  }
}
```

Require `ok=true`, `data.confirmable=false`, and a warning that atomic conditional property update is unavailable. Copy the complete legacy locator from the preview only to verify the compatibility gate:

```json
{
  "name": "mutate_graph_properties_tool",
  "arguments": {
    "target": "vertex",
    "operation": "append",
    "id": "<ALICE_VERTEX_ID>",
    "properties": {"mcp_check_note_<RUN_ID>": "preview-only"},
    "dry_run": false,
    "confirm": true,
    "plan_hash": "<PLAN_HASH_FROM_PREVIEW>",
    "nonce": "<NONCE_FROM_PREVIEW>",
    "expires_at": <NUMERIC_EXPIRES_AT_FROM_PREVIEW>
  }
}
```

Pass `expires_at` as a JSON number, without quotes. Require `FEATURE_DISABLED` and verify Alice remains unchanged.

## 6. Delete an Exact Edge

Dry-run an edge delete whose label and endpoint primary keys resolve exactly one edge. The persisted plan binds the resulting edge ID:

```json
{
  "name": "delete_graph_data_tool",
  "arguments": {
    "change_plan": {
      "operations": [
        {
          "op":"delete_edge",
          "label":"mcp_check_knows_<RUN_ID>",
          "source_label":"mcp_check_person_<RUN_ID>",
          "source_match":{"mcp_check_name_<RUN_ID>":"Alice"},
          "target_label":"mcp_check_person_<RUN_ID>",
          "target_match":{"mcp_check_name_<RUN_ID>":"Bob"}
        }
      ]
    },
    "dry_run": true
  }
}
```

Require a `plan_id`, confirm it through `confirm_write_tool`, and require `APPLIED`. A bounded edge page for `mcp_check_knows_<RUN_ID>` must then return no edge.

### Isolated vertex deletion

After the edge deletion above reaches `APPLIED` and the edge page is empty,
Alice has no incident edges. Preview her deletion:

```json
{
  "name": "delete_graph_data_tool",
  "arguments": {
    "change_plan": {
      "operations": [
        {
          "op": "delete_vertex",
          "label": "mcp_check_person_<RUN_ID>",
          "match": {"mcp_check_name_<RUN_ID>": "Alice"},
          "cascade": false
        }
      ]
    },
    "dry_run": true
  }
}
```

Require `ok=true`, `data.confirmable=false`, `data.preview_only=true`, and no `plan_id`. Confirmation must return `FEATURE_DISABLED`. This is required even when the preview reports zero incident edges: Docker concurrency testing demonstrated that HugeGraph 1.7.0 cannot atomically exclude a concurrently added edge.

## 7. Verify Failure-State Semantics

For every submitted plan:

- `APPLIED` means all operations are proven applied.
- `PARTIAL` means at least one operation applied and the workflow did not completely apply. It must never be reported as `REJECTED`.
- `UNKNOWN` means the commit outcome cannot be proven. Do not repeat the original write or create an equivalent replacement plan.

The public tools intentionally provide no fault-injection switch. Run the automated durable-executor fault suite from the repository root:

```bash
uv --no-config pip install --python .venv-mcp "pytest>=9.2,<10"
.venv-mcp/bin/python -m pytest hugegraph-mcp/tests/test_write_executor_faults.py -q
```

The suite must cover failures before claim, after claim, before write, after write, and during receipt persistence. When a controlled test produces `PARTIAL` or `UNKNOWN`, call:

```json
{"name":"get_write_status_tool","arguments":{"plan_id":"<PLAN_ID>"}}
```

Then call:

```json
{"name":"reconcile_write_tool","arguments":{"plan_id":"<PLAN_ID>"}}
```

Require reconciliation to use only read checks. Resume is allowed only when durable state proves the operation was never dispatched, or when a backend-enforced idempotency/fencing primitive proves replay safety. Reading the expected state after a dispatched request is not enough because the old request may still commit; retain `UNKNOWN` in that case.

## 8. Verify Legacy and Raw-Gremlin Gates

Legacy compatibility accepts `plan_hash`, `nonce`, and `expires_at` only when all three are supplied together and returns `LEGACY_CONFIRMATION_DEPRECATED`. A partial legacy locator must return `VALIDATION_ERROR`. Canonical lifecycle tools accept only `plan_id`; never mix the two protocols.

Each call below must return `FEATURE_DISABLED`, even if admin mode is enabled:

```json
{"name":"execute_gremlin_read_tool","arguments":{"gremlin_query":"g.V().limit(1)"}}
```

```json
{"name":"execute_gremlin_write_tool","arguments":{"gremlin_query":"g.addV('unsafe')"}}
```

```json
{"name":"generate_gremlin_tool","arguments":{"query":"list one vertex","execute":true}}
```

With the initial `HUGEGRAPH_MCP_ALLOW_AI=false` configuration,
`generate_gremlin_tool(execute=false)` must also return `FEATURE_DISABLED`, while
structured query tools remain available. The item and byte configuration values
are post-materialization output guards and do not satisfy the raw-query hard-budget contract.

### Separate AI-enabled phase

Configure and start an AI service as described in the [README](../README.md#ai-service-configuration).
Restart the STDIO client with `HUGEGRAPH_MCP_ALLOW_AI=true`, a reachable
`HUGEGRAPH_AI_URL`, and the required token. Then require
`generate_gremlin_tool(execute=false)` to generate Gremlin without executing it.
`execute=true` must still return `FEATURE_DISABLED`. Record the AI service version
and settings; success in this phase is separate from the AI-disabled phase.

### Verify admin mode independently

In separate processes with `HUGEGRAPH_MCP_READONLY=false` and one SQLite write
instance, call `refresh_vid_embeddings_tool(confirm=false)`. With admin mode off,
require `FEATURE_DISABLED` and `error.details.required_env.HUGEGRAPH_MCP_ADMIN_MODE`
set to `true`. Restart with admin mode on and require `CONFIRM_REQUIRED`. Keep
`confirm=false` throughout so no refresh is dispatched. Raw Gremlin rejection
only verifies its disabled boundary; run classifier unit tests separately.

### Verify the refresh target contract

Run the API and MCP regression tests for default GraphSpace equivalence, required
target fields, authentication/write gates, and configuration locking. The MCP
mixed-version test routes discovery to a capable replica and the POST to an old
replica: only `/v1/vid-embeddings/refresh` may be requested, and an unavailable
route must return an upgrade error without dispatching the legacy refresh.
These controlled tests do not replace a rolling-deployment integration run.
For an authorized refresh against disposable fixtures, verify the configured VID
index and both physical graph addresses; graph records must remain unchanged.

## Pass Criteria

- Tool contract and count match `core`.
- Four single-operation schema plans reach `APPLIED` and schema post-reads match.
- Vertex/edge import remains preview-only, issues no `plan_id`, returns `FEATURE_DISABLED` on confirmation, and creates no graph elements.
- Property mutation and isolated vertex deletion remain preview-only and return `FEATURE_DISABLED` on confirmation.
- Exact edge deletion reaches `APPLIED`.
- Status and reconciliation preserve `PARTIAL` and `UNKNOWN` semantics.
- Partial legacy locators and every public Raw Gremlin execution path fail closed.
- Docker container is removed after the run.
