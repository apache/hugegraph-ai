# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

from unittest.mock import Mock

import pytest
import requests
from pyhugegraph.utils.exceptions import ServerError
from pyhugegraph.utils.util import ResponseValidation

from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.plan_hash import PlanContext
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.reconciler import reconcile_operation_state, reconcile_write
from hugegraph_mcp.tools import graph_write_adapter
from hugegraph_mcp.tools.graph_write_plan import (
    CREATE_EDGE,
    CREATE_VERTEX,
    DELETE_EDGE,
    compile_graph_write_plan,
)
from hugegraph_mcp.tools.manage_graph_data import manage_graph_data
from hugegraph_mcp.write_executor import (
    DEFAULT_WRITE_EXECUTOR_REGISTRY,
    WriteExecutor,
    confirm_write,
)
from hugegraph_mcp.write_plan import ApplyStatus


def _schema():
    return {
        "schema": {
            "propertykeys": [{"name": "name", "data_type": "TEXT"}],
            "vertexlabels": [
                {
                    "name": "person",
                    "properties": ["name"],
                    "primary_keys": ["name"],
                }
            ],
            "edgelabels": [
                {
                    "name": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "frequency": "SINGLE",
                    "properties": [],
                }
            ],
        }
    }


def _context() -> PlanContext:
    cfg = MCPConfig.from_env()
    return PlanContext(
        tool_name="manage_graph_data",
        mode="import",
        graph_url=cfg.url,
        graph_name=cfg.graph,
        graphspace=cfg.graphspace or "DEFAULT",
        principal=cfg.user,
        readonly=False,
        payload_digest="legacy-digest",
        schema_hash="schema",
        nonce="nonce",
        expires_at=4_102_444_800,
    )


def _import_plan():
    return compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "create_vertex",
                    "label": "person",
                    "properties": {"name": "Alice"},
                },
                {
                    "op": "create_vertex",
                    "label": "person",
                    "properties": {"name": "Bob"},
                },
                {
                    "op": "create_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_operation_index": 0,
                    "target_operation_index": 1,
                    "source_match": {"name": "Alice"},
                    "target_match": {"name": "Bob"},
                    "properties": {},
                },
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )


def test_import_compiles_ordered_receipt_dependencies():
    plan = _import_plan()

    assert [operation.kind for operation in plan.operations] == [
        CREATE_VERTEX,
        CREATE_VERTEX,
        CREATE_EDGE,
    ]
    edge = plan.operations[2]
    assert edge.depends_on == (
        plan.operations[0].operation_id,
        plan.operations[1].operation_id,
    )
    assert edge.target["source"] == {"operation_id": plan.operations[0].operation_id}
    assert "source_match" not in edge.target["source"]


def test_default_registry_fails_closed_for_unverified_graph_creates():
    assert DEFAULT_WRITE_EXECUTOR_REGISTRY.adapter_for(CREATE_VERTEX) is None
    assert DEFAULT_WRITE_EXECUTOR_REGISTRY.adapter_for(CREATE_EDGE) is None
    assert DEFAULT_WRITE_EXECUTOR_REGISTRY.adapter_for(DELETE_EDGE) is not None


