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

"""Regression tests for PR #120 priority fixes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from hugegraph_mcp import resources, server
from hugegraph_mcp import runtime as runtime_mod
from hugegraph_mcp.artifacts import get_default_artifact_store
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.confirmable_workflow import nonce_digest, resolve_legacy_plan_for_confirm
from hugegraph_mcp.confirmation_store import ConfirmationStore
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.stores.base import (
    Actor,
    Lease,
    PlanOutcome,
    SyncToAsyncPlanStoreAdapter,
    default_stdio_actor,
)
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.write_plan import GraphTarget, OperationPlan, PlanStatus, WritePlan


def test_read_plan_resource_serializes_nested_mapping_proxy_on_sqlite(tmp_path: Path) -> None:
    """T09: SQLite PlanView.operations unfreezes nested MappingProxyType targets for JSON."""
    cfg = MCPConfig(state_dir=tmp_path)
    sync_store = SQLitePlanStore.from_config(cfg)
    now = int(time.time())
    actor = default_stdio_actor()
    plan = WritePlan(
        plan_id="wp_nested_schema_001",
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
        principal=actor.principal_key,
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
    sync_store.save_plan(plan)

    rt = runtime_mod.build_runtime(cfg)
    raw = asyncio.run(resources.read_plan_resource(plan.plan_id, runtime=rt, actor=actor))
    parsed = json.loads(raw)
    assert parsed["plan_id"] == "wp_nested_schema_001"
    assert parsed["operations"][0]["target"]["operation"]["nested"]["nullable_keys"] == ["age"]


def test_sqlite_legacy_migration_backfills_linked_plan_locator_and_guards_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T19: Upgrading from split-ledger layout backfills legacy locators onto linked canonical plans."""
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    cfg = MCPConfig(state_dir=tmp_path)
    now = int(time.time())
    actor = default_stdio_actor()

    # Step 1: Seed an existing v2 SQLite write_plans.sqlite3 with legacy_migration_done='1'
    # and canonical plans whose legacy locator columns are NULL (simulating pre-upgrade split layout).
    store = SQLitePlanStore.from_config(cfg)
    store.prepare()

    def _make_plan(plan_id: str, *, principal: str = actor.principal_key, status: PlanStatus = PlanStatus.ISSUED):
        return WritePlan(
            plan_id=plan_id,
            tool_name="apply_schema_tool",
            graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
            principal=principal,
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

    store.save_plan(_make_plan("wp_upgrade_active"))
    store.save_plan(_make_plan("wp_upgrade_consumed"))
    store.save_plan(_make_plan("wp_upgrade_wrong_owner", principal="other:principal"))

    # Simulate an already-migrated pre-unification database (legacy_migration_done set, backfill marker absent).
    with closing(sqlite3.connect(store.database_path, timeout=30)) as conn, conn:
        conn.execute("DELETE FROM plan_store_meta WHERE key = 'legacy_linked_locator_backfill_done'")
        conn.execute("INSERT OR IGNORE INTO plan_store_meta (key, value) VALUES ('legacy_migration_done', '1')")

    # Step 2: Seed pre-upgrade confirmations.sqlite3 with linked plan_id rows.
    legacy_store = ConfirmationStore.from_config()
    active_nonce = "nonce-active-upgrade-1"
    active_hash = "hash_active_upgrade_1"
    active_expires = now + 500
    legacy_store.issue(
        nonce=active_nonce,
        plan_hash=active_hash,
        expires_at=active_expires,
        plan_payload={"operations": [{"type": "create_property_key", "name": "prop_wp_upgrade_active"}]},
    )
    legacy_store.bind_plan_id(nonce=active_nonce, plan_id="wp_upgrade_active")

    # Consumed linked confirmation must NEVER be backfilled as executable.
    consumed_nonce = "nonce-consumed-upgrade-2"
    consumed_hash = "hash_consumed_upgrade_2"
    consumed_expires = now + 500
    legacy_store.issue(
        nonce=consumed_nonce,
        plan_hash=consumed_hash,
        expires_at=consumed_expires,
    )
    legacy_store.bind_plan_id(nonce=consumed_nonce, plan_id="wp_upgrade_consumed")
    legacy_store.consume(
        nonce=consumed_nonce,
        plan_hash=consumed_hash,
        expires_at=consumed_expires,
    )
    # Re-insert an issued row alongside the consumed row to test fail-closed consumed protection.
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
                actor.principal_key,
                "wp_upgrade_consumed",
            ),
        )

    # Mismatched owner_principal must be rejected (not backfilled).
    wrong_owner_nonce = "nonce-wrong-owner-3"
    wrong_owner_hash = "hash_wrong_owner_3"
    legacy_store.issue(
        nonce=wrong_owner_nonce,
        plan_hash=wrong_owner_hash,
        expires_at=now + 500,
    )
    legacy_store.bind_plan_id(nonce=wrong_owner_nonce, plan_id="wp_upgrade_wrong_owner")

    # Step 3: Re-open SQLitePlanStore to trigger one-time linked locator backfill.
    upgraded_store = SQLitePlanStore.from_config(cfg)
    upgraded_store.prepare()

    # Active unexpired linked plan is now resolvable via original legacy confirmation fields
    # without spawning a duplicate wp_legacy_* plan, and preserves canonical payload/expiry/status.
    active_rec = upgraded_store.get_plan_record("wp_upgrade_active")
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
    assert resolved_rec["plan_id"] == "wp_upgrade_active"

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
    """T17: list_tasks validates case-insensitively and sends uppercase TaskStatus enum names."""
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
    """Qodo #15: PostgresPlanStore.finish() clears lease_expires_at together with lease_holder."""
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


