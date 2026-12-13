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

"""Contract tests for plan serialization, legacy locator backfill, PG leases, and task status wire format."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from hugegraph_mcp import resources, server
from hugegraph_mcp import runtime as runtime_mod
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.confirmable_workflow import nonce_digest, resolve_legacy_plan_for_confirm
from hugegraph_mcp.confirmation_store import ConfirmationStore
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.stores.base import (
    Actor,
    Lease,
    LeaseConflictError,
    PlanOutcome,
    SyncToAsyncPlanStoreAdapter,
    default_stdio_actor,
)
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.write_plan import ApplyReceipt, ApplyStatus, GraphTarget, OperationPlan, PlanStatus, WritePlan


def test_read_plan_resource_serializes_nested_mapping_proxy_on_sqlite(tmp_path: Path) -> None:
    """SQLite PlanView.operations unfreezes nested MappingProxyType targets for JSON."""
    cfg = MCPConfig(state_dir=tmp_path)
    sync_store = SQLitePlanStore.from_config(cfg)
    now = int(time.time())
    actor = default_stdio_actor()
    plan = WritePlan(
        plan_id="wp_nested_schema_001",
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
        principal="admin",
        operations=(
            OperationPlan(
                operation_id="op_1",
                kind="create_vertex_label",
                target={
                    "schema_kind": "vertex_label",
                    "name": "person",
                    "operation": {
                        "type": "create_vertex_label",
                        "properties": ["name", "age"],
                        "nested": {"nullable_keys": ["age"]},
                    },
                },
                expected_state={"exists": False},
                desired_state={"exists": True},
            ),
        ),
        payload_digest="digest_nested_001",
        schema_fingerprint="fp_001",
        status=PlanStatus.ISSUED,
        created_at=now,
        expires_at=now + 600,
    )
    sync_store.save_plan(plan, owner_principal=actor.principal_key)

    rt = runtime_mod.build_runtime(cfg)
    raw = asyncio.run(resources.read_plan_resource(plan.plan_id, runtime=rt, actor=actor))
    parsed = json.loads(raw)
    assert parsed["plan_id"] == "wp_nested_schema_001"
    assert parsed["operations"][0]["target"]["operation"]["nested"]["nullable_keys"] == ["age"]


def test_sqlite_legacy_migration_backfills_linked_plan_locator_and_guards_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading from split-ledger layout backfills legacy locators using owner_principal ownership checks."""
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    cfg = MCPConfig(state_dir=tmp_path)
    now = int(time.time())
    stdio_actor = default_stdio_actor()
    bearer_actor = Actor(issuer="bearer", tenant="tenant-a", subject="alice", scopes=frozenset({"mcp:write"}))
    other_bearer = Actor(issuer="bearer", tenant="tenant-b", subject="bob", scopes=frozenset({"mcp:write"}))

    # Step 1: Seed write_plans.sqlite3 with realistic HugeGraph DB username ("admin") in `principal`
    # and distinct actor JSON identities in `owner_principal`, simulating pre-unification split layout.
    store = SQLitePlanStore.from_config(cfg)
    store.prepare()

    def _make_plan(plan_id: str, *, status: PlanStatus = PlanStatus.ISSUED) -> WritePlan:
        return WritePlan(
            plan_id=plan_id,
            tool_name="apply_schema_tool",
            graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
            principal="admin",
            operations=(
                OperationPlan(
                    operation_id=f"op_{plan_id}",
                    kind="create_property_key",
                    target={"name": f"prop_{plan_id}"},
                    expected_state={"exists": False},
                    desired_state={"exists": True},
                ),
            ),
            payload_digest=f"digest_{plan_id}",
            schema_fingerprint=None,
            status=status,
            created_at=now,
            expires_at=now + 600,
        )

    store.save_plan(_make_plan("wp_upgrade_stdio"), owner_principal=stdio_actor.principal_key)
    store.save_plan(_make_plan("wp_upgrade_bearer"), owner_principal=bearer_actor.principal_key)
    store.save_plan(_make_plan("wp_upgrade_ownerless_stdio"), owner_principal="")
    store.save_plan(_make_plan("wp_upgrade_ownerless_bearer_reject"), owner_principal="")
    store.save_plan(_make_plan("wp_upgrade_consumed"), owner_principal=stdio_actor.principal_key)
    store.save_plan(_make_plan("wp_upgrade_wrong_owner"), owner_principal=other_bearer.principal_key)

    # Simulate a database that ran an earlier v1 backfill (value='1') so upgrade re-runs safely.
    with closing(sqlite3.connect(store.database_path, timeout=30)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO plan_store_meta (key, value) VALUES ('legacy_linked_locator_backfill_done', '1')"
        )
        conn.execute("INSERT OR IGNORE INTO plan_store_meta (key, value) VALUES ('legacy_migration_done', '1')")

    # Step 2: Seed pre-upgrade confirmations.sqlite3 with linked plan_id rows.
    legacy_store = ConfirmationStore.from_config()

    def _seed_legacy_issued(
        *,
        nonce: str,
        plan_hash: str,
        expires_at: int,
        plan_id: str,
        owner_principal: str,
    ) -> None:
        legacy_store.issue(
            nonce=nonce,
            plan_hash=plan_hash,
            expires_at=expires_at,
            plan_payload={"operations": [{"type": "create_property_key", "name": f"prop_{plan_id}"}]},
        )
        legacy_store.bind_plan_id(nonce=nonce, plan_id=plan_id)
        with closing(sqlite3.connect(legacy_store.database_path, timeout=30)) as lconn, lconn:
            lconn.execute(
                "UPDATE issued_confirmations SET owner_principal = ? WHERE nonce_digest = ?",
                (owner_principal, nonce_digest(nonce)),
            )

    active_nonce = "nonce-active-stdio-1"
    active_hash = "hash_active_stdio_1"
    active_expires = now + 500
    _seed_legacy_issued(
        nonce=active_nonce,
        plan_hash=active_hash,
        expires_at=active_expires,
        plan_id="wp_upgrade_stdio",
        owner_principal=stdio_actor.principal_key,
    )

    bearer_nonce = "nonce-active-bearer-2"
    bearer_hash = "hash_active_bearer_2"
    bearer_expires = now + 500
    _seed_legacy_issued(
        nonce=bearer_nonce,
        plan_hash=bearer_hash,
        expires_at=bearer_expires,
        plan_id="wp_upgrade_bearer",
        owner_principal=bearer_actor.principal_key,
    )

    ownerless_stdio_nonce = "nonce-ownerless-stdio-3"
    ownerless_stdio_hash = "hash_ownerless_stdio_3"
    _seed_legacy_issued(
        nonce=ownerless_stdio_nonce,
        plan_hash=ownerless_stdio_hash,
        expires_at=now + 500,
        plan_id="wp_upgrade_ownerless_stdio",
        owner_principal=stdio_actor.principal_key,
    )

    # An older ownerless ("") canonical plan must NOT be claimed by a non-local-stdio bearer confirmation.
    _seed_legacy_issued(
        nonce="nonce-ownerless-bearer-reject-4",
        plan_hash="hash_ownerless_bearer_reject_4",
        expires_at=now + 500,
        plan_id="wp_upgrade_ownerless_bearer_reject",
        owner_principal=bearer_actor.principal_key,
    )

    # Consumed linked confirmation must NEVER be backfilled as executable.
    consumed_nonce = "nonce-consumed-upgrade-5"
    consumed_hash = "hash_consumed_upgrade_5"
    consumed_expires = now + 500
    legacy_store.issue(nonce=consumed_nonce, plan_hash=consumed_hash, expires_at=consumed_expires)
    legacy_store.bind_plan_id(nonce=consumed_nonce, plan_id="wp_upgrade_consumed")
    legacy_store.consume(nonce=consumed_nonce, plan_hash=consumed_hash, expires_at=consumed_expires)
    with closing(sqlite3.connect(legacy_store.database_path, timeout=30)) as lconn, lconn:
        lconn.execute(
            """
            INSERT OR IGNORE INTO issued_confirmations
                (nonce_digest, plan_hash, expires_at, issued_at, owner_principal, plan_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                nonce_digest(consumed_nonce),
                consumed_hash,
                consumed_expires,
                now,
                stdio_actor.principal_key,
                "wp_upgrade_consumed",
            ),
        )

    # Mismatched owner_principal must be rejected (not backfilled).
    _seed_legacy_issued(
        nonce="nonce-wrong-owner-6",
        plan_hash="hash_wrong_owner_6",
        expires_at=now + 500,
        plan_id="wp_upgrade_wrong_owner",
        owner_principal=bearer_actor.principal_key,
    )

    # Step 3: Re-open SQLitePlanStore to trigger linked locator backfill.
    upgraded_store = SQLitePlanStore.from_config(cfg)
    upgraded_store.prepare()

    # Active stdio linked plan (principal="admin", owner_principal=JSON actor key) is backfilled cleanly.
    active_rec = upgraded_store.get_plan_record("wp_upgrade_stdio")
    assert active_rec is not None
    assert active_rec["status"] == PlanStatus.ISSUED.value
    assert active_rec["expires_at"] == now + 600
    assert active_rec["legacy_plan_hash"] == active_hash
    assert active_rec["legacy_expires_at"] == active_expires
    assert upgraded_store.get_plan(SQLitePlanStore.legacy_plan_id(active_hash)) is None

    resolved_rec, _resolved_store, err = resolve_legacy_plan_for_confirm(
        plan_hash=active_hash,
        nonce=active_nonce,
        expires_at=active_expires,
        expected_tool_names={"apply_schema_tool"},
        source="apply_schema_tool",
        mismatch_message="mismatch",
        expired_message="expired",
        suggestion="retry",
    )
    assert err is None
    assert resolved_rec is not None
    assert resolved_rec["plan_id"] == "wp_upgrade_stdio"

    # Active bearer linked plan (principal="admin", matching bearer owner_principal) is also backfilled.
    bearer_rec = upgraded_store.get_plan_record("wp_upgrade_bearer")
    assert bearer_rec is not None
    assert bearer_rec["legacy_plan_hash"] == bearer_hash
    assert bearer_rec["legacy_nonce_digest"] == nonce_digest(bearer_nonce)

    # Older ownerless canonical plan matches local-stdio, but rejects HTTP bearer actor.
    ownerless_stdio_rec = upgraded_store.get_plan_record("wp_upgrade_ownerless_stdio")
    assert ownerless_stdio_rec is not None
    assert ownerless_stdio_rec["legacy_plan_hash"] == ownerless_stdio_hash

    ownerless_bearer_rec = upgraded_store.get_plan_record("wp_upgrade_ownerless_bearer_reject")
    assert ownerless_bearer_rec is not None
    assert ownerless_bearer_rec["legacy_nonce_digest"] is None

    # Consumed confirmation was NOT backfilled onto wp_upgrade_consumed and still rejects replay.
    consumed_rec = upgraded_store.get_plan_record("wp_upgrade_consumed")
    assert consumed_rec is not None
    assert consumed_rec["legacy_nonce_digest"] is None
    _rec2, _st2, consumed_err = resolve_legacy_plan_for_confirm(
        plan_hash=consumed_hash,
        nonce=consumed_nonce,
        expires_at=consumed_expires,
        expected_tool_names={"apply_schema_tool"},
        source="apply_schema_tool",
        mismatch_message="mismatch",
        expired_message="expired",
        suggestion="retry",
    )
    assert consumed_err is not None
    assert consumed_err["error"]["type"] == "WRITE_OUTCOME_UNKNOWN"

    # Ownership mismatch was NOT backfilled.
    wrong_owner_rec = upgraded_store.get_plan_record("wp_upgrade_wrong_owner")
    assert wrong_owner_rec is not None
    assert wrong_owner_rec["legacy_nonce_digest"] is None


def test_list_tasks_sends_canonical_uppercase_status_on_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_tasks validates case-insensitively and sends uppercase TaskStatus enum names."""
    monkeypatch.setenv("HUGEGRAPH_MCP_ADMIN_MODE", "true")
    captured: list[dict[str, Any]] = []

    class _FakeSession:
        def request_guard(self, **_kwargs):
            import contextlib

            return contextlib.nullcontext()

    class _FakeTaskAPI:
        def list_tasks(self, status=None, limit=None, *, ids=None, page=None):
            captured.append({"status": status, "limit": limit, "ids": ids, "page": page})
            return {"tasks": [{"id": 1, "task_status": "RUNNING", "task_progress": 10}], "page": None}

    class _FakeClient:
        session = _FakeSession()

        def task(self):
            return _FakeTaskAPI()

    monkeypatch.setattr("hugegraph_mcp.tools.task_tools._build_client", lambda _cfg: _FakeClient())

    for raw_status in ("running", "RUNNING", " Running "):
        res = server.list_tasks_tool(status=raw_status, limit=5)
        assert res["ok"] is True
        assert captured[-1]["status"] == "RUNNING"

    res_none = server.list_tasks_tool(limit=5)
    assert res_none["ok"] is True
    assert captured[-1]["status"] is None

    bad = server.list_tasks_tool(status="bogus_state", limit=5)
    assert bad["ok"] is False
    assert bad["error"]["type"] == "VALIDATION_ERROR"


def test_postgres_finish_clears_both_lease_holder_and_lease_expires_at() -> None:
    """PostgresPlanStore.finish() clears lease_expires_at together with lease_holder."""
    executed_sql: list[str] = []

    class _FakeConn:
        async def fetchone(self, query: str, params=None):
            executed_sql.append(query)
            if "UPDATE write_plans" in query:
                return {"version": 2}
            return {
                "plan_id": "wp_pg_1",
                "tool_name": "apply_schema_tool",
                "status": PlanStatus.PARTIAL.value,
                "owner_tenant": "t1",
                "owner_subject": "u1",
                "graphspace": "DEFAULT",
                "graph": "hugegraph",
                "expires_at": int(time.time()) + 300,
                "version": 2,
                "summary_json": {},
            }

        async def fetchall(self, query: str, params=None):
            return []

        async def execute(self, query: str, params=None):
            executed_sql.append(query)

    class _FakePool:
        def __init__(self) -> None:
            self.conn = _FakeConn()

        async def acquire(self):
            return self.conn

        async def release(self, conn, err):
            return None

    store = PostgresPlanStore("postgresql://unused")
    store._pool = _FakePool()  # type: ignore[assignment]
    actor = Actor(issuer="bearer", tenant="t1", subject="u1", scopes=frozenset({"mcp:write"}))
    lease = Lease(
        plan_id="wp_pg_1",
        holder="worker-1",
        fence=1,
        expires_at=time.time() + 60,
        plan_version=1,
    )
    view = asyncio.run(
        store.finish(
            lease,
            actor,
            expected_version=1,
            outcome=PlanOutcome(status=PlanStatus.PARTIAL, summary={"partial": True}),
        )
    )
    assert view.status is PlanStatus.PARTIAL
    update_sql = next(q for q in executed_sql if "UPDATE write_plans" in q)
    assert "lease_holder = NULL" in update_sql
    assert "lease_expires_at = NULL" in update_sql


def test_postgres_record_operation_rejects_unknown_or_already_recorded_operation() -> None:
    """PostgresPlanStore.record_operation() raises LeaseConflictError when op update matches 0 rows."""
    rolled_back: list[BaseException | None] = []

    class _FakeConn:
        async def fetchone(self, query: str, params=None):
            if "UPDATE write_plans" in query:
                return {"version": 2}
            if "UPDATE plan_operations" in query:
                return None
            return None

        async def fetchall(self, query: str, params=None):
            return []

        async def execute(self, query: str, params=None):
            return None

    class _FakePool:
        async def acquire(self):
            return _FakeConn()

        async def release(self, conn, err):
            rolled_back.append(err)

    store = PostgresPlanStore("postgresql://unused")
    store._pool = _FakePool()  # type: ignore[assignment]
    actor = Actor(issuer="bearer", tenant="t1", subject="u1", scopes=frozenset({"mcp:write"}))
    lease = Lease(plan_id="wp_pg_rec", holder="w1", fence=1, expires_at=time.time() + 60, plan_version=1)
    receipt = ApplyReceipt(
        plan_id="wp_pg_rec",
        operation_id="op_missing",
        attempt=1,
        status=ApplyStatus.APPLIED,
    )
    with pytest.raises(LeaseConflictError, match="not found or already has a recorded receipt"):
        asyncio.run(store.record_operation(lease, actor, "op_missing", expected_version=1, receipt=receipt))
    assert len(rolled_back) == 1
    assert isinstance(rolled_back[0], LeaseConflictError)


def test_sync_to_async_adapter_preserves_nested_target_without_mapping_proxy(tmp_path: Path) -> None:
    """SyncToAsyncPlanStoreAdapter.read() returns JSON-dumpable operations."""
    cfg = MCPConfig(state_dir=tmp_path)
    sync_store = SQLitePlanStore.from_config(cfg)
    adapter = SyncToAsyncPlanStoreAdapter(sync_store)
    now = int(time.time())
    actor = default_stdio_actor()
    plan = WritePlan(
        plan_id="wp_adapter_nested",
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
        principal="admin",
        operations=(
            OperationPlan(
                operation_id="op_1",
                kind="append_vertex_label",
                target={"operation": {"user_data": {"owner": "team-a"}}},
                expected_state={},
                desired_state={},
            ),
        ),
        payload_digest="digest_adapter_nested",
        schema_fingerprint=None,
        status=PlanStatus.ISSUED,
        created_at=now,
        expires_at=now + 600,
    )
    sync_store.save_plan(plan, owner_principal=actor.principal_key)
    view = asyncio.run(adapter.read(plan.plan_id, actor))
    serialized = json.dumps(view.to_public_dict())
    assert '"owner": "team-a"' in serialized
