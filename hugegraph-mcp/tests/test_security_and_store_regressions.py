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

"""Targeted regression tests for code review Batches 1-4."""

from __future__ import annotations

import asyncio
import gzip
import json
import socket
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import jwt
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pyhugegraph.utils.exceptions import ResponseTooLargeError
from pyhugegraph.utils.huge_config import HGraphConfig
from pyhugegraph.utils.huge_requests import HGraphSession
from starlette.testclient import TestClient

from hugegraph_mcp import server
from hugegraph_mcp.artifacts.base import ArtifactIntegrityError
from hugegraph_mcp.artifacts.local import LocalArtifactStore
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.cursor_store import InMemoryCursorStore
from hugegraph_mcp.elicitation import confirm_plan_via_elicitation
from hugegraph_mcp.oauth_verifier import OAuthBearerVerifier
from hugegraph_mcp.plan_store import PlanTransitionError, SQLitePlanStore
from hugegraph_mcp.resources import read_schema_resource
from hugegraph_mcp.runtime import VerifiedClaims, build_runtime, reset_current_actor, set_current_actor
from hugegraph_mcp.stores.base import (
    Actor,
    ActorAuthorizationError,
    LeaseConflictError,
    PlanOutcome,
    SyncToAsyncPlanStoreAdapter,
)
from hugegraph_mcp.stores.postgres import PostgresPlanStore
from hugegraph_mcp.write_plan import GraphTarget, OperationPlan, PlanStatus, WritePlan


def _sample_plan(
    plan_id: str = "wp_reg_1",
    *,
    created_at: int | None = None,
    expires_at: int | None = None,
) -> WritePlan:
    now = int(time.time())
    c_at = created_at if created_at is not None else now
    e_at = expires_at if expires_at is not None else c_at + 300
    return WritePlan(
        plan_id=plan_id,
        tool_name="apply_schema_tool",
        graph_target=GraphTarget("http://127.0.0.1:8080", "hugegraph", "DEFAULT"),
        principal="admin",
        operations=(
            OperationPlan(
                operation_id=f"{plan_id}:op:0000",
                kind="CREATE_SCHEMA",
                target={"schema_kind": "create_property_key", "name": "age"},
                expected_state={"exists": False},
                desired_state={"exists": True},
            ),
        ),
        payload_digest="digest-abc",
        schema_fingerprint="fp-1",
        status=PlanStatus.ISSUED,
        created_at=c_at,
        expires_at=e_at,
    )


def test_unscoped_actor_blocked_without_graph_routes(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)

    no_scope = Actor(issuer="https://idp.example", tenant="t1", subject="u1", scopes=frozenset())
    tok = set_current_actor(no_scope)
    try:
        res = server.inspect_schema_tool()
        assert res["ok"] is False
        assert res["error"]["type"] == "AUTHORIZATION_FAILED"

        with pytest.raises(ActorAuthorizationError):
            asyncio.run(
                read_schema_resource(
                    "default", "DEFAULT", "hugegraph", runtime=build_runtime(MCPConfig(state_dir=tmp_path))
                )
            )
    finally:
        reset_current_actor(tok)

    read_only = Actor(issuer="https://idp.example", tenant="t1", subject="u2", scopes=frozenset({"mcp:read"}))
    tok2 = set_current_actor(read_only)
    try:
        dry_schema = server.apply_schema_tool(
            mode="dry_run",
            operations=[{"type": "create_property_key", "name": "k1", "data_type": "TEXT"}],
        )
        assert dry_schema["ok"] is False
        assert dry_schema["error"]["type"] == "READONLY_VIOLATION"

        dry_del = server.delete_graph_data_tool(
            change_plan={"operations": [{"op": "delete_edge", "id": "e1"}]},
            dry_run=True,
        )
        assert dry_del["ok"] is False
        assert dry_del["error"]["type"] == "READONLY_VIOLATION"
    finally:
        reset_current_actor(tok2)


