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

"""Comprehensive regression tests for PostgreSQL outbox notification reliability."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from mcp import types as mcp_types
from pydantic import AnyUrl, BaseModel, ValidationError
from starlette.testclient import TestClient

import hugegraph_mcp.runtime as runtime_mod
from hugegraph_mcp import server
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.events import InMemoryEventBus, OutboxEventRelay, OutboxPublisher, ResourceEvent
from hugegraph_mcp.notifications import SubscriptionManager, _send_resource_updated
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.resource_uri import build_graph_resource_uri
from hugegraph_mcp.resources import read_plan_resource, register_resources
from hugegraph_mcp.runtime import (
    ResourceCache,
    create_runtime_lifespan,
    reset_current_runtime,
    set_current_runtime,
)
from hugegraph_mcp.stores.base import Actor, default_stdio_actor
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.write_plan import (
    ApplyReceipt,
    ApplyStatus,
    GraphTarget,
    OperationPlan,
    PlanStatus,
    WritePlan,
)


def _make_plan(
    plan_id: str = "wp_outbox_1",
    *,
    graphspace: str = "DEFAULT",
    graph: str = "hugegraph",
) -> WritePlan:
    now = int(time.time())
    return WritePlan(
        plan_id=plan_id,
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(graph_url="http://127.0.0.1:8080", graph_name=graph, graphspace=graphspace),
        principal="default:local-operator",
        created_at=now,
        expires_at=now + 300,
        status=PlanStatus.ISSUED,
        schema_fingerprint="fp_outbox",
        operations=(
            OperationPlan(
                operation_id="op_1",
                kind="CREATE_PROPERTY_KEY",
                target={"name": "age"},
                expected_state={"exists": False},
                desired_state={"exists": True},
            ),
        ),
        payload_digest="digest_outbox",
    )


class _CursorResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row
        self.closed = False

    async def fetchone(self) -> dict[str, Any] | None:
        return self._row

    async def close(self) -> None:
        self.closed = True


class _InMemoryPgState:
    def __init__(self) -> None:
        self.next_seq = 0
        self.outbox: list[dict[str, Any]] = []
        self.plans: dict[str, dict[str, Any]] = {}
        self.ops: list[dict[str, Any]] = []
        self.advisory_locks: list[int] = []


class _InMemoryPgConn:
    def __init__(self, state: _InMemoryPgState) -> None:
        self.state = state

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        q = " ".join(query.split())
        if "pg_advisory_xact_lock" in q:
            self.state.advisory_locks.append(int(params[0]))
            return None
        if q.startswith("INSERT INTO event_outbox"):
            event_id, deployment, graphspace, graph, uri, kind, resource_version = params
            if any(row["event_id"] == event_id for row in self.state.outbox):
                return _CursorResult(None)
            self.state.next_seq += 1
            seq = self.state.next_seq
            self.state.outbox.append(
                {
                    "seq": seq,
                    "event_id": event_id,
                    "deployment": deployment,
                    "graphspace": graphspace,
                    "graph": graph,
                    "uri": uri,
                    "kind": kind,
                    "resource_version": resource_version,
                    "created_at": time.time(),
                }
            )
            return _CursorResult({"seq": seq})
        if q.startswith("UPDATE write_plans SET status = %s, lease_holder = NULL, lease_expires_at = NULL"):
            target_status, plan_id, expected_status = params
            plan = self.state.plans.get(plan_id)
            if plan and plan["status"] == expected_status:
                plan["status"] = target_status
                plan["lease_holder"] = None
                plan["lease_expires_at"] = None
                plan["version"] += 1
            return None
        if q.startswith("UPDATE write_plans SET lease_holder = NULL, lease_expires_at = NULL"):
            (plan_id,) = params
            plan = self.state.plans.get(plan_id)
            if plan:
                plan["lease_holder"] = None
                plan["lease_expires_at"] = None
            return None
        if q.startswith("UPDATE write_plans SET status = %s, lease_holder = CASE"):
            status, _keep1, _keep2, plan_id = params
            plan = self.state.plans.get(plan_id)
            if plan:
                plan["status"] = status
                plan["version"] += 1
            return None
        return None

    async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        q = " ".join(query.split())
        if q == "SELECT 1 AS ok":
            return {"ok": 1}
        if "COALESCE(MAX(seq), 0)" in q:
            max_seq = max((r["seq"] for r in self.state.outbox), default=0)
            return {"max_seq": max_seq}
        if "MIN(seq) AS min_seq" in q:
            min_seq = min((r["seq"] for r in self.state.outbox), default=None)
            return {"min_seq": min_seq}
        if "pg_try_advisory_xact_lock" in q:
            return {"locked": True}
        if "FROM plan_operations o JOIN write_plans p" in q:
            plan_id, op_id, issuer, tenant, subject = params
            plan = self.state.plans.get(plan_id)
            if not plan or (plan["owner_issuer"], plan["owner_tenant"], plan["owner_subject"]) != (
                issuer,
                tenant,
                subject,
            ):
                return None
            op = next((o for o in self.state.ops if o["plan_id"] == plan_id and o["operation_id"] == op_id), None)
            if not op:
                return None
            return {
                "status": op["status"],
                "attempt": op["attempt"],
                "attempt_token": op["attempt_token"],
                "lease_holder": plan["lease_holder"],
                "lease_active": True,
            }
        if q.startswith("UPDATE plan_operations SET status = %s"):
            op_status, _attempt, apply_status, receipt_json, plan_id, op_id, exp_status, exp_attempt, att_tok = params
            for op in self.state.ops:
                if (
                    op["plan_id"] == plan_id
                    and op["operation_id"] == op_id
                    and op["status"] == exp_status
                    and op["attempt"] == exp_attempt
                    and op["attempt_token"] == att_tok
                ):
                    op["status"] = op_status
                    op["apply_status"] = apply_status
                    op["receipt_json"] = json.loads(receipt_json)
                    return {"operation_id": op_id}
            return None
        if q.startswith("SELECT status, graphspace, graph, payload_json, version FROM write_plans"):
            (plan_id,) = params
            plan = self.state.plans.get(plan_id)
            return dict(plan) if plan else None
        if q.startswith("SELECT status, graphspace, graph, payload_json, (lease_expires_at"):
            plan_id, issuer, tenant, subject = params
            plan = self.state.plans.get(plan_id)
            if not plan or (plan["owner_issuer"], plan["owner_tenant"], plan["owner_subject"]) != (
                issuer,
                tenant,
                subject,
            ):
                return None
            return {
                "status": plan["status"],
                "graphspace": plan["graphspace"],
                "graph": plan["graph"],
                "payload_json": plan["payload_json"],
                "lease_active": bool(plan.get("lease_active", False)),
            }
        if q.startswith("UPDATE write_plans SET status = 'UNKNOWN'"):
            reason, plan_id, issuer, tenant, subject, expected_version = params
            plan = self.state.plans.get(plan_id)
            if (
                plan
                and (plan["owner_issuer"], plan["owner_tenant"], plan["owner_subject"]) == (issuer, tenant, subject)
                and plan["status"] in {"ISSUED", "EXECUTING", "PARTIAL", "UNKNOWN"}
                and plan["version"] == expected_version
            ):
                plan["status"] = "UNKNOWN"
                plan["summary_json"]["uncertain_reason"] = reason
                plan["version"] += 1
                plan["lease_holder"] = None
                return {
                    "version": plan["version"],
                    "graphspace": plan["graphspace"],
                    "graph": plan["graph"],
                    "payload_json": plan["payload_json"],
                }
            return None
        if q.startswith("SELECT plan_id, tool_name, owner_tenant"):
            plan_id, issuer, tenant, subject = params
            plan = self.state.plans.get(plan_id)
            if plan and (plan["owner_issuer"], plan["owner_tenant"], plan["owner_subject"]) == (
                issuer,
                tenant,
                subject,
            ):
                return dict(plan)
            return None
        if q.startswith("UPDATE write_plans SET status = %s, confirmed_at = CASE"):
            if "transition_reason" in q:
                target_val, _target2, reason, plan_id, issuer, tenant, subject, expected_val = params
            else:
                target_val, _target2, plan_id, issuer, tenant, subject, expected_val = params
                reason = None
            plan = self.state.plans.get(plan_id)
            if (
                plan
                and (plan["owner_issuer"], plan["owner_tenant"], plan["owner_subject"]) == (issuer, tenant, subject)
                and plan["status"] == expected_val
            ):
                plan["status"] = target_val
                plan["version"] += 1
                if reason is not None:
                    plan["summary_json"]["transition_reason"] = reason
                return {
                    "version": plan["version"],
                    "graphspace": plan["graphspace"],
                    "graph": plan["graph"],
                    "payload_json": plan["payload_json"],
                }
            return None
        return None

    async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        q = " ".join(query.split())
        if "FROM event_outbox WHERE seq > %s" in q:
            after_seq, limit = params
            rows = [dict(r) for r in self.state.outbox if r["seq"] > after_seq]
            rows.sort(key=lambda r: r["seq"])
            return rows[:limit]
        if q.startswith("SELECT status FROM plan_operations"):
            (plan_id,) = params
            return [{"status": o["status"]} for o in self.state.ops if o["plan_id"] == plan_id]
        if q.startswith("SELECT operation_id, kind, target_json"):
            (plan_id,) = params
            return [dict(o) for o in self.state.ops if o["plan_id"] == plan_id]
        if "DELETE FROM event_outbox" in q:
            return []
        return []


class _InMemoryPgPool:
    def __init__(self, state: _InMemoryPgState | None = None) -> None:
        self.state = state or _InMemoryPgState()

    async def acquire(self) -> _InMemoryPgConn:
        return _InMemoryPgConn(self.state)

    async def release(self, conn: _InMemoryPgConn, exc: BaseException | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def _seed_plan(
    state: _InMemoryPgState,
    plan: WritePlan,
    actor: Actor,
    *,
    status: str = "EXECUTING",
    op_status: str = "EXECUTING",
    lease_holder: str | None = "own-1",
    lease_active: bool = False,
) -> None:
    payload = {
        "plan_id": plan.plan_id,
        "tool_name": plan.tool_name,
        "graph_target": {
            "graph_url": plan.graph_target.graph_url,
            "graph_name": plan.graph_target.graph_name,
            "graphspace": plan.graph_target.graphspace,
        },
        "principal": plan.principal,
        "operations": [op.to_dict() for op in plan.operations],
        "payload_digest": plan.payload_digest,
        "schema_fingerprint": plan.schema_fingerprint,
        "created_at": plan.created_at,
        "expires_at": plan.expires_at,
    }
    state.plans[plan.plan_id] = {
        "plan_id": plan.plan_id,
        "tool_name": plan.tool_name,
        "owner_issuer": actor.issuer,
        "owner_tenant": actor.tenant,
        "owner_subject": actor.subject,
        "graphspace": plan.graph_target.graphspace or "DEFAULT",
        "graph": plan.graph_target.graph_name,
        "payload_json": payload,
        "payload_digest": plan.payload_digest,
        "status": status,
        "version": 2,
        "fence": 1,
        "lease_holder": lease_holder,
        "lease_expires_at": None,
        "lease_active": lease_active,
        "expires_at": float(plan.expires_at),
        "summary_json": {"operation_count": len(plan.operations)},
    }
    for idx, op in enumerate(plan.operations):
        state.ops.append(
            {
                "plan_id": plan.plan_id,
                "operation_id": op.operation_id,
                "ordinal": idx,
                "kind": op.kind,
                "target_json": dict(op.target),
                "status": op_status,
                "attempt": 1,
                "attempt_token": "att-1",
                "reconciled": False,
                "apply_status": None,
                "receipt_json": None,
            }
        )


def test_no_resource_version_scale_poisoning_across_local_and_remote_pg_writes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Local write on Instance A must NOT poison seen_versions with epoch-ms timestamps."""
    shared_state = _InMemoryPgState()
    pool_a = _InMemoryPgPool(shared_state)
    pool_b = _InMemoryPgPool(shared_state)
    store_a = PostgresPlanStore("postgresql://mock", pool=pool_a, deployment_id="prod")
    store_b = PostgresPlanStore("postgresql://mock", pool=pool_b, deployment_id="prod")

    assert isinstance(store_a, OutboxPublisher)

    cfg = MCPConfig(
        state_dir=tmp_path,
        deployment_id="prod",
        graphspace="DEFAULT",
        graph="hugegraph",
        readonly=False,
    )
    original_build = runtime_mod.build_runtime

    def _build_pg_runtime(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = store_a  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_pg_runtime)

    schema_uri = build_graph_resource_uri("prod", "DEFAULT", "hugegraph", "schema")
    summary_uri = build_graph_resource_uri("prod", "DEFAULT", "hugegraph", "summary")

    async def scenario() -> None:
        lifespan = create_runtime_lifespan(cfg)
        async with lifespan(None) as rt:
            delivered: list[str] = []

            async def _notify(uri: str) -> None:
                delivered.append(uri)

            rt.subscription_manager.subscribe("sess-a", schema_uri, _notify)
            rt.subscription_manager.subscribe("sess-a", summary_uri, _notify)

            # Simulate local confirm_write on Instance A persisting in PG tx (seq 1, 2)
            def _fake_confirm_write(plan_id: str) -> dict[str, Any]:
                events = [
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=schema_uri,
                        kind="updated",
                        resource_version=int(time.time() * 1000),
                    ),
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=summary_uri,
                        kind="updated",
                        resource_version=int(time.time() * 1000),
                    ),
                ]
                asyncio.run_coroutine_threadsafe(store_a.publish_outbox_events(events), rt._loop).result(timeout=5.0)  # type: ignore[arg-type]
                return {"ok": True, "data": {"plan_id": plan_id, "status": "APPLIED"}, "meta": {}}

            monkeypatch.setattr(server, "confirm_write", _fake_confirm_write)

            # Seed cache so we also verify immediate local invalidation
            cache_key = ("prod", "DEFAULT", "hugegraph", "schema", "public")
            rt.resource_cache.set(cache_key, {"stale": True}, now=time.time())

            tok = set_current_runtime(rt)
            try:
                res = await asyncio.to_thread(server.confirm_write_tool, "wp_local_1")
            finally:
                reset_current_runtime(tok)

            assert res["ok"] is True
            assert rt.resource_cache.get(cache_key, now=time.time(), ttl_s=30.0) is None

            # Relay must wake promptly via trigger_poll() and deliver seq 1, 2 (NOT epoch-ms)
            for _ in range(50):
                if len(delivered) >= 2:
                    break
                await asyncio.sleep(0.01)

            assert delivered == [schema_uri, summary_uri]
            sub = rt.subscription_manager._sessions["sess-a"]
            assert sub.seen_versions[schema_uri] == 1
            assert sub.seen_versions[summary_uri] == 2
            assert sub.seen_versions[schema_uri] < 1000  # strictly PG BIGSERIAL seq, NOT epoch-ms

            # Now remote Instance B writes 3 more outbox rows (seq = 3, 4, 5)
            remote_seqs = await store_b.publish_outbox_events(
                [
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=schema_uri,
                        kind="updated",
                        resource_version=int(time.time() * 1000),
                    ),
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=summary_uri,
                        kind="updated",
                        resource_version=int(time.time() * 1000),
                    ),
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=schema_uri,
                        kind="invalidated",
                        resource_version=int(time.time() * 1000),
                    ),
                ]
            )
            assert remote_seqs == [3, 4, 5]

            assert rt.outbox_relay is not None
            await rt.outbox_relay.poll_once()
            for _ in range(50):
                if len(delivered) >= 5:
                    break
                await asyncio.sleep(0.01)

            # ALL 3 cross-instance notifications must be delivered without scale poisoning!
            assert delivered == [schema_uri, summary_uri, schema_uri, summary_uri, schema_uri]
            assert sub.seen_versions[schema_uri] == 5
            assert sub.seen_versions[summary_uri] == 4

    asyncio.run(scenario())


