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

"""Comprehensive regression tests for the unified PlanStore + WriteExecutor ledger."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from hugegraph_mcp import server
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.confirmable_workflow import get_write_status as legacy_get_write_status
from hugegraph_mcp.confirmation_store import ConfirmationStore
from hugegraph_mcp.plan_store import LegacyNonceConflictError, SQLitePlanStore, plan_store_from_config
from hugegraph_mcp.runtime import (
    build_runtime,
    reset_current_actor,
    reset_current_runtime,
    set_current_actor,
    set_current_runtime,
)
from hugegraph_mcp.stores.base import Actor
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.tools import manage_graph_data as manage_graph_data_module
from hugegraph_mcp.tools import manage_schema as manage_schema_module
from hugegraph_mcp.write_plan import PlanStatus


def _empty_schema() -> dict[str, Any]:
    return {
        "schema": {
            "propertykeys": [],
            "vertexlabels": [],
            "edgelabels": [],
            "indexlabels": [],
        },
        "simple_schema": {},
        "readonly": False,
    }


def _graph_schema() -> dict[str, Any]:
    return {
        "schema": {
            "propertykeys": [{"name": "name", "data_type": "TEXT", "cardinality": "SINGLE"}],
            "vertexlabels": [
                {
                    "name": "person",
                    "id_strategy": "PRIMARY_KEY",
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
            "indexlabels": [],
        },
        "simple_schema": {},
        "readonly": False,
    }


def _pk_op(name: str = "nickname") -> list[dict[str, Any]]:
    return [{"type": "create_property_key", "name": name, "data_type": "TEXT", "cardinality": "SINGLE"}]


def _delete_edge_change_plan() -> dict[str, Any]:
    return {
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
    }


class _RecordingPropertyBuilder:
    def __init__(self, state: dict[str, Any], name: str, *, on_create=None) -> None:
        self._state = state
        self._name = name
        self._data_type = "TEXT"
        self._cardinality = "SINGLE"
        self._on_create = on_create

    def as_text(self):
        self._data_type = "TEXT"
        return self

    def as_int(self):
        self._data_type = "INT"
        return self

    def value_single(self):
        self._cardinality = "SINGLE"
        return self

    def create(self) -> None:
        if self._on_create is not None:
            self._on_create()
        self._state["schema"]["propertykeys"].append(
            {
                "name": self._name,
                "data_type": self._data_type,
                "cardinality": self._cardinality,
            }
        )


class _RecordingSchemaManager:
    def __init__(self, state: dict[str, Any], *, on_create=None) -> None:
        self._state = state
        self._on_create = on_create

    def property_key(self, name: str) -> _RecordingPropertyBuilder:
        return _RecordingPropertyBuilder(self._state, name, on_create=self._on_create)


# ---------------------------------------------------------------------------
# 1. Compat apply_schema_tool & delete_graph_data_tool execute via WriteExecutor
# ---------------------------------------------------------------------------


def test_compat_apply_schema_executes_via_write_executor_with_full_receipts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    state = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(state))

    op = _pk_op("compat_pk")
    dry = server.apply_schema_tool(mode="dry_run", operations=op)
    assert dry["ok"] is True
    plan_id = dry["data"]["plan_id"]
    plan_hash = dry["data"]["plan_hash"]
    nonce = dry["data"]["plan_context"]["nonce"]
    expires_at = dry["data"]["plan_context"]["expires_at"]
    assert not (tmp_path / ConfirmationStore.DATABASE_NAME).exists()

    applied = server.apply_schema_tool(
        mode="apply",
        operations=op,
        confirm=True,
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
    )
    assert applied["ok"] is True
    assert applied["data"]["plan_id"] == plan_id
    assert applied["data"]["status"] == "APPLIED"
    assert not (tmp_path / ConfirmationStore.DATABASE_NAME).exists()

    status = server.get_write_status_tool(plan_id)
    assert status["ok"] is True
    assert status["data"]["status"] == "APPLIED"
    assert len(status["data"]["operations"]) == 1
    op_record = status["data"]["operations"][0]
    assert op_record["status"] == "APPLIED"
    assert op_record["attempt"] == 1
    assert op_record["receipt"] is not None
    assert op_record["receipt"]["status"] == "APPLIED"
    assert op_record["receipt"]["reason_code"] == "SCHEMA_CREATED"
    assert op_record["receipt"]["observed_state"]["name"] == "compat_pk"

    # Legacy get_write_status(plan_hash) resolves from canonical PlanStore too.
    by_hash = legacy_get_write_status(plan_hash)
    assert by_hash["ok"] is True
    assert by_hash["data"]["plan_id"] == plan_id
    assert by_hash["data"]["status"] == "APPLIED"


def test_compat_delete_graph_data_executes_via_write_executor_with_full_receipts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(manage_graph_data_module, "_fetch_live_schema", _graph_schema)
    edge_state = {"exists": True}
    writes: list[str] = []

    def fake_read(query: str) -> dict[str, Any]:
        if query.endswith(".limit(2).id()"):
            data = ["edge-compat-1"] if edge_state["exists"] else []
        elif query == "g.E('edge-compat-1').limit(2).elementMap()":
            data = [{"id": "edge-compat-1", "label": "knows"}] if edge_state["exists"] else []
        else:
            data = [1]
        return {"ok": True, "data": {"data": data}}

    def fake_write(query: str, **_kwargs: Any) -> dict[str, Any]:
        writes.append(query)
        edge_state["exists"] = False
        return {"ok": True, "data": {"affected": 1}}

    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_write", fake_write)

    dry = server.delete_graph_data_tool(change_plan=_delete_edge_change_plan(), dry_run=True)
    assert dry["ok"] is True
    plan_id = dry["data"]["plan_id"]
    plan_hash = dry["data"]["plan_hash"]
    nonce = dry["data"]["plan_context"]["nonce"]
    expires_at = dry["data"]["plan_context"]["expires_at"]
    assert not (tmp_path / ConfirmationStore.DATABASE_NAME).exists()

    confirmed = server.delete_graph_data_tool(
        change_plan=_delete_edge_change_plan(),
        dry_run=False,
        confirm=True,
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
    )
    assert confirmed["ok"] is True
    assert confirmed["data"]["plan_id"] == plan_id
    assert confirmed["data"]["status"] == "APPLIED"
    assert writes == ["g.E('edge-compat-1').drop()"]
    assert not (tmp_path / ConfirmationStore.DATABASE_NAME).exists()

    status = server.get_write_status_tool(plan_id)
    assert status["ok"] is True
    assert status["data"]["status"] == "APPLIED"
    op_record = status["data"]["operations"][0]
    assert op_record["status"] == "APPLIED"
    assert op_record["attempt"] == 1
    assert op_record["receipt"] is not None
    assert op_record["receipt"]["status"] == "APPLIED"
    assert op_record["receipt"]["observed_state"]["exists"] is False
    assert op_record["receipt"]["observed_state"]["id"] == "edge-compat-1"


# ---------------------------------------------------------------------------
# 2. Compat confirm preserves UNKNOWN / EXPIRED / APPLIED / PARTIAL / CONFLICT
# ---------------------------------------------------------------------------


def test_compat_confirm_preserves_unknown_expired_and_already_used_across_protocols(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))

    # Case A: Plan left UNKNOWN by confirm_write_tool -> compat confirm returns WRITE_OUTCOME_UNKNOWN (not MISMATCH)
    state_a = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state_a)
    monkeypatch.setattr(
        manage_schema_module,
        "_schema_manager",
        lambda: (_ for _ in ()).throw(ConnectionError("network lost mid-write")),
    )
    op_a = _pk_op("unknown_pk")
    dry_a = server.apply_schema_tool(mode="dry_run", operations=op_a)
    plan_id_a = dry_a["data"]["plan_id"]
    first_a = server.confirm_write_tool(plan_id_a)
    assert first_a["ok"] is False
    assert first_a["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"

    compat_a = server.apply_schema_tool(
        mode="apply",
        operations=op_a,
        confirm=True,
        plan_hash=dry_a["data"]["plan_hash"],
        nonce=dry_a["data"]["plan_context"]["nonce"],
        expires_at=dry_a["data"]["plan_context"]["expires_at"],
    )
    assert compat_a["ok"] is False
    assert compat_a["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"
    assert compat_a["error"]["details"]["plan_id"] == plan_id_a
    assert "reconcile_write_tool" in (compat_a["error"].get("suggestion") or "")
    assert any("reconcile_write_tool" in action for action in (compat_a.get("next_actions") or []))

    # Case B: Cancelled plan -> compat confirm returns PLAN_EXPIRED
    op_b = _pk_op("cancelled_pk")
    dry_b = server.apply_schema_tool(mode="dry_run", operations=op_b)
    cancelled = server.cancel_write_plan_tool(dry_b["data"]["plan_id"])
    assert cancelled["ok"] is True
    compat_b = server.apply_schema_tool(
        mode="apply",
        operations=op_b,
        confirm=True,
        plan_hash=dry_b["data"]["plan_hash"],
        nonce=dry_b["data"]["plan_context"]["nonce"],
        expires_at=dry_b["data"]["plan_context"]["expires_at"],
    )
    assert compat_b["ok"] is False
    assert compat_b["error"]["type"] == "PLAN_EXPIRED"

    # Case C: Plan applied via confirm_write_tool -> compat confirm returns PLAN_ALREADY_USED
    state_c = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state_c)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(state_c))
    op_c = _pk_op("applied_via_plan_id")
    dry_c = server.apply_schema_tool(mode="dry_run", operations=op_c)
    applied_c = server.confirm_write_tool(dry_c["data"]["plan_id"])
    assert applied_c["ok"] is True
    compat_c = server.apply_schema_tool(
        mode="apply",
        operations=op_c,
        confirm=True,
        plan_hash=dry_c["data"]["plan_hash"],
        nonce=dry_c["data"]["plan_context"]["nonce"],
        expires_at=dry_c["data"]["plan_context"]["expires_at"],
    )
    assert compat_c["ok"] is False
    assert compat_c["error"]["type"] == "PLAN_ALREADY_USED"

    # Case D: PARTIAL plan -> compat confirm returns WRITE_OUTCOME_UNKNOWN with reconcile guidance
    op_d = _pk_op("partial_pk")
    dry_d = server.apply_schema_tool(mode="dry_run", operations=op_d)
    plan_id_d = dry_d["data"]["plan_id"]
    store = SQLitePlanStore(tmp_path)
    with sqlite3.connect(store.database_path) as conn:
        conn.execute("UPDATE write_plans SET status = 'PARTIAL' WHERE plan_id = ?", (plan_id_d,))
    compat_d = server.apply_schema_tool(
        mode="apply",
        operations=op_d,
        confirm=True,
        plan_hash=dry_d["data"]["plan_hash"],
        nonce=dry_d["data"]["plan_context"]["nonce"],
        expires_at=dry_d["data"]["plan_context"]["expires_at"],
    )
    assert compat_d["ok"] is False
    assert compat_d["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"
    assert compat_d["error"]["details"]["plan_id"] == plan_id_d
    assert "reconcile_write_tool" in (compat_d["error"].get("suggestion") or "")


# ---------------------------------------------------------------------------
# 3. In-flight compat write holds execution lease & post-crash reconcile works
# ---------------------------------------------------------------------------


def test_inflight_compat_write_holds_lease_and_post_crash_reconcile_reads_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))

    state = _empty_schema()
    entered_write = threading.Event()
    release_write = threading.Event()
    read_calls = 0

    def live_schema() -> dict[str, Any]:
        nonlocal read_calls
        read_calls += 1
        return state

    def on_create() -> None:
        entered_write.set()
        assert release_write.wait(timeout=5.0)

    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", live_schema)
    monkeypatch.setattr(
        manage_schema_module,
        "_schema_manager",
        lambda: _RecordingSchemaManager(state, on_create=on_create),
    )

    op = _pk_op("inflight_pk")
    dry = server.apply_schema_tool(mode="dry_run", operations=op)
    assert dry["ok"] is True
    plan_id = dry["data"]["plan_id"]
    plan_hash = dry["data"]["plan_hash"]
    nonce = dry["data"]["plan_context"]["nonce"]
    expires_at = dry["data"]["plan_context"]["expires_at"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            server.apply_schema_tool,
            mode="apply",
            operations=op,
            confirm=True,
            plan_hash=plan_hash,
            nonce=nonce,
            expires_at=expires_at,
        )
        assert entered_write.wait(timeout=5.0)

        # While in-flight: lease is active -> reconcile MUST fail with EXECUTION_LEASE_ACTIVE
        status_inflight = server.get_write_status_tool(plan_id)
        assert status_inflight["ok"] is True
        assert status_inflight["data"]["status"] == "EXECUTING"
        assert status_inflight["data"]["operations"][0]["status"] == "EXECUTING"
        assert status_inflight["data"]["operations"][0]["attempt"] == 1

        reconcile_active = server.reconcile_write_tool(plan_id)
        assert reconcile_active["ok"] is False
        assert reconcile_active["error"]["type"] == "WRITE_CONFLICT"
        assert reconcile_active["error"]["details"]["reason_code"] == "EXECUTION_LEASE_ACTIVE"

        # Concurrent compat confirm is rejected with WRITE_CONFLICT while lease is active
        concurrent_compat = server.apply_schema_tool(
            mode="apply",
            operations=op,
            confirm=True,
            plan_hash=plan_hash,
            nonce=nonce,
            expires_at=expires_at,
        )
        assert concurrent_compat["ok"] is False
        assert concurrent_compat["error"]["type"] == "WRITE_CONFLICT"

        # Simulate crash: expire lease and suppose the backend actually committed the property key
        store = SQLitePlanStore(tmp_path)
        with sqlite3.connect(store.database_path) as conn:
            conn.execute("UPDATE write_plans SET lease_expires_at = 0 WHERE plan_id = ?", (plan_id,))
        state["schema"]["propertykeys"].append({"name": "inflight_pk", "data_type": "TEXT", "cardinality": "SINGLE"})

        reads_before_reconcile = read_calls
        reconciled = server.reconcile_write_tool(plan_id)
        assert reconciled["ok"] is True
        assert reconciled["data"]["status"] == "APPLIED"
        assert read_calls > reads_before_reconcile
        receipt = reconciled["data"]["operations"][0]["receipt"]
        assert receipt["reason_code"] == "RECONCILED_CURRENT_STATE"
        assert receipt["reason_code"] != "RECONCILED_OPERATION_NOT_CLAIMED"

        # Unblock stale worker; its fenced record_receipt must NOT overwrite reconciled state
        release_write.set()
        worker_result = future.result(timeout=5.0)
        assert worker_result["ok"] is False

    final_status = server.get_write_status_tool(plan_id)
    assert final_status["data"]["status"] == "APPLIED"


# ---------------------------------------------------------------------------
# 4. Zero ghost wp_legacy_* rows & graceful cancel of pre-v2 migrated plans
# ---------------------------------------------------------------------------


def test_sqlite_mode_creates_zero_ghost_legacy_plans_and_cancels_pre_v2_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    state = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(state))

    op1 = _pk_op("pk_one")
    dry1 = server.apply_schema_tool(mode="dry_run", operations=op1)
    assert dry1["ok"] is True
    applied1 = server.apply_schema_tool(
        mode="apply",
        operations=op1,
        confirm=True,
        plan_hash=dry1["data"]["plan_hash"],
        nonce=dry1["data"]["plan_context"]["nonce"],
        expires_at=dry1["data"]["plan_context"]["expires_at"],
    )
    assert applied1["ok"] is True

    op2 = _pk_op("pk_two")
    dry2 = server.apply_schema_tool(mode="dry_run", operations=op2)
    assert dry2["ok"] is True
    cancelled2 = server.cancel_write_plan_tool(dry2["data"]["plan_id"])
    assert cancelled2["ok"] is True

    listed = server.list_write_plans_tool(limit=50)
    assert listed["ok"] is True
    plan_ids = [item["plan_id"] for item in listed["data"]["plans"]]
    assert not any(pid.startswith("wp_legacy_") for pid in plan_ids)
    assert set(plan_ids) == {dry1["data"]["plan_id"], dry2["data"]["plan_id"]}
    assert not (tmp_path / ConfirmationStore.DATABASE_NAME).exists()

    # Now test a fresh state_dir simulating upgrade from a DB with both a true pre-v2 row
    # (plan_id IS NULL) and a v2 row (plan_id IS NOT NULL) in confirmations.sqlite3.
    upgrade_dir = tmp_path / "upgrade"
    upgrade_dir.mkdir()
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(upgrade_dir))
    legacy_db = upgrade_dir / ConfirmationStore.DATABASE_NAME
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE issued_confirmations (
                nonce_digest TEXT PRIMARY KEY,
                plan_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                issued_at INTEGER NOT NULL,
                plan_payload_json TEXT,
                owner_principal TEXT NOT NULL DEFAULT '',
                plan_id TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO issued_confirmations VALUES (?, ?, ?, ?, ?, '', NULL)",
            (hashlib.sha256(b"pre-v2").hexdigest(), "hash-pre-v2", 9_999_999_999, 100, "{}"),
        )
        conn.execute(
            "INSERT INTO issued_confirmations VALUES (?, ?, ?, ?, ?, '', ?)",
            (hashlib.sha256(b"v2-bound").hexdigest(), "hash-v2-bound", 9_999_999_999, 100, "{}", "wp_existing_v2"),
        )

    listed_up = server.list_write_plans_tool(limit=50)
    assert listed_up["ok"] is True
    upgraded_ids = [item["plan_id"] for item in listed_up["data"]["plans"]]
    # Pre-v2 row migrated; v2-bound row skipped (no ghost duplicate).
    assert upgraded_ids == ["wp_legacy_hash-pre-v2"]

    # Cancelling the pre-v2 migrated plan succeeds cleanly without "plan disappeared after transition".
    cancel_legacy = server.cancel_write_plan_tool("wp_legacy_hash-pre-v2")
    assert cancel_legacy["ok"] is True
    assert cancel_legacy["data"]["status"] == "EXPIRED"
    assert cancel_legacy["data"]["cancelled"] is True

    # Re-cancelling returns WRITE_CONFLICT cleanly.
    cancel_again = server.cancel_write_plan_tool("wp_legacy_hash-pre-v2")
    assert cancel_again["ok"] is False
    assert cancel_again["error"]["type"] == "WRITE_CONFLICT"


# ---------------------------------------------------------------------------
# 5. Same-second dry_run with reused nonce cannot rebind plan_id or dual-execute
# ---------------------------------------------------------------------------


def test_same_second_reused_nonce_cannot_rebind_plan_id_or_dual_execute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    state = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(state))

    op = _pk_op("reused_nonce_pk")
    first_dry = manage_schema_module.manage_schema(mode="dry_run", operations=op, nonce="fixed-nonce-1")
    assert first_dry["ok"] is True
    plan_id_1 = first_dry["data"]["plan_id"]

    # Second dry_run in the same second with the SAME nonce MUST fail closed!
    second_dry = manage_schema_module.manage_schema(mode="dry_run", operations=op, nonce="fixed-nonce-1")
    assert second_dry["ok"] is False
    assert second_dry["error"]["type"] == "PLAN_HASH_MISMATCH"

    # Only plan_id_1 exists; confirming via plan_id blocks compat confirm with the same nonce.
    listed = server.list_write_plans_tool(limit=20)
    assert [p["plan_id"] for p in listed["data"]["plans"]] == [plan_id_1]

    confirmed = server.confirm_write_tool(plan_id_1)
    assert confirmed["ok"] is True

    compat_replay = server.apply_schema_tool(
        mode="apply",
        operations=op,
        confirm=True,
        plan_hash=first_dry["data"]["plan_hash"],
        nonce=first_dry["data"]["plan_context"]["nonce"],
        expires_at=first_dry["data"]["plan_context"]["expires_at"],
    )
    assert compat_replay["ok"] is False
    assert compat_replay["error"]["type"] == "PLAN_ALREADY_USED"

    # Same guarantee for manage_graph_data delete dry_run.
    monkeypatch.setattr(manage_graph_data_module, "_fetch_live_schema", _graph_schema)
    monkeypatch.setattr(
        manage_graph_data_module.gremlin_tools,
        "execute_gremlin_read",
        lambda q: {"ok": True, "data": {"data": ["edge-dup-1"] if q.endswith(".limit(2).id()") else [1]}},
    )
    first_del = manage_graph_data_module.manage_graph_data(
        mode="delete",
        change_plan=_delete_edge_change_plan(),
        dry_run=True,
        nonce="fixed-del-nonce",
    )
    assert first_del["ok"] is True
    second_del = manage_graph_data_module.manage_graph_data(
        mode="delete",
        change_plan=_delete_edge_change_plan(),
        dry_run=True,
        nonce="fixed-del-nonce",
    )
    assert second_del["ok"] is False
    assert second_del["error"]["type"] == "PLAN_HASH_MISMATCH"


# ---------------------------------------------------------------------------
# 6. PostgreSQL mode across two instances & unwritable state_dir without SQLite
# ---------------------------------------------------------------------------


class _UnifiedFakePostgresConn:
    """In-memory PostgreSQL connection double supporting full unified ledger SQL."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        q = " ".join(query.split())
        if q.startswith("INSERT INTO write_plans"):
            (
                plan_id,
                tool_name,
                owner_issuer,
                owner_tenant,
                owner_subject,
                graphspace,
                graph,
                payload_json,
                payload_digest,
                status,
                expires_at,
                summary_json,
                legacy_nonce_digest,
                legacy_plan_hash,
                legacy_expires_at,
            ) = params
            if legacy_nonce_digest is not None:
                for existing in self.state["plans"].values():
                    if existing.get("legacy_nonce_digest") == legacy_nonce_digest:
                        raise LegacyNonceConflictError("duplicate legacy_nonce_digest")
            self.state["plans"][plan_id] = {
                "plan_id": plan_id,
                "tool_name": tool_name,
                "owner_issuer": owner_issuer,
                "owner_tenant": owner_tenant,
                "owner_subject": owner_subject,
                "graphspace": graphspace,
                "graph": graph,
                "payload_json": json.loads(payload_json),
                "payload_digest": payload_digest,
                "status": status,
                "version": 1,
                "fence": 0,
                "lease_holder": None,
                "lease_expires_at": None,
                "confirmed_at": None,
                "created_at": time.time(),
                "updated_at": time.time(),
                "expires_at": float(expires_at),
                "summary_json": json.loads(summary_json),
                "legacy_nonce_digest": legacy_nonce_digest,
                "legacy_plan_hash": legacy_plan_hash,
                "legacy_expires_at": legacy_expires_at,
            }
        elif q.startswith("INSERT INTO plan_operations"):
            plan_id, operation_id, ordinal, kind, target_json, status = params
            self.state["ops"].append(
                {
                    "plan_id": plan_id,
                    "operation_id": operation_id,
                    "ordinal": ordinal,
                    "kind": kind,
                    "target_json": json.loads(target_json),
                    "status": status,
                    "attempt": 0,
                    "attempt_token": None,
                    "reconciled": False,
                    "apply_status": None,
                    "receipt_json": None,
                }
            )
        elif q.startswith("UPDATE plan_operations SET status = %s, attempt = %s, attempt_token = %s"):
            status, attempt, attempt_token, plan_id, operation_id = params
            for op in self.state["ops"]:
                if op["plan_id"] == plan_id and op["operation_id"] == operation_id:
                    op["status"] = status
                    op["attempt"] = attempt
                    op["attempt_token"] = attempt_token
                    op["reconciled"] = False
        elif q.startswith("UPDATE write_plans SET status = %s, lease_holder = CASE"):
            status, keep_lease_1, keep_lease_2, plan_id = params
            row = self.state["plans"][plan_id]
            row["status"] = status
            if not keep_lease_1:
                row["lease_holder"] = None
            if not keep_lease_2:
                row["lease_expires_at"] = None
            row["version"] += 1
        elif q.startswith("INSERT INTO event_outbox"):
            event_id, deployment, graphspace, graph, uri, kind, resource_version = params
            if not any(e["event_id"] == event_id for e in self.state["outbox"]):
                self.state["outbox"].append(
                    {
                        "seq": len(self.state["outbox"]) + 1,
                        "event_id": event_id,
                        "deployment": deployment,
                        "graphspace": graphspace,
                        "graph": graph,
                        "uri": uri,
                        "kind": kind,
                        "resource_version": resource_version,
                    }
                )

    def _matches_owner(self, row: dict[str, Any], issuer: str, tenant: str, subject: str) -> bool:
        return row["owner_issuer"] == issuer and row["owner_tenant"] == tenant and row["owner_subject"] == subject

    async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        q = " ".join(query.split())
        if q == "SELECT 1 AS ok":
            return {"ok": 1}
        if "FROM write_plans WHERE legacy_nonce_digest = %s" in q:
            nonce_digest, issuer, tenant, subject = params
            for row in self.state["plans"].values():
                if row.get("legacy_nonce_digest") == nonce_digest and self._matches_owner(row, issuer, tenant, subject):
                    return dict(row)
            return None
        if "FROM write_plans WHERE legacy_plan_hash = %s" in q:
            plan_hash, issuer, tenant, subject = params
            matches = [
                row
                for row in self.state["plans"].values()
                if row.get("legacy_plan_hash") == plan_hash and self._matches_owner(row, issuer, tenant, subject)
            ]
            if not matches:
                return None
            matches.sort(key=lambda r: (r["created_at"], r["plan_id"]), reverse=True)
            return dict(matches[0])
        if q.startswith("SELECT payload_json, status FROM write_plans WHERE plan_id = %s"):
            plan_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if row and self._matches_owner(row, issuer, tenant, subject):
                return {"payload_json": row["payload_json"], "status": row["status"]}
            return None
        if q.startswith("SELECT plan_id, tool_name, payload_json, payload_digest, status"):
            plan_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if row and self._matches_owner(row, issuer, tenant, subject):
                return dict(row)
            return None
        if q.startswith("SELECT plan_id, tool_name, owner_tenant"):
            plan_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if row and self._matches_owner(row, issuer, tenant, subject):
                return dict(row)
            return None
        if q.startswith("SELECT status, payload_json, (lease_expires_at IS NULL"):
            plan_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if not row or not self._matches_owner(row, issuer, tenant, subject):
                return None
            now = time.time()
            return {
                "status": row["status"],
                "payload_json": row["payload_json"],
                "lease_available": row["lease_expires_at"] is None or row["lease_expires_at"] <= now,
                "not_expired": row["expires_at"] > now,
            }
        if q.startswith("UPDATE write_plans SET status = %s, confirmed_at = COALESCE(confirmed_at, NOW())"):
            target_status, owner_token, lease_secs, plan_id, issuer, tenant, subject, expected_status = params
            row = self.state["plans"].get(plan_id)
            now = time.time()
            if (
                row
                and self._matches_owner(row, issuer, tenant, subject)
                and row["status"] == expected_status
                and row["expires_at"] > now
                and (row["lease_expires_at"] is None or row["lease_expires_at"] <= now)
            ):
                row["status"] = target_status
                row["confirmed_at"] = row["confirmed_at"] or now
                row["lease_holder"] = owner_token
                row["lease_expires_at"] = now + float(lease_secs)
                row["fence"] += 1
                row["version"] += 1
                return {"status": row["status"]}
            return None
        if q.startswith("SELECT lease_holder, (lease_expires_at IS NOT NULL"):
            plan_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if not row or not self._matches_owner(row, issuer, tenant, subject):
                return None
            return {
                "lease_holder": row["lease_holder"],
                "lease_active": row["lease_expires_at"] is not None and row["lease_expires_at"] > time.time(),
            }
        if q.startswith("SELECT status, attempt FROM plan_operations"):
            plan_id, op_id = params
            for op in self.state["ops"]:
                if op["plan_id"] == plan_id and op["operation_id"] == op_id:
                    return {"status": op["status"], "attempt": op["attempt"]}
            return None
        if q.startswith("UPDATE write_plans SET lease_expires_at = NOW() + make_interval"):
            lease_secs, plan_id, issuer, tenant, subject, owner = params
            row = self.state["plans"].get(plan_id)
            now = time.time()
            if (
                row
                and self._matches_owner(row, issuer, tenant, subject)
                and row["lease_holder"] == owner
                and row["lease_expires_at"] is not None
                and row["lease_expires_at"] > now
            ):
                row["lease_expires_at"] = now + float(lease_secs)
                return {"plan_id": plan_id}
            return None
        if q.startswith("SELECT o.status, o.attempt, o.attempt_token, p.lease_holder"):
            plan_id, op_id, issuer, tenant, subject = params
            row = self.state["plans"].get(plan_id)
            if not row or not self._matches_owner(row, issuer, tenant, subject):
                return None
            for op in self.state["ops"]:
                if op["plan_id"] == plan_id and op["operation_id"] == op_id:
                    return {
                        "status": op["status"],
                        "attempt": op["attempt"],
                        "attempt_token": op["attempt_token"],
                        "lease_holder": row["lease_holder"],
                        "lease_active": row["lease_expires_at"] is not None and row["lease_expires_at"] > time.time(),
                    }
            return None
        if q.startswith("UPDATE plan_operations SET status = %s, attempt = %s, apply_status = %s"):
            op_status, attempt, apply_status, receipt_json, plan_id, op_id, expected_status, expected_attempt, token = (
                params
            )
            for op in self.state["ops"]:
                if (
                    op["plan_id"] == plan_id
                    and op["operation_id"] == op_id
                    and op["status"] == expected_status
                    and op["attempt"] == expected_attempt
                    and op["attempt_token"] == token
                ):
                    op["status"] = op_status
                    op["attempt"] = attempt
                    op["apply_status"] = apply_status
                    op["receipt_json"] = json.loads(receipt_json)
                    return {"operation_id": op_id}
            return None
        if q.startswith("SELECT status, graphspace, graph, payload_json, version FROM write_plans"):
            (plan_id,) = params
            row = self.state["plans"].get(plan_id)
            return dict(row) if row else None
        if q.startswith("UPDATE write_plans SET status = %s, confirmed_at = CASE"):
            target_status, _target2, plan_id, issuer, tenant, subject, expected_status = params
            row = self.state["plans"].get(plan_id)
            if row and self._matches_owner(row, issuer, tenant, subject) and row["status"] == expected_status:
                row["status"] = target_status
                row["version"] += 1
                return {"version": row["version"]}
            return None
        return None

    async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        q = " ".join(query.split())
        if "FROM plan_operations" in q:
            plan_id = params[0]
            ops = [dict(op) for op in self.state["ops"] if op["plan_id"] == plan_id]
            ops.sort(key=lambda o: (o["ordinal"], o["operation_id"]))
            return ops
        if "FROM write_plans" in q:
            issuer, tenant, subject = params[0], params[1], params[2]
            rows = [dict(r) for r in self.state["plans"].values() if self._matches_owner(r, issuer, tenant, subject)]
            rows.sort(key=lambda r: (r["created_at"], r["plan_id"]), reverse=True)
            return rows
        return []