def test_readyz_does_not_leak_backend_exception_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Qodo #16: /readyz returns generic 'error' and logs full details server-side."""
    secret_error = "psycopg.OperationalError: host=pg-internal.corp:5432 password=topsecret refused"

    class _FailingPlanStore:
        def __init__(self) -> None:
            self.fail = False

        async def prepare(self) -> None:
            return None

        async def check_ready(self) -> None:
            if self.fail:
                raise RuntimeError(secret_error)

        async def close(self) -> None:
            return None

    fake_store = _FailingPlanStore()
    original_build = runtime_mod.build_runtime

    def _build_failing(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = fake_store  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_failing)
    cfg = MCPConfig(state_dir=tmp_path, transport="streamable-http")
    app = server.create_http_app(cfg, require_auth=True, verifier=None)

    # Check RuntimeContainer.check_ready directly and via unauthenticated HTTP /readyz.
    with caplog.at_level("ERROR", logger="hugegraph_mcp.runtime"), TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        fake_store.fail = True
        resp = client.get("/readyz")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "not_ready"
        assert body["checks"] == {"plan_store": "error"}
        assert secret_error not in resp.text
        assert "pg-internal.corp" not in resp.text
        assert "topsecret" not in resp.text
    assert any("Readiness check failed for plan_store" in rec.message for rec in caplog.records)


def test_artifact_manifest_never_stores_or_exposes_url_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo #19: Extraction artifacts store public identity only and sanitize legacy manifest URLs."""
    secret_url = "http://svc_user:s3cr3t_p4ss@hg-internal.example:8080"
    monkeypatch.setenv("HUGEGRAPH_URL", secret_url)
    monkeypatch.setenv("HUGEGRAPH_GRAPH_PATH", "PROD/finance")
    monkeypatch.setenv("HUGEGRAPH_MCP_DEPLOYMENT", "eu-west-1")
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))

    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.fetch_live_schema_or_none",
        lambda: {"vertexlabels": [{"name": "person"}], "edgelabels": []},
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.post",
        lambda *_args, **_kwargs: {
            "ok": True,
            "data": {
                "vertices": [{"label": "person", "properties": {"name": "Alice"}}],
                "edges": [],
                "raw_summary": "ok",
            },
        },
    )

    res = server.extract_graph_data_tool(
        text="Alice works at Acme.",
        output="artifact",
    )
    assert res["ok"] is True
    artifact_id = res["data"]["artifact_id"]

    # On-disk manifest must NOT contain URL or credentials.
    manifest_disk = (tmp_path / "artifacts" / artifact_id / "manifest.json").read_text(encoding="utf-8")
    assert "s3cr3t_p4ss" not in manifest_disk
    assert "svc_user" not in manifest_disk
    assert "hg-internal.example" not in manifest_disk
    disk_data = json.loads(manifest_disk)
    assert disk_data["target_graph"] == {
        "deployment": "eu-west-1",
        "graph": "finance",
        "graphspace": "PROD",
    }

    # Resource read returns sanitized public target_graph.
    cfg = MCPConfig.from_env()
    rt = runtime_mod.build_runtime(cfg)
    actor = default_stdio_actor()
    resource_text = asyncio.run(resources.read_artifact_manifest_resource(artifact_id, runtime=rt, actor=actor))
    assert "s3cr3t_p4ss" not in resource_text
    assert "svc_user" not in resource_text
    assert json.loads(resource_text)["manifest"]["target_graph"] == {
        "deployment": "eu-west-1",
        "graph": "finance",
        "graphspace": "PROD",
    }

    # Legacy manifest on disk containing a credentialed URL is sanitized before serialization.
    store = get_default_artifact_store(cfg)
    legacy_manifest = store.put(
        '{"vertices": []}',
        owner_key=actor.principal_key,
        tenant=actor.tenant,
        target_graph={"url": secret_url, "graph": "finance", "graphspace": "PROD"},
        kind="extraction_result",
    )
    legacy_text = asyncio.run(
        resources.read_artifact_manifest_resource(legacy_manifest.artifact_id, runtime=rt, actor=actor)
    )
    assert "s3cr3t_p4ss" not in legacy_text
    assert "svc_user" not in legacy_text
    assert "url" not in json.loads(legacy_text)["manifest"]["target_graph"]
    assert json.loads(legacy_text)["manifest"]["target_graph"] == {
        "graph": "finance",
        "graphspace": "PROD",
    }


def test_sync_to_async_adapter_preserves_nested_target_without_mapping_proxy(tmp_path: Path) -> None:
    """Direct adapter check that SyncToAsyncPlanStoreAdapter.read() returns JSON-dumpable operations."""
    cfg = MCPConfig(state_dir=tmp_path)
    sync_store = SQLitePlanStore.from_config(cfg)
    adapter = SyncToAsyncPlanStoreAdapter(sync_store)
    now = int(time.time())
    actor = default_stdio_actor()
    plan = WritePlan(
        plan_id="wp_adapter_nested",
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(graph_url=cfg.url, graph_name=cfg.graph, graphspace=cfg.graphspace),
        principal=actor.principal_key,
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
    sync_store.save_plan(plan)
    view = asyncio.run(adapter.read(plan.plan_id, actor))
    serialized = json.dumps(view.to_public_dict())
    assert '"owner": "team-a"' in serialized
