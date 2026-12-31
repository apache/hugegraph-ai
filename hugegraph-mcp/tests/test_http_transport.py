# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import json
from unittest.mock import MagicMock

import pytest
from fastmcp import Client
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from starlette.testclient import TestClient

from hugegraph_mcp import server

ISSUER = "https://issuer.example.org"
AUDIENCE = "https://mcp.example.org/mcp"


@pytest.fixture(scope="module")
def signing_key():
    return RSAKeyPair.generate()


@pytest.fixture
def application(monkeypatch, tmp_path, signing_key):
    monkeypatch.setattr(server, "ACTIVE_TOOLSET", "core")
    (tmp_path / "state").write_text("not a directory", encoding="ascii")
    public_key = tmp_path / "public.pem"
    public_key.write_text(signing_key.public_key, encoding="ascii")
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_PUBLIC_KEY_FILE", str(public_key))
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_ISSUER", ISSUER)
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_ADMIN_MODE", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "false")
    return server.create_http_server().http_app(path="/mcp", stateless_http=True, json_response=True)


def _client(application):
    return TestClient(
        application, base_url="http://127.0.0.1:8000", headers={"Accept": "application/json, text/event-stream"}
    )


@pytest.fixture
def client(application):
    with _client(application) as http:
        yield http


def _post(client, method, token=None, params=None):
    return client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"} if token else {},
        json={"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1},
    )


def test_http_initialize_and_list_read_tools(client, signing_key):
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
    response = _post(client, "initialize", token, params)
    assert response.status_code == 200
    assert "tools" in response.json()["result"]["capabilities"]

    response = _post(client, "tools/list", token)
    assert response.status_code == 200
    http_schemas = {tool["name"]: tool["inputSchema"] for tool in response.json()["result"]["tools"]}
    assert set(http_schemas) == {
        "inspect_graph_tool",
        "inspect_schema_tool",
        "query_graph_data_tool",
    }

    async def core_schemas():
        async with Client(server.mcp) as core:
            return {tool.name: tool.input_schema for tool in await core.list_tools()}

    schemas = asyncio.run(core_schemas())
    assert http_schemas == {name: schemas[name] for name in http_schemas}
    assert _post(client, "tools/list").status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": "https://other.example.org"},
        {"audience": "other"},
        {"scopes": []},
        {"expires_in_seconds": -60},
        {"additional_claims": {"exp": None}},
    ],
)
def test_http_rejects_invalid_claims(client, signing_key, overrides):
    claims = {"issuer": ISSUER, "audience": AUDIENCE, "scopes": ["hugegraph:read"], **overrides}
    token = signing_key.create_token(**claims)
    assert _post(client, "tools/list", token).status_code == 401


def test_http_vertex_read_without_plan_directory(client, signing_key, tmp_path, monkeypatch):
    from hugegraph_mcp.tools import query_graph_data

    class Graph:
        def get_vertex_by_id(self, vertex_id):
            return {"id": vertex_id, "label": "person"}

    owner = MagicMock()
    owner.__enter__.return_value.graph.return_value = Graph()
    monkeypatch.setattr(query_graph_data, "build_hugegraph_client", lambda *args, **kwargs: owner)
    state = tmp_path / "state"
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    arguments = {"target": "vertex", "operation": "get_by_id", "id": 42}
    response = _post(client, "tools/call", token, {"name": "query_graph_data_tool", "arguments": arguments})
    result = response.json()["result"]
    assert not result.get("isError")
    payload = json.loads(result["content"][0]["text"])
    assert payload["ok"]
    assert "mutate_graph_properties_tool" not in str(payload["next_actions"])
    assert payload["data"]["items"] == [{"id": 42, "label": "person"}]
    assert state.is_file()
    owner.__exit__.assert_called_once_with(None, None, None)


def test_http_schema_suggests_only_available_tools(client, signing_key, monkeypatch):
    from hugegraph_mcp.tools import inspect_schema

    owner = MagicMock()
    owner.__enter__.return_value.schema.return_value.get_schema.return_value = {"vertexlabels": []}
    monkeypatch.setattr(inspect_schema, "build_hugegraph_client", lambda *args, **kwargs: owner)
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    arguments = {"include_relations": False}
    response = _post(client, "tools/call", token, {"name": "inspect_schema_tool", "arguments": arguments})
    payload = json.loads(response.json()["result"]["content"][0]["text"])
    assert payload["ok"]
    assert "query_graph_data_tool" in str(payload["next_actions"])
    assert "apply_schema_tool" not in str(payload["next_actions"])