class _UnifiedFakePostgresPool:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {"plans": {}, "ops": [], "outbox": []}

    async def acquire(self) -> _UnifiedFakePostgresConn:
        return _UnifiedFakePostgresConn(self.state)

    async def release(self, conn: _UnifiedFakePostgresConn, exc: BaseException | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def test_postgres_mode_works_across_instances_and_unwritable_state_dir_without_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool = _UnifiedFakePostgresPool()

    # Instance A has an UNWRITABLE state_dir (occupied by a regular file)!
    unwritable_state_a = tmp_path / "occupied-file-not-a-dir"
    unwritable_state_a.write_text("read-only-container", encoding="utf-8")

    # Instance B has a completely separate empty state_dir!
    state_dir_b = tmp_path / "instance_b_state"
    state_dir_b.mkdir()

    cfg_a = MCPConfig(
        readonly=False,
        plan_store_backend="postgres",
        plan_store_dsn="postgresql://mock/shared",
        write_instance_count=2,
        state_dir=unwritable_state_a,
    )
    cfg_b = MCPConfig(
        readonly=False,
        plan_store_backend="postgres",
        plan_store_dsn="postgresql://mock/shared",
        write_instance_count=2,
        state_dir=state_dir_b,
    )

    rt_a = build_runtime(cfg_a)
    rt_a.plan_store = PostgresPlanStore("postgresql://mock/shared", pool=pool)
    rt_b = build_runtime(cfg_b)
    rt_b.plan_store = PostgresPlanStore("postgresql://mock/shared", pool=pool)

    schema_state = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: schema_state)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(schema_state))
    monkeypatch.setattr(manage_graph_data_module, "_fetch_live_schema", _graph_schema)
    edge_state = {"exists": True}

    def fake_read(query: str) -> dict[str, Any]:
        if query.endswith(".limit(2).id()"):
            data = ["edge-pg-1"] if edge_state["exists"] else []
        elif query == "g.E('edge-pg-1').limit(2).elementMap()":
            data = [{"id": "edge-pg-1", "label": "knows"}] if edge_state["exists"] else []
        else:
            data = [1]
        return {"ok": True, "data": {"data": data}}

    def fake_write(query: str, **_kwargs: Any) -> dict[str, Any]:
        edge_state["exists"] = False
        return {"ok": True, "data": {"affected": 1}}

    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_write", fake_write)

    # Instance A prepares schema + delete plans despite unwritable local state_dir!
    tok_a = set_current_runtime(rt_a)
    try:
        schema_op = _pk_op("pg_compat_pk")
        dry_schema = server.apply_schema_tool(mode="dry_run", operations=schema_op)
        assert dry_schema["ok"] is True

        prep_schema = server.prepare_write_tool(kind="schema", mode="dry_run", operations=_pk_op("pg_prepared_pk"))
        assert prep_schema["ok"] is True

        dry_del = server.delete_graph_data_tool(change_plan=_delete_edge_change_plan(), dry_run=True)
        assert dry_del["ok"] is True

        # Reusing the same nonce in PG mode is rejected cleanly via unique constraint.
        dup_dry = manage_schema_module.manage_schema(
            mode="dry_run",
            operations=schema_op,
            nonce=dry_schema["data"]["plan_context"]["nonce"],
        )
        assert dup_dry["ok"] is False
        assert dup_dry["error"]["type"] == "PLAN_HASH_MISMATCH"
    finally:
        reset_current_runtime(tok_a)

    # Instance B (different state_dir!) confirms Instance A's plans via compat AND canonical paths!
    tok_b = set_current_runtime(rt_b)
    try:
        applied_schema = server.apply_schema_tool(
            mode="apply",
            operations=schema_op,
            confirm=True,
            plan_hash=dry_schema["data"]["plan_hash"],
            nonce=dry_schema["data"]["plan_context"]["nonce"],
            expires_at=dry_schema["data"]["plan_context"]["expires_at"],
        )
        assert applied_schema["ok"] is True
        assert applied_schema["data"]["status"] == "APPLIED"

        confirmed_del = server.delete_graph_data_tool(
            change_plan=_delete_edge_change_plan(),
            dry_run=False,
            confirm=True,
            plan_hash=dry_del["data"]["plan_hash"],
            nonce=dry_del["data"]["plan_context"]["nonce"],
            expires_at=dry_del["data"]["plan_context"]["expires_at"],
        )
        assert confirmed_del["ok"] is True
        assert confirmed_del["data"]["status"] == "APPLIED"

        confirmed_prep = server.confirm_write_tool(prep_schema["data"]["plan_id"])
        assert confirmed_prep["ok"] is True
        assert confirmed_prep["data"]["status"] == "APPLIED"
    finally:
        reset_current_runtime(tok_b)

    # Replay on Instance A sees APPLIED in Postgres and returns PLAN_ALREADY_USED.
    tok_a2 = set_current_runtime(rt_a)
    try:
        replay = server.apply_schema_tool(
            mode="apply",
            operations=schema_op,
            confirm=True,
            plan_hash=dry_schema["data"]["plan_hash"],
            nonce=dry_schema["data"]["plan_context"]["nonce"],
            expires_at=dry_schema["data"]["plan_context"]["expires_at"],
        )
        assert replay["ok"] is False
        assert replay["error"]["type"] == "PLAN_ALREADY_USED"
    finally:
        reset_current_runtime(tok_a2)

    # Zero local confirmations.sqlite3 files created, and Postgres outbox received events for all 3 writes!
    assert not (state_dir_b / ConfirmationStore.DATABASE_NAME).exists()
    assert len(pool.state["outbox"]) >= 6