def test_refresh_vid_embeddings_tool_persists_to_pg_outbox_from_thread_and_sync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """refresh_vid_embeddings_tool(confirm=True) publishes to PG event_outbox, not local epoch-ms EventBus."""
    shared_state = _InMemoryPgState()
    store = PostgresPlanStore("postgresql://mock", pool=_InMemoryPgPool(shared_state), deployment_id="prod")

    cfg = MCPConfig(
        state_dir=tmp_path,
        deployment_id="prod",
        graphspace="DEFAULT",
        graph="hugegraph",
        readonly=False,
        admin_mode=True,
        allow_ai=True,
        confirmation_mode="manual",
    )
    original_build = runtime_mod.build_runtime

    def _build_pg_runtime(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = store  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_pg_runtime)
    monkeypatch.setattr(
        server,
        "refresh_vid_embeddings",
        lambda confirm=False: {"ok": True, "data": {"refreshed": True, "confirm": confirm}, "meta": {}},
    )

    emb_uri = build_graph_resource_uri("prod", "DEFAULT", "hugegraph", "embeddings_vid")

    async def scenario() -> None:
        lifespan = create_runtime_lifespan(cfg)
        async with lifespan(None) as rt:
            delivered: list[str] = []

            async def _notify(uri: str) -> None:
                delivered.append(uri)

            rt.subscription_manager.subscribe("sess-emb", emb_uri, _notify)
            cache_key = ("prod", "DEFAULT", "hugegraph", "embeddings_vid", "public")
            rt.resource_cache.set(cache_key, {"stale": True}, now=time.time())

            tok = set_current_runtime(rt)
            try:
                res = await asyncio.to_thread(server.refresh_vid_embeddings_tool, True)
            finally:
                reset_current_runtime(tok)

            assert res["ok"] is True
            assert rt.resource_cache.get(cache_key, now=time.time(), ttl_s=30.0) is None
            assert len(shared_state.outbox) == 1
            assert shared_state.outbox[0]["uri"] == emb_uri
            assert shared_state.outbox[0]["kind"] == "updated"
            assert shared_state.advisory_locks == [PostgresPlanStore._OUTBOX_ADVISORY_LOCK_KEY]

            for _ in range(50):
                if delivered:
                    break
                await asyncio.sleep(0.01)

            assert delivered == [emb_uri]
            assert rt.subscription_manager._sessions["sess-emb"].seen_versions[emb_uri] == 1

    asyncio.run(scenario())

    # Also verify synchronous fallback (no running event loop, rt._loop is None)
    sync_rt = original_build(cfg)
    sync_rt.plan_store = store  # type: ignore[assignment]
    tok_sync = set_current_runtime(sync_rt)
    try:
        res_sync = server.refresh_vid_embeddings_tool(confirm=True)
    finally:
        reset_current_runtime(tok_sync)
    assert res_sync["ok"] is True
    assert len(shared_state.outbox) == 2
    assert shared_state.outbox[1]["uri"] == emb_uri