def test_http_inspect_graph_with_counts(client, signing_key, monkeypatch):
    from hugegraph_mcp import gremlin_tools, schema_tools

    schema = MagicMock()
    schema.__enter__.return_value.schema.return_value.get_schema.return_value = {"vertexlabels": []}
    monkeypatch.setattr(schema_tools, "_build_client", lambda: schema)
    counts = {"g.V().count()": 23, "g.E().count()": 41}
    readers = []

    def build_reader(*args, **kwargs):
        owner = MagicMock()
        owner.__enter__.return_value.gremlin.return_value.exec.side_effect = lambda query: {"data": [counts[query]]}
        readers.append(owner)
        return owner

    monkeypatch.setattr(gremlin_tools, "build_hugegraph_client", build_reader)
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    params = {"name": "inspect_graph_tool", "arguments": {"include_counts": True}}
    response = _post(client, "tools/call", token, params)
    payload = json.loads(response.json()["result"]["content"][0]["text"])
    assert payload["ok"]
    assert payload["data"]["vertex_count"] == 23
    assert payload["data"]["edge_count"] == 41
    schema.__exit__.assert_called_once_with(None, None, None)
    assert len(readers) == 2
    for reader in readers:
        reader.__exit__.assert_called_once_with(None, None, None)


def test_http_lifespan_restart(application, signing_key):
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    for _ in range(2):
        with _client(application) as http:
            response = _post(http, "tools/list", token)
            assert response.status_code == 200
            assert len(response.json()["result"]["tools"]) == 3


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("resources/list", {}),
        ("resources/templates/list", {}),
        ("resources/read", {"uri": "hugegraph://current/summary"}),
        ("resources/read", {"uri": "hugegraph://current/schema/vertex_label/page/0"}),
        ("resources/read", {"uri": "hugegraph://current/schema/vertex_label/name/person"}),
        ("prompts/list", {}),
        ("prompts/get", {"name": "explore_graph"}),
    ],
)
def test_http_read_context_requires_same_scope(client, signing_key, method, params):
    assert _post(client, method, params=params).status_code == 401
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=[])
    assert _post(client, method, token, params).status_code == 401


def test_http_read_context(client, signing_key, monkeypatch):
    from hugegraph_mcp.tools import inspect_schema

    owner = MagicMock()
    owner.__enter__.return_value.schema.return_value.get_schema.return_value = {"vertexlabels": [{"name": "person"}]}
    monkeypatch.setattr(inspect_schema, "build_hugegraph_client", lambda *args, **kwargs: owner)
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    prompt = _post(client, "prompts/get", token, {"name": "explore_graph"})
    assert "hugegraph://current/summary" in prompt.json()["result"]["messages"][0]["content"]["text"]
    owner.__enter__.assert_not_called()
    unknown = _post(client, "resources/read", token, {"uri": "hugegraph://other/summary"})
    assert "error" in unknown.json()
    owner.__enter__.assert_not_called()
    read = _post(client, "resources/read", token, {"uri": "hugegraph://current/summary"})
    assert json.loads(read.json()["result"]["contents"][0]["text"])["counts"]["vertex_label_count"] == 1
    owner.__exit__.assert_called_once()


def test_http_schema_discovery_and_lookup(client, signing_key, monkeypatch):
    from hugegraph_mcp.tools import inspect_schema

    owner = MagicMock()
    owner.__enter__.return_value.schema.return_value.get_schema.return_value = {"vertexlabels": [{"name": "person"}]}
    factory = MagicMock(return_value=owner)
    monkeypatch.setattr(inspect_schema, "build_hugegraph_client", factory)
    token = signing_key.create_token(issuer=ISSUER, audience=AUDIENCE, scopes=["hugegraph:read"])
    response = _post(client, "resources/templates/list", token)
    templates = response.json()["result"]["resourceTemplates"]
    assert {item["uriTemplate"] for item in templates if item["mimeType"] == "application/json"} >= {
        "hugegraph://current/schema/{kind}/page/{offset}",
        "hugegraph://current/schema/{kind}/name/{name}",
    }
    for suffix in ("page/0", "name/person"):
        invalid = _post(client, "resources/read", token, {"uri": f"hugegraph://current/schema/unknown/{suffix}"})
        assert "error" in invalid.json()
    factory.assert_not_called()

    def read(uri):
        response = _post(client, "resources/read", token, {"uri": uri})
        (content,) = response.json()["result"]["contents"]
        assert content["mimeType"] == "application/json"
        return json.loads(content["text"])

    page = read("hugegraph://current/schema/vertex_label/page/0")
    assert page["items"] == [{"name": "person", "uri": "hugegraph://current/schema/vertex_label/name/person"}]
    assert page["total"] == 1
    assert page["next_uri"] is None
    detail = read(page["items"][0]["uri"])
    assert detail["definition"]["name"] == "person"
