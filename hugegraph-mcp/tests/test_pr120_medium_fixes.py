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

"""Regression tests for PR #120 medium-priority review fixes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import time
from pathlib import Path

import pytest

from hugegraph_mcp import server
from hugegraph_mcp.artifacts import ArtifactQuotaExceededError, LocalArtifactStore
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.envelope import envelope_ok
from hugegraph_mcp.events import InMemoryEventBus, OutboxEventRelay, ResourceEvent
from hugegraph_mcp.notifications import SubscriptionManager
from hugegraph_mcp.stores.base import Actor, Lease, LeaseConflictError
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.tools import retrieve_context
from hugegraph_mcp.write_plan import ApplyReceipt, ApplyStatus


def test_retrieve_context_forwards_warnings_and_partial_errors_across_snapshot_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T12: retrieve_context preserves AI warnings and partial_errors on page 1 and cursor pages."""
    partial = [{"stage": "graph", "error_type": "ReadTimeout", "count": 2}]

    def fake_post(path: str, **_kwargs):
        assert path == "/v1/retrieve-context"
        # Simulate Thin API envelope wrapped by hugegraph_ai_client.post
        return envelope_ok(
            {
                "ok": True,
                "data": {
                    "mode": "hybrid",
                    "evidence": [
                        {"evidence_id": "v:1", "kind": "vector_vid", "vid": "1:a", "source_rank": 1},
                        {"evidence_id": "v:2", "kind": "vector_vid", "vid": "1:b", "source_rank": 2},
                        {"evidence_id": "v:3", "kind": "vector_vid", "vid": "1:c", "source_rank": 3},
                    ],
                    "partial_errors": partial,
                    "index_generation": 4,
                    "refreshed_at": "2026-12-12T00:00:00Z",
                    "coverage_status": "ready",
                },
                "warnings": ["graph: ReadTimeout (count=2)"],
            }
        )

    monkeypatch.setattr(retrieve_context, "post", fake_post)
    cfg = MCPConfig(allow_ai=True)

    p1 = retrieve_context.retrieve_context(query="alice", mode="hybrid", top_k=10, page_size=2, cfg=cfg)
    assert p1["ok"] is True
    assert p1["warnings"] == ["graph: ReadTimeout (count=2)"]
    assert p1["data"]["partial_errors"] == partial
    assert p1["data"]["has_more"] is True
    assert p1["data"]["index_generation"] == 4
    assert p1["data"]["refreshed_at"] == "2026-12-12T00:00:00Z"

    p2 = retrieve_context.retrieve_context(
        query="alice",
        mode="hybrid",
        top_k=10,
        page_size=2,
        cursor=p1["data"]["next_cursor"],
        cfg=cfg,
    )
    assert p2["ok"] is True
    assert p2["warnings"] == ["graph: ReadTimeout (count=2)"]
    assert p2["data"]["partial_errors"] == partial
    assert p2["data"]["index_generation"] == 4
    assert p2["data"]["refreshed_at"] == "2026-12-12T00:00:00Z"
    assert p2["data"]["coverage_status"] == "ready"
    assert p2["data"]["has_more"] is False


def test_retrieve_context_rejects_oversized_or_malformed_seed_ids_before_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo #18 (MCP): Oversized query or invalid/oversized seed_ids fail validation before AI call."""
    called = False

    def fail_post(*_args, **_kwargs):
        nonlocal called
        called = True
        return envelope_ok({})

    monkeypatch.setattr(retrieve_context, "post", fail_post)
    cfg = MCPConfig(allow_ai=True)

    assert (
        retrieve_context.retrieve_context(query="x" * 501, mode="vector", cfg=cfg)["error"]["type"]
        == "VALIDATION_ERROR"
    )
    assert (
        retrieve_context.retrieve_context(mode="graph", seed_ids=[f"1:v{i}" for i in range(101)], cfg=cfg)["error"][
            "type"
        ]
        == "VALIDATION_ERROR"
    )
    assert (
        retrieve_context.retrieve_context(mode="graph", seed_ids=[True], cfg=cfg)["error"]["type"] == "VALIDATION_ERROR"
    )
    assert (
        retrieve_context.retrieve_context(mode="graph", seed_ids=[{"nested": 1}], cfg=cfg)["error"]["type"]
        == "VALIDATION_ERROR"
    )
    assert (
        retrieve_context.retrieve_context(mode="graph", seed_ids=["a" * 257], cfg=cfg)["error"]["type"]
        == "VALIDATION_ERROR"
    )
    assert (
        retrieve_context.retrieve_context(mode="graph", seed_ids=["   "], cfg=cfg)["error"]["type"]
        == "VALIDATION_ERROR"
    )
    assert called is False