def test_http_session_ownership_blocks_cross_actor_session_hijack(tmp_path: Path) -> None:
    class _MultiActorVerifier:
        async def verify(self, token: str) -> VerifiedClaims | None:
            if token == "alice-tok":
                return VerifiedClaims(
                    issuer="https://idp.example",
                    tenant="acme",
                    subject="alice",
                    scopes=frozenset({"mcp:read", "mcp:write"}),
                )
            if token == "bob-tok":
                return VerifiedClaims(
                    issuer="https://idp.example",
                    tenant="acme",
                    subject="bob",
                    scopes=frozenset({"mcp:read", "mcp:write"}),
                )
            return None

    cfg = MCPConfig(state_dir=tmp_path, transport="streamable-http", readonly=False)
    app = server.create_http_app(cfg, require_auth=True, verifier=_MultiActorVerifier())
    with TestClient(app) as client:
        init_resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer alice-tok",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "alice-client", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        session_id = init_resp.headers.get("mcp-session-id")
        assert session_id

        # Bob attempts to hijack Alice's MCP session via DELETE or POST.
        hijack_del = client.delete(
            "/mcp",
            headers={"Authorization": "Bearer bob-tok", "mcp-session-id": session_id},
        )
        assert hijack_del.status_code in {401, 403, 404}

        hijack_post = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer bob-tok",
                "Accept": "application/json, text/event-stream",
                "mcp-session-id": session_id,
            },
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert hijack_post.status_code in {401, 403, 404}