# ---------------------------------------------------------------------------
# 7. Minor legacy wrapper & actor-scoping regressions
# ---------------------------------------------------------------------------


def test_delete_graph_data_dry_run_with_confirm_true_is_not_treated_as_confirmed_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = MCPConfig(readonly=False, state_dir=tmp_path)
    rt = build_runtime(cfg)
    begin_calls = 0
    orig_begin = rt.begin_write

    def tracked_begin() -> None:
        nonlocal begin_calls
        begin_calls += 1
        orig_begin()

    monkeypatch.setattr(rt, "begin_write", tracked_begin)
    published: list[tuple[str, str]] = []
    monkeypatch.setattr(
        server,
        "_invalidate_and_publish_resource",
        lambda kind, *, event_kind="updated": published.append((kind, event_kind)),
    )
    monkeypatch.setattr(manage_graph_data_module, "_fetch_live_schema", _graph_schema)
    monkeypatch.setattr(
        manage_graph_data_module.gremlin_tools,
        "execute_gremlin_read",
        lambda q: {"ok": True, "data": {"data": ["edge-dry-1"] if q.endswith(".limit(2).id()") else [1]}},
    )

    tok = set_current_runtime(rt)
    try:
        res = server.delete_graph_data_tool(
            change_plan=_delete_edge_change_plan(),
            dry_run=True,
            confirm=True,
        )
    finally:
        reset_current_runtime(tok)

    assert res["ok"] is True
    assert begin_calls == 0
    assert published == []