def test_reconcile_write_tool_does_not_poison_pg_outbox_version_scale(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """reconcile_write_tool on PG runtime uses already_persisted_in_outbox=True and never emits epoch-ms to EventBus."""
    shared_state = _InMemoryPgState()
    store = PostgresPlanStore("postgresql://mock", pool=_InMemoryPgPool(shared_state), deployment_id="prod")
    cfg = MCPConfig(state_dir=tmp_path, deployment_id="prod", graphspace="DEFAULT", graph="hugegraph")
    original_build = runtime_mod.build_runtime

    def _build_pg_runtime(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = store  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_pg_runtime)
    schema_uri = build_graph_resource_uri("prod", "DEFAULT", "hugegraph", "schema")

    async def scenario() -> None:
        lifespan = create_runtime_lifespan(cfg)
        async with lifespan(None) as rt:
            delivered: list[str] = []

            async def _notify(uri: str) -> None:
                delivered.append(uri)

            rt.subscription_manager.subscribe("sess-rec", schema_uri, _notify)

            def _fake_reconcile(plan_id: str) -> dict[str, Any]:
                # Simulate record_reconciliation_receipt writing to PG outbox in-tx
                asyncio.run_coroutine_threadsafe(
                    store.publish_outbox_events(
                        [
                            ResourceEvent.create(
                                deployment="prod",
                                graphspace="DEFAULT",
                                graph="hugegraph",
                                uri=schema_uri,
                                kind="updated",
                                resource_version=int(time.time() * 1000),
                            )
                        ]
                    ),
                    rt._loop,  # type: ignore[arg-type]
                ).result(timeout=5.0)
                return {"ok": True, "data": {"plan_id": plan_id, "status": "APPLIED"}, "meta": {}}

            monkeypatch.setattr(server, "reconcile_write", _fake_reconcile)

            tok = set_current_runtime(rt)
            try:
                res = await asyncio.to_thread(server.reconcile_write_tool, "wp_rec_1")
            finally:
                reset_current_runtime(tok)

            assert res["ok"] is True
            # No duplicate outbox rows inserted by _invalidate_and_publish_resource
            assert len(shared_state.outbox) == 1
            for _ in range(50):
                if delivered:
                    break
                await asyncio.sleep(0.01)
            assert delivered == [schema_uri]
            assert rt.subscription_manager._sessions["sess-rec"].seen_versions[schema_uri] == 1

    asyncio.run(scenario())


def test_already_applied_receipts_finish_partial_plan() -> None:
    state = _InMemoryPgState()
    store = PostgresPlanStore("postgresql://mock", pool=_InMemoryPgPool(state))
    actor = default_stdio_actor()
    plan = _make_plan()
    first = plan.operations[0]
    plan = replace(plan, operations=(first, replace(first, operation_id="op_2", target={"name": "size"})))
    _seed_plan(state, plan, actor, lease_active=True, op_status="ISSUED")

    async def scenario() -> None:
        for op, expected in zip(state.ops, ("PARTIAL", "ALREADY_APPLIED"), strict=True):
            op["status"] = "EXECUTING"
            await store.record_operation_receipt(
                ApplyReceipt(
                    plan_id=plan.plan_id,
                    operation_id=op["operation_id"],
                    status=ApplyStatus.ALREADY_APPLIED,
                    attempt=1,
                    attempt_token="att-1",
                ),
                actor,
                owner_token="own-1",
            )
            assert state.plans[plan.plan_id]["status"] == expected
        assert [row["kind"] for row in state.outbox] == ["invalidated", "invalidated", "updated", "updated"]

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", ["postgres", "sqlite"])
def test_plan_resource_projects_expired_lease_without_changing_ledger(backend: str, tmp_path: Path) -> None:
    cfg = MCPConfig(state_dir=tmp_path)
    rt = runtime_mod.build_runtime(cfg)
    plan = _make_plan()
    actor = default_stdio_actor()
    if backend == "postgres":
        state = _InMemoryPgState()
        _seed_plan(state, plan, actor)
        state.plans[plan.plan_id]["lease_expires_at"] = time.time() + 60
        rt.plan_store = PostgresPlanStore("postgresql://mock", pool=_InMemoryPgPool(state))
    else:
        store = SQLitePlanStore.from_config(cfg)
        store.save_plan(plan, owner_principal=actor.principal_key)
        store.claim_plan(plan.plan_id, owner_token="own-1", lease_seconds=60)

    async def scenario() -> None:
        active = json.loads(await read_plan_resource(plan.plan_id, runtime=rt, actor=actor))
        assert active["status"] == "EXECUTING"
        view = await rt.plan_store.read(plan.plan_id, actor)
        assert view.lease_expires_at is not None
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(time, "time", lambda: view.lease_expires_at + 1)
            expired = json.loads(await read_plan_resource(plan.plan_id, runtime=rt, actor=actor))
        assert expired["status"] == "UNKNOWN"
        assert expired["reconciliation_required"] is True
        if backend == "sqlite":
            assert expired["summary"]["status"] == "UNKNOWN"
        assert (await rt.plan_store.read(plan.plan_id, actor)).status is PlanStatus.EXECUTING

    asyncio.run(scenario())


def test_postgres_outbox_emission_gaps_closed() -> None:
    """ALREADY_APPLIED, mark_uncertain, begin_reconcile, and transition_plan_status emit outbox rows."""
    state = _InMemoryPgState()
    store = PostgresPlanStore("postgresql://mock", pool=_InMemoryPgPool(state), deployment_id="prod")
    actor = Actor(issuer="bearer", tenant="t1", subject="alice", scopes=frozenset({"mcp:read", "mcp:write"}))

    async def scenario() -> None:
        # Empty outbox min_outbox_seq is None
        assert await store.min_outbox_seq() is None

        # 1. record_operation_receipt with ALREADY_APPLIED emits updated events
        plan_aa = _make_plan("wp_aa", graphspace="GS1", graph="g_aa")
        _seed_plan(state, plan_aa, actor, status="EXECUTING", op_status="EXECUTING")
        await store.record_operation_receipt(
            ApplyReceipt(
                plan_id="wp_aa",
                operation_id="op_1",
                status=ApplyStatus.ALREADY_APPLIED,
                attempt=1,
                attempt_token="att-1",
            ),
            actor,
            owner_token="own-1",
            attempt_token="att-1",
        )
        assert len(state.outbox) == 2
        assert [(r["uri"], r["kind"]) for r in state.outbox[-2:]] == [
            ("hugegraph://prod/GS1/g_aa/schema", "updated"),
            ("hugegraph://prod/GS1/g_aa/summary", "updated"),
        ]
        assert await store.min_outbox_seq() == 1

        # 2. mark_uncertain emits invalidated events in-tx
        plan_unc = _make_plan("wp_unc", graphspace="GS2", graph="g_unc")
        _seed_plan(state, plan_unc, actor, status="EXECUTING", op_status="EXECUTING")
        view = await store.mark_uncertain("wp_unc", actor, expected_version=2, reason="lease_lost")
        assert view.status is PlanStatus.UNKNOWN
        assert len(state.outbox) == 4
        assert [(r["uri"], r["kind"]) for r in state.outbox[-2:]] == [
            ("hugegraph://prod/GS2/g_unc/schema", "invalidated"),
            ("hugegraph://prod/GS2/g_unc/summary", "invalidated"),
        ]

        # 3. begin_reconcile (EXECUTING -> UNKNOWN) emits invalidated events in-tx
        plan_rec = _make_plan("wp_rec", graphspace="GS3", graph="g_rec")
        _seed_plan(state, plan_rec, actor, status="EXECUTING", op_status="EXECUTING", lease_active=False)
        reconciling = await store.begin_reconcile("wp_rec", actor)
        assert reconciling.status is PlanStatus.UNKNOWN
        assert len(state.outbox) == 6
        assert [(r["uri"], r["kind"]) for r in state.outbox[-2:]] == [
            ("hugegraph://prod/GS3/g_rec/schema", "invalidated"),
            ("hugegraph://prod/GS3/g_rec/summary", "invalidated"),
        ]

        # Calling begin_reconcile again when already UNKNOWN does NOT emit duplicate rows
        reconciling_again = await store.begin_reconcile("wp_rec", actor)
        assert reconciling_again.status is PlanStatus.UNKNOWN
        assert len(state.outbox) == 6

        # 4. transition_plan_status emits for APPLIED, ALREADY_APPLIED, PARTIAL, UNKNOWN, but NOT EXPIRED
        for target, expected_kind in (
            (PlanStatus.APPLIED, "updated"),
            (PlanStatus.ALREADY_APPLIED, "updated"),
            (PlanStatus.PARTIAL, "invalidated"),
            (PlanStatus.UNKNOWN, "invalidated"),
        ):
            pid = f"wp_tr_{target.value.lower()}"
            p = _make_plan(pid, graphspace="DEFAULT", graph=f"g_{target.value.lower()}")
            _seed_plan(state, p, actor, status="EXECUTING", op_status="EXECUTING")
            before = len(state.outbox)
            await store.transition_plan_status(
                pid,
                actor,
                expected=PlanStatus.EXECUTING,
                target=target,
                reason="test",
            )
            assert len(state.outbox) == before + 2
            assert [r["kind"] for r in state.outbox[-2:]] == [expected_kind, expected_kind]

        # Non-mutating transition ISSUED -> EXPIRED emits NO outbox rows
        p_exp = _make_plan("wp_tr_expired")
        _seed_plan(state, p_exp, actor, status="ISSUED", op_status="ISSUED")
        before_exp = len(state.outbox)
        await store.transition_plan_status(
            "wp_tr_expired",
            actor,
            expected=PlanStatus.ISSUED,
            target=PlanStatus.EXPIRED,
        )
        assert len(state.outbox) == before_exp

    asyncio.run(scenario())


def test_live_fastmcp_client_receives_resource_updated_without_anyurl_validation_error(tmp_path: Path) -> None:
    """Real FastMCP Client(mode='legacy') receives notifications/resources/updated cleanly with str URI."""
    cfg = MCPConfig(state_dir=tmp_path, deployment_id="default", graphspace="DEFAULT", graph="hugegraph")
    srv = server.create_server(cfg)
    uri = build_graph_resource_uri("default", "DEFAULT", "hugegraph", "schema")

    class _RecordingHandler(MessageHandler):
        def __init__(self) -> None:
            self.updated_uris: list[str] = []

        async def on_resource_updated(self, message: mcp_types.ResourceUpdatedNotification) -> None:
            self.updated_uris.append(str(message.params.uri))

    handler = _RecordingHandler()

    async def scenario() -> None:
        async with Client(srv, mode="legacy", message_handler=handler) as client:
            rt = srv._hugegraph_runtime
            await client.session.subscribe_resource(uri)
            assert len(rt.subscription_manager._sessions) == 1

            for version in (1, 2):
                await rt.event_bus.publish(
                    ResourceEvent.create(
                        deployment="default",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=uri,
                        kind="updated",
                        resource_version=version,
                    )
                )

            for _ in range(50):
                if len(handler.updated_uris) >= 2:
                    break
                await asyncio.sleep(0.01)

            assert handler.updated_uris == [uri, uri]
            # Session must remain registered (NOT evicted by ValidationError!)
            assert len(rt.subscription_manager._sessions) == 1

    asyncio.run(scenario())


def test_send_resource_updated_falls_back_to_anyurl_when_sender_requires_anyurl() -> None:
    """If an older MCP session rejects str with TypeError or Pydantic ValidationError, fallback passes AnyUrl."""

    class _StrictUrlModel(BaseModel):
        uri: AnyUrl

    seen_type_err: list[Any] = []
    seen_val_err: list[Any] = []

    class _TypeErrorSender:
        async def send_resource_updated(self, uri: Any) -> None:
            if isinstance(uri, str):
                raise TypeError("expected AnyUrl")
            seen_type_err.append(uri)

    class _ValidationErrorSender:
        async def send_resource_updated(self, uri: Any) -> None:
            if isinstance(uri, str):
                # Trigger a real pydantic ValidationError
                _StrictUrlModel.model_validate({"uri": 12345})
            seen_val_err.append(uri)

    uri = "hugegraph://default/DEFAULT/hugegraph/schema"

    async def scenario() -> None:
        await _send_resource_updated(_TypeErrorSender(), uri)
        await _send_resource_updated(_ValidationErrorSender(), uri)

    asyncio.run(scenario())
    assert len(seen_type_err) == 1 and isinstance(seen_type_err[0], AnyUrl)
    assert len(seen_val_err) == 1 and isinstance(seen_val_err[0], AnyUrl)
    # Sanity check that ValidationError was indeed a pydantic ValidationError
    with pytest.raises(ValidationError):
        _StrictUrlModel.model_validate({"uri": 12345})


def test_subscription_manager_isolates_slow_subscriber_and_clears_seen_versions_on_unsubscribe() -> None:
    """A stalled subscriber must not block delivery to healthy subscribers, and unsubscribe clears seen_versions."""
    mgr = SubscriptionManager(notify_timeout_s=0.1, max_concurrency=8)
    schema_uri = "hugegraph://default/DEFAULT/hugegraph/schema"
    summary_uri = "hugegraph://default/DEFAULT/hugegraph/summary"

    fast_delivered_at: list[float] = []
    slow_started = asyncio.Event()

    async def slow_notify(_uri: str) -> None:
        slow_started.set()
        await asyncio.sleep(5.0)

    async def fast_notify(_uri: str) -> None:
        fast_delivered_at.append(time.monotonic())

    async def failing_notify(_uri: str) -> None:
        raise ConnectionError("broken pipe")

    mgr.subscribe("slow", schema_uri, slow_notify)
    mgr.subscribe("failing", schema_uri, failing_notify)
    mgr.subscribe("fast", schema_uri, fast_notify)
    mgr.subscribe("fast", summary_uri, fast_notify)

    async def scenario() -> None:
        t0 = time.monotonic()
        delivered = await mgr.dispatch(
            ResourceEvent.create(
                deployment="default",
                graphspace="DEFAULT",
                graph="hugegraph",
                uri=schema_uri,
                kind="updated",
                resource_version=10,
            )
        )
        total_elapsed = time.monotonic() - t0
        assert delivered == 1
        assert len(fast_delivered_at) == 1
        # Fast subscriber received immediately before the slow timeout elapsed
        assert (fast_delivered_at[0] - t0) < 0.05
        # Dispatch completed right around notify_timeout_s (0.1s), nowhere near 5.0s
        assert total_elapsed < 1.0
        # Slow and failing sessions were evicted; fast session survives
        assert "slow" not in mgr._sessions
        assert "failing" not in mgr._sessions
        assert "fast" in mgr._sessions
        assert mgr._sessions["fast"].seen_versions[schema_uri] == 10

        # Unsubscribe schema_uri while keeping summary_uri must clear seen_versions[schema_uri]
        mgr.unsubscribe("fast", schema_uri)
        assert "fast" in mgr._sessions
        assert schema_uri not in mgr._sessions["fast"].seen_versions

        # Re-subscribing to schema_uri can receive version <= 10 again (e.g., after reset)
        mgr.subscribe("fast", schema_uri, fast_notify)
        delivered_again = await mgr.dispatch(
            ResourceEvent.create(
                deployment="default",
                graphspace="DEFAULT",
                graph="hugegraph",
                uri=schema_uri,
                kind="updated",
                resource_version=5,
            )
        )
        assert delivered_again == 1

    asyncio.run(scenario())


def test_resources_subscribe_and_unsubscribe_canonicalize_percent_encoded_uris(tmp_path: Path) -> None:
    """Percent-encoded subscribe/unsubscribe URIs are normalized to canonical URI form."""
    handlers: dict[str, Any] = {}

    class _FakeLowLevel:
        def add_request_handler(self, name: str, params_cls: Any, handler: Any) -> None:
            handlers[name] = handler

    class _FakeMCP:
        _mcp_server = _FakeLowLevel()

        def resource(self, *args: Any, **kwargs: Any):
            return lambda fn: fn

    register_resources(_FakeMCP())

    cfg = MCPConfig(state_dir=tmp_path, deployment_id="default", graphspace="DEFAULT", graph="hugegraph")
    rt = runtime_mod.build_runtime(cfg)
    delivered: list[str] = []

    class _FakeSession:
        session_id = "sess-canon"

        async def send_resource_updated(self, updated_uri: str) -> None:
            delivered.append(updated_uri)

    class _FakeCtx:
        session = _FakeSession()

    encoded_uri = "HUGEGRAPH://default/DEFAULT/huge%67raph/schema"
    canonical_uri = "hugegraph://default/DEFAULT/hugegraph/schema"

    async def scenario() -> None:
        tok = set_current_runtime(rt)
        try:
            await handlers["resources/subscribe"](
                _FakeCtx(),
                mcp_types.SubscribeRequestParams(uri=encoded_uri),  # type: ignore[arg-type]
            )
            assert rt.subscription_manager.subscribed_uris("sess-canon") == frozenset({canonical_uri})

            count = await rt.subscription_manager.dispatch(
                ResourceEvent.create(
                    deployment="default",
                    graphspace="DEFAULT",
                    graph="hugegraph",
                    uri=canonical_uri,
                    kind="updated",
                    resource_version=1,
                )
            )
            assert count == 1
            assert delivered == [canonical_uri]

            await handlers["resources/unsubscribe"](
                _FakeCtx(),
                mcp_types.UnsubscribeRequestParams(uri=encoded_uri),  # type: ignore[arg-type]
            )
            assert rt.subscription_manager.subscribed_uris("sess-canon") == frozenset()
        finally:
            reset_current_runtime(tok)

    asyncio.run(scenario())


def test_outbox_relay_catchup_drain_prune_batch_limit_gap_and_readyz(tmp_path: Path) -> None:
    """OutboxEventRelay drains backlogs immediately, forwards batch_limit, handles prune gaps, and reports health."""

    # 1. Catch-up drain > batch_size without sleeping between full batches
    rows = [
        (
            i,
            ResourceEvent.create(
                deployment="prod",
                graphspace="DEFAULT",
                graph="hugegraph",
                uri="hugegraph://prod/DEFAULT/hugegraph/schema",
                kind="updated",
                resource_version=i,
            ),
        )
        for i in range(1, 251)
    ]

    class _BacklogSource:
        def __init__(self) -> None:
            self.prune_kwargs: list[dict[str, Any]] = []
            self.min_seq_override: int | None = None
            self.fail_polls = False

        async def min_outbox_seq(self) -> int | None:
            if self.min_seq_override is not None:
                return self.min_seq_override
            return rows[0][0] if rows else None

        async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100):
            if self.fail_polls:
                raise RuntimeError("pg connection refused")
            return [(seq, ev) for seq, ev in rows if seq > after_seq][:limit]

        async def prune_outbox(
            self,
            *,
            max_age_seconds: float = 3600.0,
            max_rows: int = 10_000,
            batch_limit: int = 1000,
        ) -> int:
            self.prune_kwargs.append(
                {
                    "max_age_seconds": max_age_seconds,
                    "max_rows": max_rows,
                    "batch_limit": batch_limit,
                }
            )
            return 10

    async def scenario() -> None:
        source = _BacklogSource()
        bus = InMemoryEventBus(max_history=512)
        cache = ResourceCache()
        gap_calls: list[tuple[int, int]] = []

        # Create a stalled subscriber on EventBus to prove cache invalidation survives queue overflow
        stalled_iter = bus.subscribe()
        # Prime the subscriber queue registration
        bus_sub_task = asyncio.create_task(stalled_iter.__anext__())
        await asyncio.sleep(0)

        def _on_events(events: list[ResourceEvent]) -> None:
            for ev in events:
                cache.invalidate_graph(ev.deployment, ev.graphspace, ev.graph)

        def _on_gap(last_seq: int, min_seq: int) -> None:
            gap_calls.append((last_seq, min_seq))
            cache.clear()

        cache.set(("prod", "DEFAULT", "hugegraph", "schema", "public"), {"stale": 1}, now=time.time())
        relay = OutboxEventRelay(
            source,
            bus,
            poll_interval_s=10.0,
            batch_size=50,
            max_consecutive_failures=3,
            on_events=_on_events,
            on_gap=_on_gap,
        )
        t0 = time.monotonic()
        relay.start()
        try:
            for _ in range(100):
                if relay.last_seq == 250:
                    break
                await asyncio.sleep(0.01)
            elapsed = time.monotonic() - t0
            assert relay.last_seq == 250
            assert elapsed < 1.0  # Drained 5 full batches without sleeping 10.0s between batches
            assert cache.get(("prod", "DEFAULT", "hugegraph", "schema", "public"), now=time.time(), ttl_s=30.0) is None
        finally:
            await relay.stop()

        # Verify prune_once forwards batch_limit cleanly
        pruned = await relay.prune_once(batch_limit=250)
        assert pruned == 10
        assert source.prune_kwargs == [{"max_age_seconds": 3600.0, "max_rows": 10_000, "batch_limit": 250}]

        # Verify prune_once stays compatible with test doubles that omit batch_limit
        legacy_calls: list[dict[str, Any]] = []

        class _LegacyPruneSource:
            async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100):
                return []

            async def prune_outbox(self, *, max_age_seconds: float = 3600.0, max_rows: int = 10_000) -> int:
                legacy_calls.append({"max_age_seconds": max_age_seconds, "max_rows": max_rows})
                return 3

        legacy_relay = OutboxEventRelay(_LegacyPruneSource(), InMemoryEventBus())
        assert await legacy_relay.prune_once(batch_limit=123) == 3
        assert legacy_calls == [{"max_age_seconds": 3600.0, "max_rows": 10_000}]

        # Verify gap detection (min_seq > last_seq + 1) clears entire ResourceCache and advances safely
        cache.set(("other", "DEFAULT", "other_graph", "summary", "public"), {"other": True}, now=time.time())
        rows.append(
            (
                300,
                ResourceEvent.create(
                    deployment="prod",
                    graphspace="DEFAULT",
                    graph="hugegraph",
                    uri="hugegraph://prod/DEFAULT/hugegraph/summary",
                    kind="updated",
                    resource_version=300,
                ),
            )
        )
        source.min_seq_override = 300
        dispatched_after_gap = await relay.poll_once()
        assert gap_calls == [(250, 300)]
        assert cache.get(("other", "DEFAULT", "other_graph", "summary", "public"), now=time.time(), ttl_s=30.0) is None
        assert dispatched_after_gap == 1
        assert relay.last_seq == 300

        # Verify health tracking & RuntimeContainer.check_ready() integration
        rt = runtime_mod.build_runtime(MCPConfig(state_dir=tmp_path))
        rt.ready = True
        rt.outbox_relay = relay
        ok, checks = await rt.check_ready()
        assert ok is True
        assert checks["outbox_relay"] == "ok"

        source.fail_polls = True
        for expected_failures in (1, 2):
            with pytest.raises(RuntimeError, match="pg connection refused"):
                await relay.poll_once()
            assert relay.consecutive_failures == expected_failures
            assert relay.is_healthy is True
            ok_mid, _ = await rt.check_ready()
            assert ok_mid is True

        # 3rd consecutive failure trips unhealthy -> check_ready() returns False
        with pytest.raises(RuntimeError, match="pg connection refused"):
            await relay.poll_once()
        assert relay.consecutive_failures == 3
        assert relay.is_healthy is False
        assert relay.last_error is not None and "pg connection refused" in relay.last_error
        ok_bad, checks_bad = await rt.check_ready()
        assert ok_bad is False
        assert checks_bad.get("outbox_relay") == "error"
        assert "pg connection refused" not in checks_bad["outbox_relay"]

        # Recovery resets consecutive_failures to 0 and restores check_ready()
        source.fail_polls = False
        await relay.poll_once()
        assert relay.consecutive_failures == 0
        assert relay.last_error is None
        assert relay.is_healthy is True
        ok_recovered, checks_recovered = await rt.check_ready()
        assert ok_recovered is True
        assert checks_recovered["outbox_relay"] == "ok"

        # Verify direct cache invalidation still occurred even if EventBus overflowed
        for idx in range(301, 600):
            await bus.publish(
                ResourceEvent.create(
                    deployment="prod",
                    graphspace="DEFAULT",
                    graph="hugegraph",
                    uri="hugegraph://prod/DEFAULT/hugegraph/schema",
                    kind="updated",
                    resource_version=idx,
                )
            )
        assert bus.dropped_events > 0
        await bus.close()
        bus_sub_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await bus_sub_task

    asyncio.run(scenario())