def test_outbox_relay_burst_over_256_does_not_evict_earliest_event_for_fast_subscriber() -> None:
    """Qodo #2 / T20: >256 burst with a stalled client never evicts row #1 needed by a fast client."""

    async def scenario() -> None:
        early_uri = "hugegraph://prod/DEFAULT/hugegraph/schema"
        other_uri = "hugegraph://prod/DEFAULT/hugegraph/summary"
        rows: list[tuple[int, ResourceEvent]] = []
        for seq in range(1, 321):
            uri = early_uri if seq == 1 else other_uri
            rows.append(
                (
                    seq,
                    ResourceEvent.create(
                        deployment="prod",
                        graphspace="DEFAULT",
                        graph="hugegraph",
                        uri=uri,
                        kind="updated",
                        resource_version=seq,
                    ),
                )
            )

        class _BurstSource:
            async def fetch_outbox_since(self, after_seq: int, *, limit: int = 100):
                return [(s, ev) for s, ev in rows if s > after_seq][:limit]

        bus = InMemoryEventBus()
        sub_mgr = SubscriptionManager(notify_timeout_s=0.05)
        fast_received: list[str] = []
        stalled_started = asyncio.Event()

        async def fast_notify(uri: str) -> None:
            fast_received.append(uri)

        async def stalled_notify(_uri: str) -> None:
            stalled_started.set()
            await asyncio.sleep(1.0)  # Exceeds notify_timeout_s=0.05

        sub_mgr.subscribe("fast-session", early_uri, fast_notify)
        sub_mgr.subscribe("stalled-session", early_uri, stalled_notify)

        # Start consumer task reading from bus and dispatching via SubscriptionManager.
        async def _consume() -> None:
            async for ev in bus.subscribe():
                await sub_mgr.dispatch(ev)

        consumer_task = asyncio.create_task(_consume())
        await asyncio.sleep(0)

        relay = OutboxEventRelay(_BurstSource(), bus, poll_interval_s=0.05, batch_size=100)
        relay.start()
        try:
            for _ in range(200):
                if relay.last_seq == 320 and early_uri in fast_received:
                    break
                await asyncio.sleep(0.01)
            assert relay.last_seq == 320
            assert bus.dropped_events == 0
            assert early_uri in fast_received
            assert stalled_started.is_set()
        finally:
            await relay.stop()
            await bus.close()
            consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumer_task

    asyncio.run(scenario())


def test_local_artifact_store_enforces_quotas_durability_and_private_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo #8, #10, #14: Private permissions, per-artifact & cumulative quota, and durable fsync."""
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    store = LocalArtifactStore(tmp_path, max_artifact_bytes=1024, max_total_bytes=1800)

    # Single artifact over max_artifact_bytes fails cleanly without leaving staging debris.
    with pytest.raises(ArtifactQuotaExceededError):
        store.put(b"x" * 1025, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result")

    # Valid artifact succeeds, calls os.fsync for part + manifest, and uses private permissions on POSIX.
    m1 = store.put(
        b"a" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result", ttl_seconds=60
    )
    assert len(fsync_calls) >= 2
    if os.name != "nt":
        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
        art_dir = store.root / m1.artifact_id
        assert stat.S_IMODE(art_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((art_dir / "part-0.bin").stat().st_mode) == 0o600
        assert stat.S_IMODE((art_dir / "manifest.json").stat().st_mode) == 0o600

    # Cumulative quota rejects a second artifact that exceeds max_total_bytes.
    with pytest.raises(ArtifactQuotaExceededError):
        store.put(b"b" * 900, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result")

    # Expired artifact is reclaimed automatically before rejecting on quota.
    expired_store = LocalArtifactStore(tmp_path / "exp", max_artifact_bytes=1024, max_total_bytes=1500)
    m_exp = expired_store.put(
        b"e" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result", ttl_seconds=1
    )
    # Manually backdate expires_at in manifest so cleanup_expired reclaims it immediately.
    manifest_file = expired_store.root / m_exp.artifact_id / "manifest.json"
    manifest_file.write_text(
        manifest_file.read_text(encoding="utf-8").replace(str(m_exp.expires_at), str(time.time() - 10)),
        encoding="utf-8",
    )
    m_new = expired_store.put(
        b"n" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result"
    )
    assert m_new.size_bytes == 800

    # extract_graph_data_tool maps ArtifactQuotaExceededError to structured VALIDATION_ERROR.
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path / "extract"))
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.fetch_live_schema_or_none",
        lambda: {"vertexlabels": [{"name": "person"}], "edgelabels": []},
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.post",
        lambda *_args, **_kwargs: {
            "ok": True,
            "data": {"vertices": [{"label": "person", "properties": {"name": "A" * 2048}}], "edges": []},
        },
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.get_default_artifact_store",
        lambda _cfg: LocalArtifactStore(tmp_path / "extract", max_artifact_bytes=256, max_total_bytes=512),
    )
    err_res = server.extract_graph_data_tool(text="hello", output="artifact")
    assert err_res["ok"] is False
    assert err_res["error"]["type"] == "VALIDATION_ERROR"
    assert err_res["error"]["details"]["reason_code"] == "ARTIFACT_QUOTA_EXCEEDED"


def test_postgres_record_operation_rejects_unknown_or_already_recorded_operation() -> None:
    """Qodo #20: PostgresPlanStore.record_operation() raises LeaseConflictError when op update matches 0 rows."""
    rolled_back: list[BaseException | None] = []

    class _FakeConn:
        async def fetchone(self, query: str, params=None):
            if "UPDATE write_plans" in query:
                return {"version": 2}
            if "UPDATE plan_operations" in query:
                # Simulate unknown operation_id OR receipt_json IS NOT NULL -> 0 rows returned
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
    # Pool release received the exception so the DB transaction rolls back write_plans.version!
    assert len(rolled_back) == 1
    assert isinstance(rolled_back[0], LeaseConflictError)