def test_executor_persists_vertex_ids_before_dependent_edge(monkeypatch, tmp_path):
    plan = _import_plan()
    store = SQLitePlanStore(tmp_path / "state")
    store.save_plan(plan)
    monkeypatch.setattr(graph_write_adapter, "plan_store_from_config", lambda: store)
    state = {"vertices": {}, "edge": None}

    def fake_read(query):
        if ".outE('knows')" in query:
            data = [state["edge"]] if state["edge"] is not None else []
        elif query.startswith("g.V('alice-id')"):
            data = [state["vertices"]["Alice"]] if "Alice" in state["vertices"] else []
        elif query.startswith("g.V('bob-id')"):
            data = [state["vertices"]["Bob"]] if "Bob" in state["vertices"] else []
        elif ".has('name','Alice')" in query:
            data = [state["vertices"]["Alice"]] if "Alice" in state["vertices"] else []
        elif ".has('name','Bob')" in query:
            data = [state["vertices"]["Bob"]] if "Bob" in state["vertices"] else []
        else:
            data = []
        return {"ok": True, "data": {"data": data}}

    def fake_write(query, **_kwargs):
        if "addV('person')" in query and "'Alice'" in query:
            state["vertices"]["Alice"] = {
                "id": "alice-id",
                "label": "person",
                "name": "Alice",
            }
        elif "addV('person')" in query and "'Bob'" in query:
            state["vertices"]["Bob"] = {
                "id": "bob-id",
                "label": "person",
                "name": "Bob",
            }
        elif ".addE('knows')" in query:
            assert "g.V('alice-id')" in query
            assert ".V('bob-id')" in query
            state["edge"] = {"id": "edge-id", "label": "knows"}
        return {"ok": True, "data": {"affected": 1}}

    monkeypatch.setattr(graph_write_adapter.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(graph_write_adapter.gremlin_tools, "execute_gremlin_write", fake_write)

    result = WriteExecutor(
        store=store,
        registry=graph_write_adapter_registry(),
    ).confirm(plan.plan_id)

    assert result["ok"] is True
    assert result["data"]["status"] == "APPLIED"
    record = store.get_plan_record(plan.plan_id)
    assert record is not None
    assert record["operations"][0]["receipt"]["observed_state"]["id"] == "alice-id"
    assert record["operations"][1]["receipt"]["observed_state"]["id"] == "bob-id"
    assert record["operations"][2]["receipt"]["observed_state"]["id"] == "edge-id"


def test_create_reconcile_classifies_exact_missing_conflict_and_duplicates(monkeypatch):
    vertex = _import_plan().operations[0]
    responses = iter(
        [
            [{"id": "v1", "label": "person", "name": "Alice"}],
            [],
            [{"id": "v1", "label": "person", "name": "Mallory"}],
            [
                {"id": "v1", "label": "person", "name": "Alice"},
                {"id": "v2", "label": "person", "name": "Alice"},
            ],
        ]
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": next(responses)}},
    )

    exact = graph_write_adapter.create_vertex_reader(_import_plan(), vertex)
    missing = graph_write_adapter.create_vertex_reader(_import_plan(), vertex)
    conflict = graph_write_adapter.create_vertex_reader(_import_plan(), vertex)
    duplicate = graph_write_adapter.create_vertex_reader(_import_plan(), vertex)

    assert exact == vertex.desired_state
    assert missing == vertex.expected_state
    assert conflict["properties"] == {"name": "Mallory"}
    assert duplicate["ambiguous"] is True


def test_create_edge_reconcile_rejects_indistinguishable_duplicates(monkeypatch):
    plan = compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "create_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_id": "alice-id",
                    "target_id": "bob-id",
                    "properties": {},
                }
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )
    edge = plan.operations[0]
    responses = iter(
        [
            [{"id": "e1", "label": "knows"}],
            [],
            [{"id": "e1", "label": "other"}],
            [
                {"id": "e1", "label": "knows"},
                {"id": "e2", "label": "knows"},
            ],
        ]
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": next(responses)}},
    )

    assert graph_write_adapter.create_edge_reader(plan, edge) == edge.desired_state
    assert graph_write_adapter.create_edge_reader(plan, edge) == edge.expected_state
    assert graph_write_adapter.create_edge_reader(plan, edge)["label"] == "other"
    assert graph_write_adapter.create_edge_reader(plan, edge)["ambiguous"] is True


def test_delete_edge_receipt_and_reader_keep_stable_backend_identity(
    monkeypatch,
):
    plan = compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"id": "alice-id"},
                    "target_match": {"id": "bob-id"},
                    "target_id": "edge-id",
                }
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )
    operation = plan.operations[0]
    assert operation.kind == DELETE_EDGE
    responses = iter([[{"id": "edge-id", "label": "knows"}], []])
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": next(responses)}},
    )
    writes = []
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_write",
        lambda query, **_kwargs: writes.append(query) or {"ok": True, "data": {"affected": 1}},
    )

    receipt = graph_write_adapter.delete_edge_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.APPLIED
    assert receipt.observed_state == {
        "exists": False,
        "element_type": "edge",
        "id": "edge-id",
        "label": "knows",
    }
    assert writes == ["g.E('edge-id').drop()"]