def test_confirmation_store_actor_scoping_on_consumed_and_operations(tmp_path: Path) -> None:
    store = ConfirmationStore(tmp_path)
    alice = Actor(issuer="http-bearer", tenant="t1", subject="alice", scopes=frozenset({"mcp:write"}))
    bob = Actor(issuer="http-bearer", tenant="t1", subject="bob", scopes=frozenset({"mcp:write"}))
    expires_at = int(time.time()) + 120

    tok = set_current_actor(alice)
    try:
        store.issue(nonce="n-scoped", plan_hash="h-scoped", expires_at=expires_at, plan_payload={"a": 1})
        store.consume(nonce="n-scoped", plan_hash="h-scoped", expires_at=expires_at)
        assert store.has_consumed("n-scoped") is True
        assert store.operation_for_nonce("n-scoped") is not None
        assert store.operation_for_plan("h-scoped") is not None
    finally:
        reset_current_actor(tok)

    tok_bob = set_current_actor(bob)
    try:
        assert store.has_consumed("n-scoped") is False
        assert store.operation_for_nonce("n-scoped") is None
        assert store.operation_for_plan("h-scoped") is None
    finally:
        reset_current_actor(tok_bob)


def test_concurrent_compat_confirm_has_single_winner_and_single_backend_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    state = _empty_schema()
    create_count = 0
    lock = threading.Lock()

    def on_create() -> None:
        nonlocal create_count
        with lock:
            create_count += 1
        time.sleep(0.05)

    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state)
    monkeypatch.setattr(
        manage_schema_module,
        "_schema_manager",
        lambda: _RecordingSchemaManager(state, on_create=on_create),
    )

    op = _pk_op("concurrent_pk")
    dry = server.apply_schema_tool(mode="dry_run", operations=op)
    assert dry["ok"] is True

    def attempt(_: int) -> dict[str, Any]:
        return server.apply_schema_tool(
            mode="apply",
            operations=op,
            confirm=True,
            plan_hash=dry["data"]["plan_hash"],
            nonce=dry["data"]["plan_context"]["nonce"],
            expires_at=dry["data"]["plan_context"]["expires_at"],
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, range(6)))

    assert create_count == 1
    assert sum(1 for r in results if r["ok"] is True) == 1
    losers = [r for r in results if r["ok"] is False]
    assert len(losers) == 5
    assert all(r["error"]["type"] in {"WRITE_CONFLICT", "PLAN_ALREADY_USED"} for r in losers)
    assert plan_store_from_config().get_plan_record(dry["data"]["plan_id"])["status"] == PlanStatus.APPLIED.value


