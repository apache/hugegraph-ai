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

import asyncio
import gc
import json
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from mcp import types as mcp_types

from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.notifications import SubscriptionManager
from hugegraph_mcp.plan_store import PlanStoreUnavailableError, SQLitePlanStore
from hugegraph_mcp.resource_uri import InvalidResourceURIError
from hugegraph_mcp.resources import read_schema_resource, register_resources
from hugegraph_mcp.runtime import build_runtime
from hugegraph_mcp.stores.base import (
    Actor,
    LeaseConflictError,
    SyncToAsyncPlanStoreAdapter,
)
from hugegraph_mcp.write_plan import (
    GraphTarget,
    OperationPlan,
    PlanStatus,
    WritePlan,
)


def _sample_plan(plan_id: str = "wp_test_1") -> WritePlan:
    now = int(time.time())
    return WritePlan(
        plan_id=plan_id,
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(
            graph_url="http://127.0.0.1:8080",
            graph_name="hugegraph",
            graphspace="DEFAULT",
        ),
        principal="local",
        operations=(
            OperationPlan(
                operation_id="op_1",
                kind="CREATE_PROPERTY_KEY",
                target={"name": "age"},
                expected_state={"exists": False},
                desired_state={"exists": True},
            ),
        ),
        payload_digest="digest-1",
        schema_fingerprint="fp-1",
        status=PlanStatus.ISSUED,
        created_at=now,
        expires_at=now + 600,
    )


def test_build_runtime_postgres_without_dsn_fails_closed(tmp_path: Path) -> None:
    cfg = MCPConfig(
        plan_store_backend="postgres",
        plan_store_dsn=None,
        state_dir=tmp_path,
    )
    with pytest.raises(PlanStoreUnavailableError):
        build_runtime(cfg)


def test_build_runtime_unsupported_backend_fails_closed(tmp_path: Path) -> None:
    cfg = MCPConfig(
        plan_store_backend="unknown",
        state_dir=tmp_path,
    )
    with pytest.raises(PlanStoreUnavailableError):
        build_runtime(cfg)


def test_sqlite_async_lease_renewal_persists_and_enforces_fencing(tmp_path: Path) -> None:
    async def _run() -> None:
        sync_store = SQLitePlanStore(tmp_path)
        adapter = SyncToAsyncPlanStoreAdapter(sync_store)
        actor = Actor(issuer="local-stdio", tenant="default", subject="op")
        plan = _sample_plan("wp_renew_1")
        await adapter.create(plan, actor)
        lease = await adapter.claim(plan.plan_id, actor, "worker-1", ttl_s=10)

        renewed = await adapter.renew(lease, actor, ttl_s=60)
        assert renewed.expires_at >= int(time.time()) + 50
        record = sync_store.get_plan_record(plan.plan_id)
        assert record is not None
        assert record["lease_expires_at"] == int(renewed.expires_at)

        with pytest.raises(LeaseConflictError):
            await adapter.renew(replace(renewed, fence=renewed.fence + 1), actor, ttl_s=60)

        with pytest.raises(LeaseConflictError):
            await adapter.renew(replace(renewed, holder="other-worker:deadbeef"), actor, ttl_s=60)

        with pytest.raises(LeaseConflictError):
            await adapter.renew(replace(renewed, expires_at=time.time() - 5), actor, ttl_s=60)

        with pytest.raises(ValueError):
            await adapter.renew(renewed, actor, ttl_s=0)

    asyncio.run(_run())


def test_subscription_manager_does_not_leak_session_strong_ref() -> None:
    class _DummySession:
        async def send_resource_updated(self, uri: Any) -> None:
            return None

    mgr = SubscriptionManager()
    session = _DummySession()
    weak_sess = weakref.ref(session)
    uri = "hugegraph://default/DEFAULT/hugegraph/schema"
    mgr.subscribe_session("sess-1", uri, session)
    assert uri in mgr.subscribed_uris("sess-1")

    del session
    gc.collect()
    assert weak_sess() is None
    assert mgr.subscribed_uris("sess-1") == frozenset()