def test_delete_edge_reconcile_distinguishes_absent_expected_and_conflict(
    monkeypatch,
):
    plan = compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"id": "alice-id"},
                    "target_match": {"id": "bob-id"},
                    "target_id": "edge-id",
                }
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )
    operation = plan.operations[0]
    responses = iter(
        [
            [],
            [{"id": "edge-id", "label": "knows"}],
            [{"id": "edge-id", "label": "other"}],
        ]
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": next(responses)}},
    )

    statuses = [
        reconcile_operation_state(
            operation.kind,
            operation.expected_state,
            operation.desired_state,
            graph_write_adapter.delete_reader(plan, operation),
        )
        for _ in range(3)
    ]

    assert statuses == [
        ApplyStatus.APPLIED,
        ApplyStatus.RETRYABLE_NOT_APPLIED,
        ApplyStatus.CONFLICT,
    ]


def test_delete_edge_dry_run_plan_id_routes_through_canonical_executor(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setattr(
        "hugegraph_mcp.tools.manage_graph_data._fetch_live_schema",
        _schema,
    )
    state = {"exists": True}

    def fake_read(query):
        if query.endswith(".count()"):
            data = [1]
        elif query.endswith(".limit(2).id()"):
            data = ["edge-id"]
        elif query == "g.E('edge-id').limit(2).elementMap()":
            data = [{"id": "edge-id", "label": "knows"}] if state["exists"] else []
        else:
            data = []
        return {"ok": True, "data": {"data": data}}

    def fake_write(query, **_kwargs):
        assert query == "g.E('edge-id').drop()"
        state["exists"] = False
        return {"ok": True, "data": {"affected": 1}}

    monkeypatch.setattr(graph_write_adapter.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(graph_write_adapter.gremlin_tools, "execute_gremlin_write", fake_write)
    preview = manage_graph_data(
        mode="delete",
        change_plan={
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"name": "Alice"},
                    "target_match": {"name": "Bob"},
                }
            ]
        },
    )

    result = confirm_write(preview["data"]["plan_id"])

    assert preview["data"]["confirmable"] is True
    assert result["ok"] is True
    assert result["data"]["status"] == "APPLIED"
    assert result["data"]["operations"][0]["receipt"]["observed_state"]["id"] == "edge-id"


def graph_write_adapter_registry():
    from hugegraph_mcp.write_executor import WriteExecutorRegistry

    registry = WriteExecutorRegistry()
    registry.register(CREATE_VERTEX, graph_write_adapter.create_vertex_adapter)
    registry.register(CREATE_EDGE, graph_write_adapter.create_edge_adapter)
    return registry


def _delete_edge_plan():
    return compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"id": "alice-id"},
                    "target_match": {"id": "bob-id"},
                    "target_id": "edge-id",
                }
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )


def _delete_edge_plan_for(edge_id: str):
    return compile_graph_write_plan(
        {
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"id": "alice-id"},
                    "target_match": {"id": "bob-id"},
                    "target_id": edge_id,
                }
            ]
        },
        plan_context=_context(),
        live_schema=_schema(),
    )


def _timeout_write_client() -> Mock:
    """Write client whose Gremlin call times out, quoting the script in the error."""
    client = Mock()

    def _exec(query):
        raise ServerError(f"TimeoutException: evaluationTimeout triggered for query: {query}")

    client.exec.side_effect = _exec
    return client


def _forbidden_gremlin_response() -> requests.Response:
    """Build the 403 response shape HugeGraph returns for a refused write."""
    response = requests.Response()
    response.status_code = 403
    response._content = b""
    response.request = requests.Request("POST", "http://127.0.0.1:8080/gremlin").prepare()
    return response


def _pyhugegraph_forbidden_error() -> ServerError:
    """Reproduce the exception pyhugegraph raises for a 403 Gremlin response."""
    with pytest.raises(ServerError) as exc_info:
        ResponseValidation()(_forbidden_gremlin_response(), "POST", "/gremlin")
    return exc_info.value