def test_compat_confirm_enforces_actor_ownership_isolation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    state = _empty_schema()
    monkeypatch.setattr(manage_schema_module.schema_tools, "get_live_schema", lambda: state)
    monkeypatch.setattr(manage_schema_module, "_schema_manager", lambda: _RecordingSchemaManager(state))

    alice = Actor(issuer="http-bearer", tenant="t1", subject="alice", scopes=frozenset({"mcp:read", "mcp:write"}))
    bob = Actor(issuer="http-bearer", tenant="t1", subject="bob", scopes=frozenset({"mcp:read", "mcp:write"}))
    op = _pk_op("alice_only_pk")

    tok_a = set_current_actor(alice)
    try:
        dry = server.apply_schema_tool(mode="dry_run", operations=op)
        assert dry["ok"] is True
        plan_id = dry["data"]["plan_id"]
    finally:
        reset_current_actor(tok_a)

    # Bob cannot confirm Alice's plan via legacy locator; Alice's plan remains ISSUED.
    tok_b = set_current_actor(bob)
    try:
        hijack = server.apply_schema_tool(
            mode="apply",
            operations=op,
            confirm=True,
            plan_hash=dry["data"]["plan_hash"],
            nonce=dry["data"]["plan_context"]["nonce"],
            expires_at=dry["data"]["plan_context"]["expires_at"],
        )
        assert hijack["ok"] is False
        assert hijack["error"]["type"] == "PLAN_HASH_MISMATCH"
    finally:
        reset_current_actor(tok_b)

    # Alice can still confirm her own plan cleanly.
    tok_a2 = set_current_actor(alice)
    try:
        applied = server.apply_schema_tool(
            mode="apply",
            operations=op,
            confirm=True,
            plan_hash=dry["data"]["plan_hash"],
            nonce=dry["data"]["plan_context"]["nonce"],
            expires_at=dry["data"]["plan_context"]["expires_at"],
        )
        assert applied["ok"] is True
        assert applied["data"]["plan_id"] == plan_id
        assert applied["data"]["status"] == "APPLIED"
    finally:
        reset_current_actor(tok_a2)