def test_http_readyz_returns_503_when_outbox_relay_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """HTTP /readyz reports 503 with outbox_relay error when relay exceeds failure threshold."""

    class _FailingOutboxStore:
        def __init__(self) -> None:
            self.fail = False

        async def prepare(self) -> None:
            return None

        async def check_ready(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def latest_outbox_seq(self) -> int:
            return 0

        async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100):
            if self.fail:
                raise RuntimeError("outbox query timeout")
            return []

    fake_store = _FailingOutboxStore()
    original_build = runtime_mod.build_runtime

    def _build_with_outbox(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = fake_store  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_with_outbox)

    cfg = MCPConfig(state_dir=tmp_path, transport="streamable-http")
    app = server.create_http_app(cfg, require_auth=False)

    with TestClient(app) as client:
        ok_resp = client.get("/readyz")
        assert ok_resp.status_code == 200
        assert ok_resp.json()["checks"]["outbox_relay"] == "ok"

        rt = runtime_mod.get_current_runtime()
        assert rt is not None and rt.outbox_relay is not None
        fake_store.fail = True
        for _ in range(3):
            with pytest.raises(RuntimeError, match="outbox query timeout"):
                asyncio.run_coroutine_threadsafe(rt.outbox_relay.poll_once(), rt._loop).result(timeout=5.0)  # type: ignore[arg-type]

        bad_resp = client.get("/readyz")
        assert bad_resp.status_code == 503
        assert bad_resp.json()["status"] == "not_ready"
        assert bad_resp.json()["checks"].get("outbox_relay") == "error"
        assert "outbox query timeout" not in bad_resp.text