def _forbidden_write_client() -> Mock:
    """Write client whose Gremlin call is refused with a 403 response."""
    client = Mock()

    def _exec(_query):
        raise _pyhugegraph_forbidden_error()

    client.exec.side_effect = _exec
    return client


@pytest.mark.parametrize(
    "write_result",
    [
        {"ok": False, "error": {"type": "TIMEOUT", "message": "timed out"}},
        {"ok": False, "error": {"type": "CONNECTION_FAILED", "message": "reset"}},
        {"ok": False, "error": {"type": "SERVER_ERROR", "message": "500"}},
        {"ok": False, "error": {"type": "WRITE_OUTCOME_UNKNOWN", "message": "unknown"}},
        {"success": False, "error_type": "timeout_error"},
        {"success": False, "error_type": "connection_error"},
        {"success": False, "error_type": "server_error"},
        {"ok": True, "data": {"affected": 1}},
        {},
        {"ok": False},
    ],
)
def test_delete_edge_ambiguous_write_stays_unknown_and_reconciles_to_applied(monkeypatch, write_result):
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setattr("hugegraph_mcp.tools.manage_graph_data._fetch_live_schema", _schema)
    state = {"exists": True}

    def fake_read(query):
        if query.endswith(".count()"):
            data = [1]
        elif query.endswith(".limit(2).id()"):
            data = ["edge-id"]
        elif query == "g.E('edge-id').limit(2).elementMap()":
            data = [{"id": "edge-id", "label": "knows"}] if state["exists"] else []
        else:
            data = []
        return {"ok": True, "data": {"data": data}}

    monkeypatch.setattr(graph_write_adapter.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_write",
        lambda _query, **_kwargs: write_result,
    )
    preview = manage_graph_data(
        mode="delete",
        change_plan={
            "operations": [
                {
                    "op": "delete_edge",
                    "label": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "source_match": {"name": "Alice"},
                    "target_match": {"name": "Bob"},
                }
            ]
        },
    )
    plan_id = preview["data"]["plan_id"]

    confirmed = confirm_write(plan_id)
    assert confirmed["ok"] is False
    assert confirmed["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"
    assert confirmed["error"]["details"]["status"] == "UNKNOWN"
    receipt = confirmed["error"]["details"]["operations"][0]["receipt"]
    assert receipt["reason_code"] == "WRITE_RESULT_AMBIGUOUS"
    assert receipt["reconciliation_required"] is True

    # While edge is still visible, reconcile keeps UNKNOWN (in-flight commit not excluded).
    still_unknown = reconcile_write(plan_id)
    assert still_unknown["ok"] is True
    assert still_unknown["data"]["status"] == "UNKNOWN"

    # Once the in-flight delete commits, reconcile resolves UNKNOWN -> APPLIED.
    state["exists"] = False
    reconciled = reconcile_write(plan_id)
    assert reconciled["ok"] is True
    assert reconciled["data"]["status"] == "APPLIED"


@pytest.mark.parametrize(
    "write_result",
    [
        {"ok": False, "error": {"type": "AUTHORIZATION_FAILED", "message": "denied"}},
        {"ok": False, "error": {"type": "READONLY_VIOLATION", "message": "readonly"}},
        {"ok": False, "error": {"type": "QUERY_SYNTAX_ERROR", "message": "bad syntax"}},
        {"success": False, "error_type": "authorization_error"},
    ],
)
def test_delete_edge_clean_rejection_records_rejected_not_conflict(monkeypatch, write_result):
    plan = _delete_edge_plan()
    operation = plan.operations[0]
    edge = {"id": "edge-id", "label": "knows"}
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": [edge]}},
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_write",
        lambda _query, **_kwargs: write_result,
    )

    receipt = graph_write_adapter.delete_edge_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.REJECTED
    assert receipt.reason_code == "WRITE_REJECTED_WITHOUT_SIDE_EFFECT"
    assert receipt.reconciliation_required is False