def test_plan_uri_subscription_rejected() -> None:
    handlers: dict[str, Any] = {}

    class _FakeLowLevel:
        def add_request_handler(self, name: str, params_cls: Any, handler: Any) -> None:
            handlers[name] = handler

    class _FakeMCP:
        _mcp_server = _FakeLowLevel()

        def resource(self, *args: Any, **kwargs: Any):
            return lambda fn: fn

    register_resources(_FakeMCP())
    assert "resources/subscribe" in handlers

    class _FakeCtx:
        session = object()

    with pytest.raises(InvalidResourceURIError):
        asyncio.run(
            handlers["resources/subscribe"](
                _FakeCtx(),
                mcp_types.SubscribeRequestParams(uri="plan://wp_123"),  # type: ignore[arg-type]
            )
        )


@pytest.mark.parametrize("kind", ["schema", "summary"])
@pytest.mark.parametrize("clear_all", [False, True])
def test_late_read_cannot_overwrite_cache_after_invalidation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, clear_all: bool
) -> None:
    import hugegraph_mcp.resources as resources_mod

    rt = build_runtime(MCPConfig(state_dir=tmp_path))
    target = ("default", "DEFAULT", "hugegraph")
    read = read_schema_resource if kind == "schema" else resources_mod.read_summary_resource

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def backend(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            version = calls
            if version == 1:
                started.set()
                await release.wait()
            return {"ok": True, "data": {"version": version}}

        monkeypatch.setattr(resources_mod, "_read_with_config", backend)
        pending = asyncio.create_task(read(*target, runtime=rt))
        await asyncio.wait_for(started.wait(), timeout=2)
        if clear_all:
            rt.resource_cache.clear()
        else:
            rt.resource_cache.invalidate_graph(*target)
        fresh = await read(*target, runtime=rt)
        release.set()
        assert json.loads(await pending)[kind]["version"] == 1
        assert json.loads(fresh)[kind]["version"] == 2
        assert await read(*target, runtime=rt) == fresh
        assert calls == 2

    asyncio.run(scenario())


def test_read_schema_resource_skips_duplicate_truncation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import hugegraph_mcp.resources as resources_mod

    cfg = MCPConfig(state_dir=tmp_path)
    rt = build_runtime(cfg)

    monkeypatch.setattr(
        resources_mod,
        "inspect_schema",
        lambda **kwargs: {
            "ok": True,
            "data": {
                "raw_schema": {"vertexlabels": []},
                "schema_fingerprint": "fp-precomputed",
                "truncated": False,
                "truncation_reason": None,
            },
        },
    )

    def _fail_bound(*args: Any, **kwargs: Any):
        raise AssertionError("bound_schema_payload should not be called a second time")

    monkeypatch.setattr(resources_mod, "bound_schema_payload", _fail_bound)

    raw_json = asyncio.run(read_schema_resource("default", "DEFAULT", "hugegraph", runtime=rt))
    payload = json.loads(raw_json)
    assert payload["schema_fingerprint"] == "fp-precomputed"
    assert payload["truncated"] is False


def test_runtime_outbox_relay_starts_at_max_seq_and_prunes_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import hugegraph_mcp.runtime as runtime_mod
    from hugegraph_mcp.events import ResourceEvent
    from hugegraph_mcp.runtime import create_runtime_lifespan

    old_events = [
        (
            seq,
            ResourceEvent.create(
                deployment="default",
                graphspace="DEFAULT",
                graph="hugegraph",
                uri="hugegraph://default/DEFAULT/hugegraph/schema",
                kind="updated",
                resource_version=seq,
            ),
        )
        for seq in (1, 2, 3)
    ]
    new_event = (
        4,
        ResourceEvent.create(
            deployment="default",
            graphspace="DEFAULT",
            graph="hugegraph",
            uri="hugegraph://default/DEFAULT/hugegraph/summary",
            kind="updated",
            resource_version=4,
        ),
    )

    class _FakeOutboxPlanStore:
        def __init__(self) -> None:
            self.rows = list(old_events)
            self.prune_calls: list[dict[str, Any]] = []

        async def prepare(self) -> None:
            return None

        async def check_ready(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def latest_outbox_seq(self) -> int:
            return max((seq for seq, _ in self.rows), default=0)

        async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100):
            return [(seq, ev) for seq, ev in self.rows if seq > after_seq][:limit]

        async def prune_outbox(self, *, max_age_seconds: float = 3600.0, max_rows: int = 10_000) -> int:
            self.prune_calls.append({"max_age_seconds": max_age_seconds, "max_rows": max_rows})
            return 2

    fake_store = _FakeOutboxPlanStore()
    cfg = MCPConfig(state_dir=tmp_path)
    original_build = runtime_mod.build_runtime

    def _build_with_fake_store(config: MCPConfig | None = None):
        rt = original_build(config)
        rt.plan_store = fake_store  # type: ignore[assignment]
        return rt

    monkeypatch.setattr(runtime_mod, "build_runtime", _build_with_fake_store)

    async def _run() -> None:
        lifespan = create_runtime_lifespan(cfg)
        async with lifespan(None) as rt:
            assert rt.outbox_relay is not None
            assert rt.outbox_relay.last_seq == 3
            assert len(fake_store.prune_calls) == 1
            await asyncio.sleep(0.05)
            # Historical events (1..3) must not be replayed on startup.
            assert rt.event_bus.recent_events() == []
            # Subsequent events (>3) must still be delivered.
            fake_store.rows.append(new_event)
            dispatched = await rt.outbox_relay.poll_once()
            assert dispatched == 1
            assert rt.outbox_relay.last_seq == 4
            assert [ev.resource_version for ev in rt.event_bus.recent_events()] == [4]

    asyncio.run(_run())


def test_postgres_plan_store_latest_outbox_seq_and_prune_outbox() -> None:
    from hugegraph_mcp.stores.postgres import PostgresPlanStore

    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeConn:
        def __init__(self, *, lock_granted: bool = True) -> None:
            self.lock_granted = lock_granted

        async def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
            executed.append((query, params))

        async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            executed.append((query, params))
            if "pg_try_advisory_xact_lock" in query:
                return {"locked": self.lock_granted}
            return {"max_seq": 42}

        async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            executed.append((query, params))
            return [{"seq": 1}, {"seq": 2}]

    class _FakePool:
        def __init__(self) -> None:
            self.released: list[BaseException | None] = []
            self.lock_granted = True

        async def acquire(self):
            return _FakeConn(lock_granted=self.lock_granted)

        async def release(self, conn, exc: BaseException | None = None) -> None:
            self.released.append(exc)

        async def close(self) -> None:
            return None

    pool = _FakePool()
    store = PostgresPlanStore("postgresql://user:pass@localhost/db", pool=pool)

    async def _run() -> None:
        assert await store.latest_outbox_seq() == 42
        pruned = await store.prune_outbox(max_age_seconds=120.0, max_rows=500, batch_limit=50)
        assert pruned == 2
        pool.lock_granted = False
        skipped = await store.prune_outbox(max_age_seconds=120.0, max_rows=500, batch_limit=50)
        assert skipped == 0

    asyncio.run(_run())
    assert "COALESCE(MAX(seq), 0)" in executed[0][0]
    assert "pg_try_advisory_xact_lock" in executed[1][0]
    assert "DELETE FROM event_outbox" in executed[2][0]
    assert executed[2][1] == (120.0, 500, 50)
    assert "pg_try_advisory_xact_lock" in executed[3][0]
    assert len(executed) == 4
    assert pool.released == [None, None, None]