def test_compat_delete_graph_data_unknown_and_reconcile_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(manage_graph_data_module, "_fetch_live_schema", _graph_schema)
    edge_state = {"exists": True}
    element_reads = 0

    def fake_read(query: str) -> dict[str, Any]:
        nonlocal element_reads
        if query.endswith(".limit(2).id()"):
            data = ["edge-unk-1"] if edge_state["exists"] else []
        elif query == "g.E('edge-unk-1').limit(2).elementMap()":
            element_reads += 1
            data = [{"id": "edge-unk-1", "label": "knows"}] if edge_state["exists"] else []
        else:
            data = [1]
        return {"ok": True, "data": {"data": data}}

    def flaky_write(query: str, **_kwargs: Any) -> dict[str, Any]:
        # Simulate write succeeding on backend but response timing out before client receives it.
        edge_state["exists"] = False
        raise TimeoutError("gateway timeout after drop")

    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_read", fake_read)
    monkeypatch.setattr(manage_graph_data_module.gremlin_tools, "execute_gremlin_write", flaky_write)

    dry = server.delete_graph_data_tool(change_plan=_delete_edge_change_plan(), dry_run=True)
    assert dry["ok"] is True
    plan_id = dry["data"]["plan_id"]

    first = server.delete_graph_data_tool(
        change_plan=_delete_edge_change_plan(),
        dry_run=False,
        confirm=True,
        plan_hash=dry["data"]["plan_hash"],
        nonce=dry["data"]["plan_context"]["nonce"],
        expires_at=dry["data"]["plan_context"]["expires_at"],
    )
    assert first["ok"] is False
    assert first["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"
    assert first["error"]["details"]["plan_id"] == plan_id

    # Re-confirming via compat locator MUST report WRITE_OUTCOME_UNKNOWN, never PLAN_HASH_MISMATCH.
    retry = server.delete_graph_data_tool(
        change_plan=_delete_edge_change_plan(),
        dry_run=False,
        confirm=True,
        plan_hash=dry["data"]["plan_hash"],
        nonce=dry["data"]["plan_context"]["nonce"],
        expires_at=dry["data"]["plan_context"]["expires_at"],
    )
    assert retry["ok"] is False
    assert retry["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"
    assert retry["error"]["details"]["plan_id"] == plan_id
    assert "reconcile_write_tool" in (retry["error"].get("suggestion") or "")

    # Reconcile actually invokes the graph reader and confirms the edge is gone -> APPLIED!
    reads_before = element_reads
    reconciled = server.reconcile_write_tool(plan_id)
    assert reconciled["ok"] is True
    assert reconciled["data"]["status"] == "APPLIED"
    assert element_reads > reads_before
    assert reconciled["data"]["operations"][0]["receipt"]["reason_code"] == "RECONCILED_CURRENT_STATE"
