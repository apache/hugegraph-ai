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

"""Contract tests for readiness error redaction, outbox backpressure, and retrieve_context guards."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from hugegraph_mcp import runtime as runtime_mod
from hugegraph_mcp import server
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.envelope import envelope_ok
from hugegraph_mcp.events import InMemoryEventBus, OutboxEventRelay, ResourceEvent
from hugegraph_mcp.notifications import SubscriptionManager
from hugegraph_mcp.tools import retrieve_context


def test_readyz_does_not_leak_backend_exception_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """/readyz returns generic 'error' and logs full backend exception details server-side."""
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


def test_retrieve_context_forwards_warnings_and_partial_errors_across_snapshot_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """retrieve_context preserves AI warnings and partial_errors on page 1 and cursor pages."""
    partial = [{"stage": "graph", "error_type": "ReadTimeout", "count": 2}]

    def fake_post(path: str, **_kwargs):
        assert path == "/v1/retrieve-context"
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
    """Oversized query or invalid/oversized seed_ids fail validation before AI call."""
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
    """OutboxEventRelay backpressure prevents >256 bursts from evicting row #1 for fast subscribers."""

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
            await asyncio.sleep(1.0)

        sub_mgr.subscribe("fast-session", early_uri, fast_notify)
        sub_mgr.subscribe("stalled-session", early_uri, stalled_notify)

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
