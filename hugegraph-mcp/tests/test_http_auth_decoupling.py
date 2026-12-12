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

"""Regression tests decoupling HTTP authentication/authorization from graph route configuration."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from mcp import types as mcp_types
from starlette.testclient import TestClient

from hugegraph_mcp import prompts, resources, server
from hugegraph_mcp.artifacts import get_default_artifact_store
from hugegraph_mcp.authorization import (
    ReadonlyViolationError,
    authorize_actor_for_config,
)
from hugegraph_mcp.config import MCPConfig, parse_bool
from hugegraph_mcp.confirmation_store import ConfirmationStore
from hugegraph_mcp.graph_routes import GraphRouteError, GraphRouteNotFoundError, GraphRouteRegistry
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.runtime import build_runtime, reset_current_actor, set_current_actor
from hugegraph_mcp.stores.base import Actor, ActorAuthorizationError, default_stdio_actor
from hugegraph_mcp.write_executor import WriteExecutor, WriteExecutorRegistry, cancel_write_plan
from hugegraph_mcp.write_plan import GraphTarget, OperationPlan, PlanStatus, WritePlan


def _rsa_jwks(kid: str = "k-auth-1") -> tuple[Any, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return private_key, json.dumps({"keys": [jwk]})


def _sign_jwt(
    private_key: Any,
    *,
    kid: str = "k-auth-1",
    issuer: str = "https://idp.example.com",
    audience: str = "hugegraph-mcp",
    subject: str = "alice",
    tenant: str = "acme",
    scope: str = "mcp:read",
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "tenant": tenant,
        "exp": now + 300,
    }
    if scope:
        payload["scope"] = scope
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


def _sample_plan(
    plan_id: str = "wp_auth_1",
    *,
    graph: str = "hugegraph",
    graphspace: str = "DEFAULT",
) -> WritePlan:
    now = int(time.time())
    return WritePlan(
        plan_id=plan_id,
        tool_name="apply_schema_tool",
        graph_target=GraphTarget("http://127.0.0.1:8080", graph, graphspace),
        principal="admin",
        operations=(
            OperationPlan(
                operation_id=f"{plan_id}:op:0",
                kind="CREATE_SCHEMA",
                target={"schema_kind": "create_property_key", "name": "age"},
                expected_state={"exists": False},
                desired_state={"exists": True},
            ),
        ),
        payload_digest="digest-auth-1",
        schema_fingerprint="fp-auth-1",
        status=PlanStatus.ISSUED,
        created_at=now,
        expires_at=now + 300,
    )


def _extract_mcp_jsonrpc_message(response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" in content_type:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload:
                    return json.loads(payload)
        raise AssertionError(f"No JSON-RPC data line in SSE body: {response.text!r}")
    return response.json()


def _mcp_initialize(client: TestClient, token: str) -> tuple[int, str | None, Any]:
    resp = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "auth-test", "version": "1.0"},
            },
        },
    )
    return resp.status_code, resp.headers.get("mcp-session-id"), resp


def _mcp_post(
    client: TestClient,
    token: str,
    session_id: str,
    *,
    method: str,
    params: dict[str, Any],
    req_id: int = 2,
):
    return client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "mcp-session-id": session_id,
        },
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
    )


def _extract_tool_envelope(rpc_response: dict[str, Any]) -> dict[str, Any]:
    result = rpc_response["result"]
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for item in result.get("content", ()):
        if item.get("type") == "text":
            return json.loads(item["text"])
    raise AssertionError(f"Could not extract tool envelope from {rpc_response!r}")


# ========== 1. Unified readonly & preview behavior regardless of graph_routes ==========


@pytest.mark.parametrize("with_routes", [False, True])
def test_readonly_blocks_confirm_and_cancel_identically_with_or_without_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    with_routes: bool,
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "true")
    if with_routes:
        monkeypatch.setenv(
            "HUGEGRAPH_MCP_GRAPH_ROUTES",
            json.dumps(
                [
                    {
                        "alias": "default",
                        "graph_name": "hugegraph",
                        "graphspace": "DEFAULT",
                        "graph_url": "http://127.0.0.1:8080",
                        "readonly": False,
                    }
                ]
            ),
        )
    else:
        monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)

    store = SQLitePlanStore(tmp_path)
    plan = _sample_plan("wp_ro_parity")
    store.save_plan(plan)
    conf_store = ConfirmationStore(tmp_path)
    conf_store.issue(
        nonce="nonce-ro-parity",
        plan_hash="hash-ro-parity",
        expires_at=plan.expires_at,
        plan_payload={"op": "create"},
    )
    conf_store.bind_plan_id(nonce="nonce-ro-parity", plan_id=plan.plan_id)

    confirm_res = server.confirm_write_tool(plan.plan_id)
    assert confirm_res["ok"] is False
    assert confirm_res["error"]["type"] == "READONLY_VIOLATION"
    assert confirm_res["meta"]["readonly"] is True

    cancel_res = server.cancel_write_plan_tool(plan.plan_id)
    assert cancel_res["ok"] is False
    assert cancel_res["error"]["type"] == "READONLY_VIOLATION"
    assert cancel_res["meta"]["readonly"] is True

    # Neither tool mutated the plan or revoked the confirmation token.
    persisted = store.get_plan(plan.plan_id)
    assert persisted is not None and persisted.status is PlanStatus.ISSUED
    assert conf_store.has_consumed("nonce-ro-parity") is False


def test_write_executor_confirm_and_cancel_reject_readonly_before_touching_stores(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "true")

    class _ExplodingPlanStore:
        def __getattr__(self, name: str):
            raise AssertionError(f"PlanStore.{name} must not be touched in readonly mode")

    adapter = Mock()
    registry = WriteExecutorRegistry()
    registry.register("CREATE_SCHEMA", adapter)

    executor = WriteExecutor(store=_ExplodingPlanStore(), registry=registry)  # type: ignore[arg-type]
    confirm_res = executor.confirm("wp_any")
    assert confirm_res["ok"] is False
    assert confirm_res["error"]["type"] == "READONLY_VIOLATION"
    assert confirm_res["meta"]["readonly"] is True
    adapter.assert_not_called()

    monkeypatch.setattr(
        "hugegraph_mcp.write_executor.plan_store_from_config",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("plan_store_from_config must not be called")),
    )
    cancel_res = cancel_write_plan("wp_any")
    assert cancel_res["ok"] is False
    assert cancel_res["error"]["type"] == "READONLY_VIOLATION"
    assert cancel_res["meta"]["readonly"] is True


@pytest.mark.parametrize("with_routes", [False, True])
def test_readonly_preview_tools_have_zero_divergence_with_or_without_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    with_routes: bool,
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "true")
    if with_routes:
        monkeypatch.setenv(
            "HUGEGRAPH_MCP_GRAPH_ROUTES",
            json.dumps(
                [
                    {
                        "alias": "default",
                        "graph_name": "hugegraph",
                        "graphspace": "DEFAULT",
                        "graph_url": "http://127.0.0.1:8080",
                    }
                ]
            ),
        )
    else:
        monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)

    empty_schema = {
        "schema": {
            "propertykeys": [{"name": "name", "data_type": "TEXT"}],
            "vertexlabels": [{"name": "person", "properties": ["name"], "primary_keys": ["name"]}],
            "edgelabels": [
                {
                    "name": "knows",
                    "source_label": "person",
                    "target_label": "person",
                    "properties": [],
                }
            ],
            "indexlabels": [],
        },
        "simple_schema": {"vertices": ["person"], "edges": ["knows"]},
        "readonly": True,
    }
    monkeypatch.setattr("hugegraph_mcp.tools.manage_schema.schema_tools.get_live_schema", lambda: empty_schema)
    monkeypatch.setattr("hugegraph_mcp.tools.manage_graph_data._fetch_live_schema", lambda: empty_schema)
    monkeypatch.setattr(
        "hugegraph_mcp.tools.manage_graph_data.gremlin_tools.execute_gremlin_read",
        lambda _q: {"data": [1], "total": 1, "duration_ms": 1, "is_read": True},
    )

    op = [{"type": "create_property_key", "name": "age", "data_type": "INT"}]
    del_plan = {
        "operations": [
            {
                "op": "delete_edge",
                "label": "knows",
                "source_label": "person",
                "source_match": {"name": "Alice"},
                "target_label": "person",
                "target_match": {"name": "Bob"},
            }
        ]
    }

    prep_res = server.prepare_write_tool(kind="schema", mode="dry_run", operations=op)
    schema_dry = server.apply_schema_tool(mode="dry_run", operations=op)
    del_dry = server.delete_graph_data_tool(change_plan=del_plan, dry_run=True)

    for res in (prep_res, schema_dry, del_dry):
        assert res["ok"] is True
        assert res["data"]["readonly_preview_only"] is True
        assert res["data"]["confirmable"] is False
        assert "plan_id" not in res["data"]

    # Confirming/applying is uniformly rejected with READONLY_VIOLATION.
    apply_res = server.apply_schema_tool(mode="apply", operations=op, confirm=True)
    del_apply = server.delete_graph_data_tool(change_plan=del_plan, dry_run=False, confirm=True)
    assert apply_res["ok"] is False and apply_res["error"]["type"] == "READONLY_VIOLATION"
    assert del_apply["ok"] is False and del_apply["error"]["type"] == "READONLY_VIOLATION"


# ========== 2. Server-level allowed_tenants & oauth_required_scopes without graph_routes ==========


def test_config_parses_allowed_tenants_oauth_required_scopes_and_parse_bool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOWED_TENANTS", " acme , , beta , ")
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES", " mcp:read , graph:prod , ")
    cfg = MCPConfig.from_env()
    assert cfg.allowed_tenants == frozenset({"acme", "beta"})
    assert cfg.oauth_required_scopes == frozenset({"mcp:read", "graph:prod"})

    # Cache invalidates when either env var changes.
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOWED_TENANTS", "gamma")
    cfg2 = MCPConfig.from_env()
    assert cfg2.allowed_tenants == frozenset({"gamma"})

    assert parse_bool("off", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is False
    assert parse_bool("OFF", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is False
    assert parse_bool("false", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is False
    assert parse_bool("0", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is False
    assert parse_bool("no", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is False
    assert parse_bool("on", "HUGEGRAPH_MCP_REQUIRE_AUTH", False) is True
    assert parse_bool("invalid", "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is True
    assert parse_bool(None, "HUGEGRAPH_MCP_REQUIRE_AUTH", True) is True


def test_authorize_actor_for_config_enforces_server_policies_without_routes() -> None:
    cfg = MCPConfig(
        readonly=False,
        allowed_tenants=frozenset({"acme"}),
        oauth_required_scopes=frozenset({"mcp:read", "graph:prod"}),
    )

    # local-stdio is exempt from server-level HTTP tenant/oauth scope lists, but still subject to readonly.
    authorize_actor_for_config(default_stdio_actor(), cfg, write=True)
    ro_cfg = MCPConfig(readonly=True, allowed_tenants=frozenset({"acme"}))
    with pytest.raises(ReadonlyViolationError):
        authorize_actor_for_config(default_stdio_actor(), ro_cfg, write=True)

    # Wrong tenant HTTP actor is rejected.
    wrong_tenant = Actor(
        issuer="https://idp.example.com",
        tenant="evil",
        subject="mallory",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )
    with pytest.raises(ActorAuthorizationError, match="Tenant"):
        authorize_actor_for_config(wrong_tenant, cfg, write=False)

    # Missing required OAuth scope is rejected.
    missing_scope = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read"}),
    )
    with pytest.raises(ActorAuthorizationError, match="required scopes"):
        authorize_actor_for_config(missing_scope, cfg, write=False)

    # Authorized actor passes.
    good = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read", "mcp:write", "graph:prod"}),
    )
    authorize_actor_for_config(good, cfg, write=True)


def test_http_allowed_tenants_and_oauth_required_scopes_work_without_graph_routes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("HUGEGRAPH_MCP_BEARER_SECRET", raising=False)
    monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)

    private_key, jwks_json = _rsa_jwks()
    cfg = MCPConfig.from_env(
        {
            "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path),
            "HUGEGRAPH_MCP_TRANSPORT": "streamable-http",
            "HUGEGRAPH_MCP_READONLY": "true",
            "HUGEGRAPH_MCP_OAUTH_ISSUER": "https://idp.example.com",
            "HUGEGRAPH_MCP_OAUTH_AUDIENCE": "hugegraph-mcp",
            "HUGEGRAPH_MCP_OAUTH_JWKS_JSON": jwks_json,
            "HUGEGRAPH_MCP_ALLOWED_TENANTS": "acme",
            "HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES": "mcp:read,graph:prod",
        }
    )
    app = server.create_http_app(cfg, require_auth=True)

    wrong_tenant_jwt = _sign_jwt(private_key, tenant="evil", scope="mcp:read graph:prod")
    missing_scope_jwt = _sign_jwt(private_key, tenant="acme", scope="mcp:read")
    valid_jwt = _sign_jwt(private_key, tenant="acme", scope="mcp:read graph:prod")

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200

        # Missing required OAuth scope fails at verifier -> 401.
        status_scope, _, _ = _mcp_initialize(client, missing_scope_jwt)
        assert status_scope == 401

        # Disallowed tenant fails at ActorContextMiddleware -> 403 JSON.
        status_tenant, _, resp_tenant = _mcp_initialize(client, wrong_tenant_jwt)
        assert status_tenant == 403
        assert resp_tenant.json()["error"] == "forbidden"

        # Valid tenant + required scopes succeeds.
        status_ok, session_id, _ = _mcp_initialize(client, valid_jwt)
        assert status_ok == 200
        assert session_id


def test_http_empty_scope_jwt_still_reaches_mcp_authorization_failed_when_required_scopes_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("HUGEGRAPH_MCP_BEARER_SECRET", raising=False)
    monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)

    private_key, jwks_json = _rsa_jwks()
    cfg = MCPConfig.from_env(
        {
            "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path),
            "HUGEGRAPH_MCP_TRANSPORT": "streamable-http",
            "HUGEGRAPH_MCP_READONLY": "true",
            "HUGEGRAPH_MCP_OAUTH_ISSUER": "https://idp.example.com",
            "HUGEGRAPH_MCP_OAUTH_AUDIENCE": "hugegraph-mcp",
            "HUGEGRAPH_MCP_OAUTH_JWKS_JSON": jwks_json,
        }
    )
    app = server.create_http_app(cfg, require_auth=True)
    empty_scope_jwt = _sign_jwt(private_key, tenant="acme", scope="")

    with TestClient(app) as client:
        status_init, session_id, _ = _mcp_initialize(client, empty_scope_jwt)
        assert status_init == 200
        assert session_id is not None

        tool_resp = _mcp_post(
            client,
            empty_scope_jwt,
            session_id,
            method="tools/call",
            params={"name": "inspect_graph_tool", "arguments": {}},
        )
        assert tool_resp.status_code == 200
        envelope = _extract_tool_envelope(_extract_mcp_jsonrpc_message(tool_resp))
        assert envelope["ok"] is False
        assert envelope["error"]["type"] == "AUTHORIZATION_FAILED"

        # Prompt invocation must also fail closed for an empty-scope JWT.
        prompt_resp = _mcp_post(
            client,
            empty_scope_jwt,
            session_id,
            method="prompts/get",
            params={"name": "explore_graph", "arguments": {"question": "list labels"}},
            req_id=3,
        )
        assert prompt_resp.status_code == 200
        prompt_msg = _extract_mcp_jsonrpc_message(prompt_resp)
        assert "error" in prompt_msg
        assert "hugegraph://" not in json.dumps(prompt_msg)

        # Authorized mcp:read JWT can invoke explore_graph prompt cleanly.
        read_jwt = _sign_jwt(private_key, tenant="acme", scope="mcp:read")
        status_ok, session_ok, _ = _mcp_initialize(client, read_jwt)
        assert status_ok == 200 and session_ok is not None
        ok_prompt_resp = _mcp_post(
            client,
            read_jwt,
            session_ok,
            method="prompts/get",
            params={"name": "explore_graph", "arguments": {"question": "list labels"}},
            req_id=4,
        )
        assert ok_prompt_resp.status_code == 200
        ok_prompt_msg = _extract_mcp_jsonrpc_message(ok_prompt_resp)
        assert "result" in ok_prompt_msg
        assert "hugegraph://" in json.dumps(ok_prompt_msg["result"])


# ========== 3. Static bearer secret, readonly defaults, blank scopes, and REQUIRE_AUTH ==========


def test_static_bearer_whitespace_secret_falls_through_and_blank_scopes_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. Whitespace-only BEARER_SECRET must NOT activate static bearer; OAuth takes effect.
    private_key, jwks_json = _rsa_jwks()
    monkeypatch.setenv("HUGEGRAPH_MCP_BEARER_SECRET", "   \t  ")
    monkeypatch.delenv("HUGEGRAPH_MCP_BEARER_SCOPES", raising=False)
    oauth_cfg = MCPConfig.from_env(
        {
            "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path / "oauth"),
            "HUGEGRAPH_MCP_TRANSPORT": "streamable-http",
            "HUGEGRAPH_MCP_OAUTH_ISSUER": "https://idp.example.com",
            "HUGEGRAPH_MCP_OAUTH_AUDIENCE": "hugegraph-mcp",
            "HUGEGRAPH_MCP_OAUTH_JWKS_JSON": jwks_json,
        }
    )
    app_oauth = server.create_http_app(oauth_cfg, require_auth=True)
    valid_jwt = _sign_jwt(private_key, scope="mcp:read")
    with TestClient(app_oauth) as client:
        st_ws, _, _ = _mcp_initialize(client, "   ")
        assert st_ws == 401
        st_jwt, _, _ = _mcp_initialize(client, valid_jwt)
        assert st_jwt == 200

    # 2. Explicit blank HUGEGRAPH_MCP_BEARER_SCOPES=" , " fails closed with zero scopes (no escalation).
    monkeypatch.setenv("HUGEGRAPH_MCP_BEARER_SECRET", "  shared-secret  ")
    monkeypatch.setenv("HUGEGRAPH_MCP_BEARER_SCOPES", " , ")
    cfg_blank_scopes = MCPConfig(
        state_dir=tmp_path / "blank",
        transport="streamable-http",
        readonly=False,
    )
    app_blank = server.create_http_app(cfg_blank_scopes, require_auth=True)
    with TestClient(app_blank) as client:
        status_init, session_id, _ = _mcp_initialize(client, "shared-secret")
        assert status_init == 200
        assert session_id is not None
        tool_resp = _mcp_post(
            client,
            "shared-secret",
            session_id,
            method="tools/call",
            params={"name": "inspect_graph_tool", "arguments": {}},
        )
        envelope = _extract_tool_envelope(_extract_mcp_jsonrpc_message(tool_resp))
        assert envelope["ok"] is False
        assert envelope["error"]["type"] == "AUTHORIZATION_FAILED"

    # 3. Unset HUGEGRAPH_MCP_BEARER_SCOPES grants only mcp:read under readonly=True,
    #    and mcp:read + mcp:write under readonly=False.
    monkeypatch.delenv("HUGEGRAPH_MCP_BEARER_SCOPES", raising=False)
    ro_app = server.create_http_app(
        MCPConfig(state_dir=tmp_path / "ro", transport="streamable-http", readonly=True),
        require_auth=True,
    )
    rw_app = server.create_http_app(
        MCPConfig(state_dir=tmp_path / "rw", transport="streamable-http", readonly=False),
        require_auth=True,
    )

    def _extract_static_scopes(app) -> frozenset[str]:
        for mw in app.user_middleware:
            if mw.cls.__name__ == "ActorContextMiddleware":
                verifier = mw.kwargs["verifier"]
                claims = asyncio.run(verifier.verify("shared-secret"))
                assert claims is not None
                return claims.scopes
        raise AssertionError("ActorContextMiddleware not found")

    assert _extract_static_scopes(ro_app) == frozenset({"mcp:read"})
    assert _extract_static_scopes(rw_app) == frozenset({"mcp:read", "mcp:write"})


def test_main_parses_require_auth_with_parse_bool_including_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    captured: list[bool] = []
    monkeypatch.setenv("HUGEGRAPH_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_k: None)
    monkeypatch.setattr(
        server,
        "create_http_app",
        lambda _cfg, *, require_auth=True, verifier=None: captured.append(require_auth) or object(),
    )

    monkeypatch.setenv("HUGEGRAPH_MCP_REQUIRE_AUTH", "off")
    server.main()
    monkeypatch.setenv("HUGEGRAPH_MCP_REQUIRE_AUTH", "garbage")
    server.main()

    assert captured == [False, True]


# ========== 4. Non-empty graph_routes without "default" fails closed ==========


def test_non_empty_graph_routes_without_default_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    routes_without_default = json.dumps(
        [
            {
                "alias": "analytics",
                "graph_name": "social_graph",
                "graph_url": "http://hg-analytics:8080",
                "allowed_tenants": ["acme"],
            }
        ]
    )
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_GRAPH_ROUTES", routes_without_default)
    cfg = MCPConfig.from_env()

    registry = GraphRouteRegistry.from_config(cfg)
    assert registry.resolve("analytics").graph_name == "social_graph"
    with pytest.raises(GraphRouteNotFoundError):
        registry.resolve(None)
    with pytest.raises(GraphRouteNotFoundError):
        registry.resolve("default")

    # Empty JSON array fails closed too.
    with pytest.raises(GraphRouteError):
        GraphRouteRegistry.from_config(MCPConfig(graph_routes_json="[]"))

    # Public tool, runtime startup, resources, and prompts all fail closed.
    tool_res = server.inspect_graph_tool()
    assert tool_res["ok"] is False
    assert tool_res["error"]["type"] == "VALIDATION_ERROR"

    with pytest.raises(GraphRouteNotFoundError):
        build_runtime(cfg)
    with pytest.raises(GraphRouteNotFoundError):
        asyncio.run(resources.read_schema_resource("default", "DEFAULT", "hugegraph"))
    with pytest.raises(GraphRouteNotFoundError):
        asyncio.run(resources.read_plan_resource("wp_1"))
    with pytest.raises(GraphRouteNotFoundError):
        asyncio.run(resources.read_artifact_manifest_resource("art_1"))
    with pytest.raises(GraphRouteNotFoundError):
        prompts.render_explore_graph_prompt("list vertices")


# ========== 5. plan://, artifact://, subscriptions, and prompts authorization ==========


def test_plan_and_artifact_resources_enforce_route_and_server_policies_and_target_graph(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    route = {
        "alias": "default",
        "graph_name": "routed_graph",
        "graphspace": "PROD",
        "graph_url": "http://routed:8080",
        "allowed_tenants": ["acme"],
        "required_scopes": ["graph:prod"],
    }
    cfg = MCPConfig.from_env(
        {
            "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path),
            "HUGEGRAPH_MCP_GRAPH_ROUTES": json.dumps([route]),
        }
    )
    rt = build_runtime(cfg)

    good_actor = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )
    missing_route_scope = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read"}),
    )
    wrong_tenant = Actor(
        issuer="https://idp.example.com",
        tenant="evil",
        subject="alice",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )

    matching_plan = _sample_plan("wp_routed_ok", graph="routed_graph", graphspace="PROD")
    other_graph_plan = _sample_plan("wp_other_graph", graph="other_graph", graphspace="PROD")
    asyncio.run(rt.plan_store.create(matching_plan, good_actor))
    asyncio.run(rt.plan_store.create(other_graph_plan, good_actor))

    art_store = get_default_artifact_store(cfg)
    matching_art = art_store.put(
        "routed payload",
        owner_key=good_actor.principal_key,
        tenant=good_actor.tenant,
        target_graph={"url": "http://routed:8080", "graph": "routed_graph", "graphspace": "PROD"},
        kind="preview",
    )
    other_graph_art = art_store.put(
        "wrong graph payload",
        owner_key=good_actor.principal_key,
        tenant=good_actor.tenant,
        target_graph={"url": "http://other:8080", "graph": "other_graph", "graphspace": "PROD"},
        kind="preview",
    )

    # Authorized actor reads matching plan and artifact manifest/part.
    plan_payload = json.loads(asyncio.run(resources.read_plan_resource("wp_routed_ok", runtime=rt, actor=good_actor)))
    assert plan_payload["plan_id"] == "wp_routed_ok"
    art_payload = json.loads(
        asyncio.run(resources.read_artifact_manifest_resource(matching_art.artifact_id, runtime=rt, actor=good_actor))
    )
    assert art_payload["manifest"]["artifact_id"] == matching_art.artifact_id
    part_payload = json.loads(
        asyncio.run(resources.read_artifact_part_resource(matching_art.artifact_id, 0, runtime=rt, actor=good_actor))
    )
    assert part_payload["content"] == "routed payload"

    # Cross-graph plan and artifact are masked as not found even for the same owner.
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(resources.read_plan_resource("wp_other_graph", runtime=rt, actor=good_actor))
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(
            resources.read_artifact_manifest_resource(other_graph_art.artifact_id, runtime=rt, actor=good_actor)
        )
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(resources.read_artifact_part_resource(other_graph_art.artifact_id, 0, runtime=rt, actor=good_actor))

    # Wrong tenant and missing route scope are rejected on plan:// and artifact://.
    for denied_actor in (missing_route_scope, wrong_tenant):
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(resources.read_plan_resource("wp_routed_ok", runtime=rt, actor=denied_actor))
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(
                resources.read_artifact_manifest_resource(matching_art.artifact_id, runtime=rt, actor=denied_actor)
            )
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(
                resources.read_artifact_part_resource(matching_art.artifact_id, 0, runtime=rt, actor=denied_actor)
            )

    # Subscribe / unsubscribe handlers also enforce route + target_graph authorization.
    handlers: dict[str, Any] = {}

    class _FakeLowLevel:
        def add_request_handler(self, name: str, params_cls: Any, handler: Any) -> None:
            handlers[name] = handler

    class _FakeMCP:
        _mcp_server = _FakeLowLevel()

        def resource(self, *args: Any, **kwargs: Any):
            return lambda fn: fn

    resources.register_resources(_FakeMCP())
    monkeypatch.setattr("hugegraph_mcp.resources.get_current_runtime", lambda: rt)

    class _FakeCtx:
        session = type("_Sess", (), {"session_id": "s-auth"})()

    for denied_actor in (missing_route_scope, wrong_tenant):
        tok = set_current_actor(denied_actor)
        try:
            with pytest.raises(ActorAuthorizationError):
                asyncio.run(
                    handlers["resources/subscribe"](
                        _FakeCtx(),
                        mcp_types.SubscribeRequestParams(uri=f"artifact://{matching_art.artifact_id}"),  # type: ignore[arg-type]
                    )
                )
            with pytest.raises(ActorAuthorizationError):
                asyncio.run(
                    handlers["resources/unsubscribe"](
                        _FakeCtx(),
                        mcp_types.UnsubscribeRequestParams(uri=f"artifact://{matching_art.artifact_id}"),  # type: ignore[arg-type]
                    )
                )
        finally:
            reset_current_actor(tok)

    # Authorized actor subscribing to cross-graph artifact gets masked ValueError.
    tok = set_current_actor(good_actor)
    try:
        with pytest.raises(ValueError, match="not found"):
            asyncio.run(
                handlers["resources/subscribe"](
                    _FakeCtx(),
                    mcp_types.SubscribeRequestParams(uri=f"artifact://{other_graph_art.artifact_id}"),  # type: ignore[arg-type]
                )
            )
        # Matching artifact subscribe & unsubscribe succeed.
        asyncio.run(
            handlers["resources/subscribe"](
                _FakeCtx(),
                mcp_types.SubscribeRequestParams(uri=f"artifact://{matching_art.artifact_id}"),  # type: ignore[arg-type]
            )
        )
        asyncio.run(
            handlers["resources/unsubscribe"](
                _FakeCtx(),
                mcp_types.UnsubscribeRequestParams(uri=f"artifact://{matching_art.artifact_id}"),  # type: ignore[arg-type]
            )
        )
    finally:
        reset_current_actor(tok)


def test_all_prompts_enforce_read_authorization_before_leaking_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HUGEGRAPH_MCP_GRAPH_ROUTES", raising=False)
    monkeypatch.setenv("HUGEGRAPH_MCP_DEPLOYMENT", "secret-prod-dep")
    monkeypatch.setenv("HUGEGRAPH_GRAPH", "secret-prod-graph")
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOWED_TENANTS", "acme")
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES", "mcp:read,graph:prod")

    prompt_calls = [
        lambda: prompts.render_explore_graph_prompt(""),
        lambda: prompts.render_design_graph_schema_prompt(""),
        lambda: prompts.render_review_write_plan_prompt(""),
        lambda: prompts.render_investigate_write_status_prompt(""),
        lambda: prompts.render_ingest_text_to_graph_prompt(""),
        lambda: prompts.render_optimize_gremlin_query_prompt(""),
    ]

    unauthorized_actors = [
        Actor(issuer="https://idp.example.com", tenant="acme", subject="u1", scopes=frozenset()),
        Actor(
            issuer="https://idp.example.com",
            tenant="evil",
            subject="u2",
            scopes=frozenset({"mcp:read", "graph:prod"}),
        ),
        Actor(
            issuer="https://idp.example.com",
            tenant="acme",
            subject="u3",
            scopes=frozenset({"mcp:read"}),
        ),
    ]

    for bad_actor in unauthorized_actors:
        tok = set_current_actor(bad_actor)
        try:
            for call in prompt_calls:
                with pytest.raises(ActorAuthorizationError):
                    call()
        finally:
            reset_current_actor(tok)

    # Authorized actor receives rendered prompt with configured target URIs.
    good = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )
    tok = set_current_actor(good)
    try:
        rendered = prompts.render_explore_graph_prompt("show schema")
        assert "hugegraph://secret-prod-dep/DEFAULT/secret-prod-graph/schema" in rendered
    finally:
        reset_current_actor(tok)

    # Route-level tenant/scope policy is also enforced on prompts when graph_routes is configured.
    monkeypatch.delenv("HUGEGRAPH_MCP_ALLOWED_TENANTS", raising=False)
    monkeypatch.delenv("HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES", raising=False)
    monkeypatch.setenv(
        "HUGEGRAPH_MCP_GRAPH_ROUTES",
        json.dumps(
            [
                {
                    "alias": "default",
                    "graph_name": "routed_prompt_graph",
                    "allowed_tenants": ["acme"],
                    "required_scopes": ["graph:prompt"],
                }
            ]
        ),
    )
    tok_wrong = set_current_actor(
        Actor(
            issuer="https://idp.example.com",
            tenant="other",
            subject="u4",
            scopes=frozenset({"mcp:read", "graph:prompt"}),
        )
    )
    try:
        with pytest.raises(ActorAuthorizationError):
            prompts.render_explore_graph_prompt("show schema")
    finally:
        reset_current_actor(tok_wrong)

    tok_ok = set_current_actor(
        Actor(
            issuer="https://idp.example.com",
            tenant="acme",
            subject="alice",
            scopes=frozenset({"mcp:read", "graph:prompt"}),
        )
    )
    try:
        rendered_routed = prompts.render_explore_graph_prompt("show schema")
        assert "routed_prompt_graph" in rendered_routed
    finally:
        reset_current_actor(tok_ok)


def test_server_level_policies_enforce_on_plan_and_artifact_resources_without_routes(
    tmp_path: Path,
) -> None:
    cfg = MCPConfig.from_env(
        {
            "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path),
            "HUGEGRAPH_MCP_ALLOWED_TENANTS": "acme",
            "HUGEGRAPH_MCP_OAUTH_REQUIRED_SCOPES": "mcp:read,graph:prod",
        }
    )
    rt = build_runtime(cfg)
    good = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )
    wrong_tenant = Actor(
        issuer="https://idp.example.com",
        tenant="evil",
        subject="alice",
        scopes=frozenset({"mcp:read", "graph:prod"}),
    )
    missing_scope = Actor(
        issuer="https://idp.example.com",
        tenant="acme",
        subject="alice",
        scopes=frozenset({"mcp:read"}),
    )

    plan = _sample_plan("wp_srv_policy")
    asyncio.run(rt.plan_store.create(plan, good))
    art = get_default_artifact_store(cfg).put(
        "srv payload",
        owner_key=good.principal_key,
        tenant=good.tenant,
        target_graph={"graph": "hugegraph"},
        kind="preview",
    )

    assert (
        json.loads(asyncio.run(resources.read_plan_resource(plan.plan_id, runtime=rt, actor=good)))["plan_id"]
        == plan.plan_id
    )
    assert (
        json.loads(asyncio.run(resources.read_artifact_manifest_resource(art.artifact_id, runtime=rt, actor=good)))[
            "manifest"
        ]["artifact_id"]
        == art.artifact_id
    )
    for denied in (wrong_tenant, missing_scope):
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(resources.read_plan_resource(plan.plan_id, runtime=rt, actor=denied))
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(resources.read_artifact_manifest_resource(art.artifact_id, runtime=rt, actor=denied))
        with pytest.raises(ActorAuthorizationError):
            asyncio.run(resources.read_artifact_part_resource(art.artifact_id, 0, runtime=rt, actor=denied))


def test_route_level_readonly_blocks_writes_and_keeps_preview_consistent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "false")
    monkeypatch.setenv(
        "HUGEGRAPH_MCP_GRAPH_ROUTES",
        json.dumps(
            [
                {
                    "alias": "default",
                    "graph_name": "hugegraph",
                    "graphspace": "DEFAULT",
                    "graph_url": "http://127.0.0.1:8080",
                    "readonly": True,
                }
            ]
        ),
    )
    empty_schema = {
        "schema": {"propertykeys": [], "vertexlabels": [], "edgelabels": [], "indexlabels": []},
        "simple_schema": {},
        "readonly": True,
    }
    monkeypatch.setattr("hugegraph_mcp.tools.manage_schema.schema_tools.get_live_schema", lambda: empty_schema)

    store = SQLitePlanStore(tmp_path)
    store.save_plan(_sample_plan("wp_route_ro"))

    confirm_res = server.confirm_write_tool("wp_route_ro")
    cancel_res = server.cancel_write_plan_tool("wp_route_ro")
    assert confirm_res["ok"] is False and confirm_res["error"]["type"] == "READONLY_VIOLATION"
    assert cancel_res["ok"] is False and cancel_res["error"]["type"] == "READONLY_VIOLATION"
    assert store.get_plan("wp_route_ro").status is PlanStatus.ISSUED  # type: ignore[union-attr]

    op = [{"type": "create_property_key", "name": "age", "data_type": "INT"}]
    prep_res = server.prepare_write_tool(kind="schema", mode="dry_run", operations=op)
    assert prep_res["ok"] is True
    assert prep_res["data"]["readonly_preview_only"] is True
    assert prep_res["data"]["confirmable"] is False
    assert "plan_id" not in prep_res["data"]


# ========== 7. Reject MCP / SSE path collisions with unauthenticated health probes ==========


@pytest.mark.parametrize(
    "bad_path",
    [
        "/healthz",
        "/readyz",
        "healthz",
        "readyz",
        "/healthz/",
        "/readyz/",
        "/HEALTHZ",
        "/ReadyZ/",
        "//healthz",
        "/healthz/mcp",
        "/readyz/sub",
        "/{x}",
        "/{x:path}",
        "/foo/../healthz",
        "/./healthz",
        "/healthz?x=1",
        "/healthz#frag",
        "/%68ealthz",
        r"/\healthz",
        "/mcp with space",
    ],
)
def test_http_path_rejects_probe_collisions_and_route_templates(
    bad_path: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError):
        MCPConfig.from_env({"HUGEGRAPH_MCP_HTTP_PATH": bad_path, "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path)})
    with pytest.raises(ValueError):
        MCPConfig(http_path=bad_path, state_dir=tmp_path)


def test_http_path_accepts_valid_non_colliding_paths(tmp_path: Path) -> None:
    assert (
        MCPConfig.from_env({"HUGEGRAPH_MCP_HTTP_PATH": "", "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path)}).http_path
        == "/mcp"
    )
    assert (
        MCPConfig.from_env({"HUGEGRAPH_MCP_HTTP_PATH": "mcp-v2", "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path)}).http_path
        == "/mcp-v2"
    )
    assert (
        MCPConfig.from_env(
            {"HUGEGRAPH_MCP_HTTP_PATH": "/api/v1/mcp", "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path)}
        ).http_path
        == "/api/v1/mcp"
    )
    # Segment prefix boundary must not falsely block unrelated paths
    assert (
        MCPConfig.from_env(
            {"HUGEGRAPH_MCP_HTTP_PATH": "/healthz-mcp", "HUGEGRAPH_MCP_STATE_DIR": str(tmp_path)}
        ).http_path
        == "/healthz-mcp"
    )


def test_probe_paths_only_exempt_get_and_head_and_respect_root_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    monkeypatch.setenv("HUGEGRAPH_MCP_BEARER_SECRET", "probe-secret")
    cfg = MCPConfig(state_dir=tmp_path, transport="streamable-http", readonly=True, http_path="/mcp")
    app = server.create_http_app(cfg, require_auth=True)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.head("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.head("/readyz").status_code == 200

        # Non-GET/HEAD requests on probe paths MUST NOT bypass Bearer auth (401, not 405).
        assert client.post("/healthz").status_code == 401
        assert client.delete("/healthz").status_code == 401
        assert client.put("/healthz").status_code == 401
        assert client.post("/readyz").status_code == 401
        assert client.delete("/readyz").status_code == 401
        assert client.get("/healthz/").status_code == 401

    # Mounted under root_path="/api": GET /api/healthz succeeds, POST /api/healthz -> 401.
    mounted_api = Starlette(routes=[Mount("/api", app=app)])
    with TestClient(mounted_api) as client:
        assert client.get("/api/healthz").status_code == 200
        assert client.post("/api/healthz").status_code == 401

    # Mounted under root_path="/healthz": GET/POST /healthz/ resolves to app-relative "/" -> MUST NOT bypass auth!
    root_cfg = MCPConfig(state_dir=tmp_path / "root", transport="streamable-http", readonly=True, http_path="/")
    root_app = server.create_http_app(root_cfg, require_auth=True)
    mounted_probe = Starlette(routes=[Mount("/healthz", app=root_app)])
    with TestClient(mounted_probe, follow_redirects=False) as client:
        assert client.get("/healthz/").status_code == 401
        assert client.post("/healthz/").status_code == 401
        assert client.get("/healthz/healthz").status_code == 200
        assert client.post("/healthz/healthz").status_code == 401


def test_probe_path_binds_anonymous_probe_actor_not_local_stdio() -> None:
    from starlette.responses import JSONResponse
    from starlette.testclient import TestClient

    from hugegraph_mcp.auth_middleware import ActorContextMiddleware
    from hugegraph_mcp.runtime import get_current_actor

    observed: list[tuple[str, bool, frozenset[str]]] = []

    async def _inner(scope, receive, send):
        actor = get_current_actor()
        observed.append((actor.issuer, actor.is_anonymous, actor.scopes))
        resp = JSONResponse({"status": "ok"})
        await resp(scope, receive, send)

    mw = ActorContextMiddleware(_inner, require_auth=True, verifier=None)
    client = TestClient(mw)
    assert client.get("/healthz").status_code == 200
    assert client.post("/healthz").status_code == 401

    assert observed == [("probe", True, frozenset())]


@pytest.mark.parametrize(
    "bad_msg_path",
    ["/", "/healthz", "/healthz/", "/readyz", "/readyz/", "/healthz/msg", "/{x}", "/sse", "/sse/"],
)
def test_sse_rejects_overlapping_or_probe_colliding_message_path(
    bad_msg_path: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import fastmcp

    monkeypatch.setattr(fastmcp.settings, "message_path", bad_msg_path)
    cfg = MCPConfig(state_dir=tmp_path, transport="sse", http_path="/sse", readonly=True)
    with pytest.raises(ValueError):
        server.create_http_app(cfg, require_auth=True)


@pytest.mark.parametrize("bad_sse_path", ["/messages", "/messages/", "/messages/sub"])
def test_sse_rejects_http_path_overlapping_default_message_path(
    bad_sse_path: str,
    tmp_path: Path,
) -> None:
    cfg = MCPConfig(state_dir=tmp_path, transport="sse", http_path=bad_sse_path, readonly=True)
    with pytest.raises(ValueError):
        server.create_http_app(cfg, require_auth=True)