def test_delete_edge_forbidden_response_is_rejected_not_unknown(monkeypatch):
    """A 403 refusal is a definite rejection, not an unresolvable UNKNOWN.

    pyhugegraph reports every non-2xx response as ``ServerError``; the delete
    must still be rejected when the refusal was an authorization failure.
    """
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    plan = _delete_edge_plan()
    operation = plan.operations[0]
    edge = {"id": "edge-id", "label": "knows"}
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": [edge]}},
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "_get_write_client",
        lambda: _forbidden_write_client(),
    )

    refused = graph_write_adapter.gremlin_tools.execute_gremlin_write("g.E('edge-id').drop()")
    assert refused["ok"] is False
    assert refused["error"]["type"] == "AUTHORIZATION_FAILED"
    assert refused["error"]["details"]["reason"] == "authorization_error"
    assert refused["error"]["retryable"] is False

    receipt = graph_write_adapter.delete_edge_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.REJECTED
    assert receipt.reason_code == "WRITE_REJECTED_WITHOUT_SIDE_EFFECT"
    assert receipt.reconciliation_required is False


def test_delete_edge_with_404_in_the_id_is_not_a_definite_rejection(monkeypatch):
    """A Gremlin timeout that quotes the script is not a not-found.

    The error carries the whole script, so an id containing "404" matched the
    not-found marker and the delete was recorded as a definite rejection
    instead of an unknown outcome the caller has to reconcile.
    """
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    edge_id = "S1:1404>1>>S2"
    plan = _delete_edge_plan_for(edge_id)
    operation = plan.operations[0]
    edge = {"id": edge_id, "label": "knows"}
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": [edge]}},
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "_get_write_client",
        lambda: _timeout_write_client(),
    )

    receipt = graph_write_adapter.delete_edge_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.UNKNOWN
    assert receipt.reconciliation_required is True


def test_delete_edge_adapter_default_readonly_records_rejected_not_conflict(monkeypatch):
    monkeypatch.delenv("HUGEGRAPH_MCP_READONLY", raising=False)
    plan = _delete_edge_plan()
    operation = plan.operations[0]
    edge = {"id": "edge-id", "label": "knows"}
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": [edge]}},
    )

    receipt = graph_write_adapter.delete_edge_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.REJECTED
    assert receipt.reason_code == "WRITE_REJECTED_WITHOUT_SIDE_EFFECT"
    assert receipt.reconciliation_required is False


def test_delete_edge_post_write_mutation_is_conflict_and_target_drift_rejects(monkeypatch):
    plan = _delete_edge_plan()
    operation = plan.operations[0]
    responses = iter([[{"id": "edge-id", "label": "knows"}], [{"id": "edge-id", "label": "other"}]])
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": next(responses)}},
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_write",
        lambda _query, **_kwargs: {"ok": False, "error": {"type": "TIMEOUT", "message": "timed out"}},
    )

    mutated = graph_write_adapter.delete_edge_adapter(plan, operation, 1)
    assert mutated.status is ApplyStatus.CONFLICT
    assert mutated.reason_code == "POST_WRITE_STATE_CONFLICT"
    assert mutated.reconciliation_required is False

    monkeypatch.setenv("HUGEGRAPH_GRAPH", "other_graph")
    drifted = graph_write_adapter.delete_edge_adapter(plan, operation, 1)
    assert drifted.status is ApplyStatus.REJECTED
    assert drifted.reason_code == "TARGET_CHANGED"


@pytest.mark.parametrize(
    "write_result",
    [
        {"success": False, "error_type": "timeout_error"},
        {"success": False, "error_type": "connection_error"},
        {"ok": True, "data": {"affected": 1}},
        {},
    ],
)
def test_create_vertex_ambiguous_or_unobserved_write_records_unknown(monkeypatch, write_result):
    plan = _import_plan()
    operation = plan.operations[0]
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_read",
        lambda _query: {"ok": True, "data": {"data": []}},
    )
    monkeypatch.setattr(
        graph_write_adapter.gremlin_tools,
        "execute_gremlin_write",
        lambda _query, **_kwargs: write_result,
    )

    receipt = graph_write_adapter.create_vertex_adapter(plan, operation, 1)

    assert receipt.status is ApplyStatus.UNKNOWN
    assert receipt.reason_code == "WRITE_RESULT_AMBIGUOUS"
    assert receipt.reconciliation_required is True