def test_confirm_and_admin_writes_fail_closed_under_elicitation(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_ADMIN_MODE", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_CONFIRMATION_MODE", "elicitation")
    monkeypatch.setenv("HUGEGRAPH_MCP_TRANSPORT", "stdio")

    res_confirm = server.confirm_write_tool("wp_direct")
    assert res_confirm["ok"] is False
    assert res_confirm["error"]["type"] == "FEATURE_DISABLED"
    assert res_confirm["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

    res_cancel = server.cancel_task_tool(123)
    assert res_cancel["ok"] is False
    assert res_cancel["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

    res_refresh = server.refresh_vid_embeddings_tool(confirm=True)
    assert res_refresh["ok"] is False
    assert res_refresh["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"


def test_modern_elicitation_rejects_forged_replayed_and_mutated_plans(tmp_path: Path) -> None:
    cfg = MCPConfig(state_dir=tmp_path, readonly=False, confirmation_mode="elicitation", transport="stdio")
    store = SQLitePlanStore(tmp_path)
    plan = _sample_plan("wp_elicit_replay")
    store.save_plan(plan)

    class _ModernCtx:
        def __init__(self, input_responses=None, request_state=None):
            self.input_responses = input_responses
            self.request_state = request_state

        def _is_modern_protocol(self) -> bool:
            return True

    # Round 1 issues a server-backed single-use challenge.
    approved1, req1, _ = asyncio.run(confirm_plan_via_elicitation(_ModernCtx(), plan.plan_id, cfg=cfg))
    assert approved1 is False
    state_blob = req1.request_state
    assert isinstance(state_blob, str)

    # Forged state with unknown challenge_id is rejected.
    forged = dict(json.loads(state_blob))
    forged["challenge_id"] = "forged-challenge"
    accept_resp = type("_Resp", (), {"action": "accept", "data": True})()
    approved_forged, err_forged, _ = asyncio.run(
        confirm_plan_via_elicitation(
            _ModernCtx(input_responses={"confirm": accept_resp}, request_state=json.dumps(forged)),
            plan.plan_id,
            cfg=cfg,
        )
    )
    assert approved_forged is False
    assert err_forged["error"]["details"]["reason_code"] == "ELICITATION_STATE_MISMATCH"

    # Valid round 2 succeeds once, then replaying the same state_blob fails.
    approved2, err2, rec2 = asyncio.run(
        confirm_plan_via_elicitation(
            _ModernCtx(input_responses={"confirm": accept_resp}, request_state=state_blob),
            plan.plan_id,
            cfg=cfg,
        )
    )
    assert approved2 is True and err2 is None and rec2 is not None

    approved_replay, err_replay, _ = asyncio.run(
        confirm_plan_via_elicitation(
            _ModernCtx(input_responses={"confirm": accept_resp}, request_state=state_blob),
            plan.plan_id,
            cfg=cfg,
        )
    )
    assert approved_replay is False
    assert err_replay["error"]["details"]["reason_code"] == "ELICITATION_STATE_MISMATCH"

    # Post-wait plan cancellation fails closed.
    plan2 = _sample_plan("wp_elicit_cancelled")
    store.save_plan(plan2)

    class _CancelDuringWaitCtx:
        async def elicit(self, message, response_type=bool):
            store.transition_plan(plan2.plan_id, expected=PlanStatus.ISSUED, target=PlanStatus.EXPIRED)
            return accept_resp

    approved3, err3, _ = asyncio.run(confirm_plan_via_elicitation(_CancelDuringWaitCtx(), plan2.plan_id, cfg=cfg))
    assert approved3 is False
    assert err3["error"]["details"]["reason_code"] == "PLAN_STATE_CHANGED"


def test_oauth_verifier_hardening() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = "k1"
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    now = int(time.time())

    # Rejects insecure http:// jwks_url by default.
    with pytest.raises(ValueError, match="https://"):
        OAuthBearerVerifier(issuer="https://idp.example", audience="aud", jwks_url="http://idp.example/jwks.json")

    verifier = OAuthBearerVerifier(issuer="https://idp.example", audience="aud", jwks_payload={"keys": [jwk]})

    # Rejects non-string subject / tenant.
    bad_sub = jwt.encode(
        {"iss": "https://idp.example", "aud": "aud", "sub": 12345, "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    bad_tenant = jwt.encode(
        {"iss": "https://idp.example", "aud": "aud", "sub": "alice", "tenant": ["acme"], "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    assert asyncio.run(verifier.verify(bad_sub)) is None
    assert asyncio.run(verifier.verify(bad_tenant)) is None

    # Rejects JWK with use="enc".
    enc_jwk = {**jwk, "use": "enc"}
    enc_verifier = OAuthBearerVerifier(issuer="https://idp.example", audience="aud", jwks_payload={"keys": [enc_jwk]})
    good_tok = jwt.encode(
        {"iss": "https://idp.example", "aud": "aud", "sub": "alice", "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    assert asyncio.run(enc_verifier.verify(good_tok)) is None


def test_postgres_plan_store_rolls_back_on_partial_create_failure() -> None:
    released_excs: list[BaseException | None] = []

    class _FailingConn:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("plan_operations insert failed")

        async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
            return None

        async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            return []

    class _Pool:
        async def acquire(self):
            return _FailingConn()

        async def release(self, conn, exc: BaseException | None = None) -> None:
            released_excs.append(exc)

        async def close(self) -> None:
            return None

    store = PostgresPlanStore("postgresql://mock", pool=_Pool())
    actor = Actor(issuer="bearer", tenant="t1", subject="u1", scopes=frozenset({"mcp:write"}))
    with pytest.raises(RuntimeError, match="plan_operations insert failed"):
        asyncio.run(store.create(_sample_plan("wp_pg_err"), actor))
    assert len(released_excs) == 1
    assert isinstance(released_excs[0], RuntimeError)


def test_sqlite_claim_rejects_expired_and_adapter_clears_lease_on_finish(tmp_path: Path) -> None:
    sync_store = SQLitePlanStore(tmp_path)
    now = int(time.time())
    expired = _sample_plan("wp_exp_1", created_at=now - 60, expires_at=now - 10)
    sync_store.save_plan(expired)
    with pytest.raises(PlanTransitionError, match="expired"):
        sync_store.claim_plan("wp_exp_1", check_expiry=True)

    adapter = SyncToAsyncPlanStoreAdapter(sync_store)
    actor = Actor(issuer="bearer", tenant="t1", subject="u1", scopes=frozenset({"mcp:read", "mcp:write"}))
    plan = _sample_plan("wp_fin_1")

    async def _run() -> None:
        await adapter.create(plan, actor)
        lease = await adapter.claim(plan.plan_id, actor, "w1", ttl_s=30)
        finished = await adapter.finish(
            lease,
            actor,
            expected_version=lease.plan_version,
            outcome=PlanOutcome(status=PlanStatus.APPLIED, summary={"ok": True}),
        )
        assert finished.status is PlanStatus.APPLIED
        rec = sync_store.get_plan_record(plan.plan_id)
        assert rec is not None and rec["lease_owner"] is None
        with pytest.raises(LeaseConflictError):
            await adapter.renew(lease, actor, ttl_s=30)

    asyncio.run(_run())


def test_local_artifact_store_integrity_and_cursor_caps(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    manifest = store.put("hello world", owner_key="o1", tenant="t1", target_graph={"graph": "g"}, kind="preview")
    pinned = store.pin(manifest.artifact_id, owner_key="o1")
    assert pinned.pinned is True
    assert isinstance(pinned.part_sha256s, tuple)

    # Corrupt manifest raises ArtifactIntegrityError.
    manifest_path = tmp_path / "artifacts" / manifest.artifact_id / "manifest.json"
    manifest_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ArtifactIntegrityError):
        store.get_manifest(manifest.artifact_id, owner_key="o1")

    # Cursor store enforces per-actor and total-byte caps.
    cstore = InMemoryCursorStore(ttl_seconds=60.0, max_entries=10, max_entries_per_actor=2, max_total_bytes=2048)
    target = ("d", "DEFAULT", "g", "http://127.0.0.1:8080")
    c1 = cstore.issue(
        actor_key="a1", target=target, query_hash="q", fields=None, continuation_scope="s", buffered_items=["x" * 100]
    )
    c2 = cstore.issue(
        actor_key="a1", target=target, query_hash="q", fields=None, continuation_scope="s", buffered_items=["y" * 100]
    )
    c3 = cstore.issue(
        actor_key="a1", target=target, query_hash="q", fields=None, continuation_scope="s", buffered_items=["z" * 100]
    )
    assert c1 not in cstore._records
    assert c2 in cstore._records and c3 in cstore._records


def test_http_client_blocks_gzip_bomb_and_slow_trickle_headers() -> None:
    def _serve_once(handler):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _loop():
            try:
                conn, _ = srv.accept()
                with conn:
                    conn.recv(4096)
                    handler(conn)
            except Exception:
                pass
            finally:
                srv.close()

        threading.Thread(target=_loop, daemon=True).start()
        return port

    # 1. Small-wire 1MB gzip bomb capped at 4096 bytes.
    bomb = gzip.compress(b"A" * (1024 * 1024))
    assert len(bomb) < 4096
    hdr1 = (
        f"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: {len(bomb)}\r\nConnection: close\r\n\r\n"
    ).encode()
    p1 = _serve_once(lambda c: c.sendall(hdr1 + bomb))
    cfg1 = HGraphConfig(
        url=f"http://127.0.0.1:{p1}",
        username="u",
        password="p",
        graph_name="g",
        graphspace="DEFAULT",
    )
    sess1 = HGraphSession(cfg1, retries=0)
    try:
        with (
            pytest.raises(ResponseTooLargeError) as exc_info,
            sess1.request_guard(max_response_bytes=4096, deadline_seconds=5.0, retries=False),
        ):
            sess1.request("/test", validator=lambda r, **_k: r.content)
        assert exc_info.value.actual_bytes == 4097
    finally:
        sess1.close()

    # 2. Slow-trickle headers aborted within deadline.
    def _trickle(c):
        c.sendall(b"HTTP/1.1 200 OK\r\n")
        for i in range(30):
            time.sleep(0.06)
            c.sendall(f"X-H-{i}: v\r\n".encode())
        c.sendall(b"Content-Length: 2\r\n\r\n{}")

    p2 = _serve_once(_trickle)
    cfg2 = HGraphConfig(
        url=f"http://127.0.0.1:{p2}",
        username="u",
        password="p",
        graph_name="g",
        graphspace="DEFAULT",
    )
    sess2 = HGraphSession(cfg2, retries=2)
    t0 = time.monotonic()
    try:
        with pytest.raises(requests.exceptions.ReadTimeout), sess2.request_guard(deadline_seconds=0.3):
            sess2.request("/test", validator=lambda r, **_k: r.content)
        assert (time.monotonic() - t0) < 1.5
    finally:
        sess2.close()

    # 3. Valid raw deflate JSON succeeds within guard.
    co = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    body = co.compress(b'{"ok":true}') + co.flush()
    hdr3 = (
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Encoding: deflate\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode()
    p3 = _serve_once(lambda c: c.sendall(hdr3 + body))
    cfg3 = HGraphConfig(
        url=f"http://127.0.0.1:{p3}",
        username="u",
        password="p",
        graph_name="g",
        graphspace="DEFAULT",
    )
    sess3 = HGraphSession(cfg3, retries=0)
    try:
        with sess3.request_guard(max_response_bytes=4096, deadline_seconds=5.0, retries=False):
            assert sess3.request("/test", validator=lambda r, **_k: r.json()) == {"ok": True}
    finally:
        sess3.close()
