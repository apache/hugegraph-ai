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

"""Read-only context over the FastMCP client/server protocol."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ResourceError
from mcp.shared.exceptions import MCPError

from hugegraph_mcp import server
from hugegraph_mcp.resources import FIRST_PAGE, SCHEMA_URI, SUMMARY_URI, _catalog, _definition, _snapshot
from hugegraph_mcp.tools import inspect_schema


@pytest.fixture
def core_app(monkeypatch):
    monkeypatch.setattr(server, "ACTIVE_TOOLSET", "core")
    app = FastMCP("core")
    server._register_read_context(app)
    return app


@pytest.fixture
def manager(monkeypatch):
    backend = Mock()
    backend.get_schema.return_value = {
        "vertexlabels": [{"name": "person"}],
        "edgelabels": [{"name": "knows", "source_label": "person", "target_label": "person"}],
        "propertykeys": [],
        "indexlabels": [],
    }
    monkeypatch.setattr(inspect_schema, "_schema_manager", lambda cfg: nullcontext(backend))
    monkeypatch.setenv("HUGEGRAPH_GRAPH", "people")
    monkeypatch.setenv("HUGEGRAPH_GRAPHSPACE", "team")
    return backend


def test_schema_tool_points_to_registered_read_resources(manager):
    async def check():
        async with Client(server.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            description = tools["inspect_schema_tool"].description
            assert SUMMARY_URI in description
            assert SCHEMA_URI + "/edge_label/page/0" in description
            assert SCHEMA_URI + "/{kind}/name/{name}" in description

    asyncio.run(check())
    manager.get_schema.assert_not_called()


def test_live_resources_share_schema_and_do_not_cache(manager, core_app):
    async def check():
        async with Client(core_app) as client:
            listed = await client.list_resources()
            assert {str(r.uri) for r in listed} == {SCHEMA_URI, SUMMARY_URI}
            assert all(r.mime_type == "application/json" for r in listed)
            manager.get_schema.assert_not_called()
            schema = json.loads((await client.read_resource(SCHEMA_URI))[0].text)
            assert schema["graphspace"] == "team"
            assert schema["graph"] == "people"
            tool = server.inspect_schema_tool(include_relations=False)
            assert schema["schema"] == tool["data"]["summary"]
            manager.get_schema.return_value["vertexlabels"].append({"name": "organization"})
            summary = json.loads((await client.read_resource(SUMMARY_URI))[0].text)
            assert summary["counts"] == {
                "vertex_label_count": 2,
                "edge_label_count": 1,
                "property_key_count": 0,
                "index_label_count": 0,
            }
            assert set(summary) == {"graphspace", "graph", "counts"}
            manager.get_relations.assert_not_called()

    asyncio.run(check())


def test_resource_limits_and_fallback(manager, monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "1")
    with pytest.raises(ResourceError, match="item limit"):
        _snapshot(counts_only=False)
    monkeypatch.setenv("HUGEGRAPH_GRAPH", "图")
    size = len(_snapshot(counts_only=True).encode("utf-8"))
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_BYTES", str(size))
    assert json.loads(_snapshot(counts_only=True))["graph"] == "图"
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_BYTES", str(size - 1))
    with pytest.raises(ResourceError, match="byte limit"):
        _snapshot(counts_only=True)


def test_schema_failure_is_not_an_empty_graph(manager):
    manager.get_schema.side_effect = RuntimeError("backend detail")
    with pytest.raises(ResourceError) as error:
        _snapshot(counts_only=True)
    assert "backend detail" not in str(error.value)


def test_prompts_are_local_and_read_only(manager, core_app):
    async def check():
        async with Client(core_app) as client:
            assert {p.name for p in await client.list_prompts()} == {"explore_graph", "plan_graph_query"}
            explore = await client.get_prompt("explore_graph")
            assert SUMMARY_URI in explore.messages[0].content.text
            assert FIRST_PAGE in explore.messages[0].content.text
            assert "next_uri" in explore.messages[0].content.text
            question = "Who knows Alice?"
            plan = await client.get_prompt("plan_graph_query", {"question": question})
            text = plan.messages[0].content.text
            assert question in text and SCHEMA_URI in text and "query_graph_data_tool" in text
            assert "get_by_id" in text
            for invalid in ("  ", "x" * 2001):
                with pytest.raises(MCPError, match="2000"):
                    await client.get_prompt("plan_graph_query", {"question": invalid})
        manager.get_schema.assert_not_called()

    asyncio.run(check())


def test_resource_uses_one_configuration_snapshot(monkeypatch):
    from hugegraph_mcp.config import MCPConfig

    first = MCPConfig(graph="first")
    read_config = Mock(side_effect=[first, MCPConfig(graph="second")])
    monkeypatch.setattr(MCPConfig, "from_env", read_config)
    backend = Mock()
    backend.get_schema.return_value = {"vertexlabels": [{"name": "person"}]}
    manager = Mock(return_value=nullcontext(backend))
    monkeypatch.setattr(inspect_schema, "_schema_manager", manager)
    assert json.loads(_snapshot(counts_only=False))["graph"] == "first"
    manager.assert_called_once_with(first)
    read_config.assert_called_once()


def test_resource_rejects_invalid_json(manager):
    manager.get_schema.return_value["vertexlabels"][0]["extra"] = float("nan")
    with pytest.raises(ResourceError, match="encode"):
        _snapshot(counts_only=False)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"schema": None},
        {"schema": []},
        {"error": "unavailable"},
        {"vertexlabels": "unavailable"},
        {"edgelabels": None},
        {"vertexlabels": [None]},
        {"propertykeys": [{}]},
        {"indexlabels": [{"name": ""}]},
        {"propertykeys": [], "indexlabels": "unavailable"},
        {"propertykeys": {}},
        {"schema": {"indexlabels": 42}},
    ],
)
def test_invalid_schema_is_not_reported_as_empty(manager, raw):
    manager.get_schema.return_value = raw
    for counts_only in (True, False):
        with pytest.raises(ResourceError, match="Cannot read"):
            _snapshot(counts_only=counts_only)
    assert server.inspect_schema_tool()["ok"] is False
    manager.get_relations.assert_not_called()


@pytest.mark.parametrize("wrapped", [True, False])
def test_valid_empty_schema(manager, wrapped):
    empty = {key: [] for key in ("propertykeys", "vertexlabels", "edgelabels", "indexlabels")}
    manager.get_schema.return_value = {"schema": empty} if wrapped else empty
    counts = json.loads(_snapshot(counts_only=True))["counts"]
    assert len(counts) == 4 and set(counts.values()) == {0}
    assert (
        json.loads(_snapshot(counts_only=False))["schema"]
        == server.inspect_schema_tool(include_relations=False)["data"]["summary"]
    )


def test_summary_and_oversized_schema_skip_normalization(manager, monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "100")
    labels = [{"name": f"label{i}"} for i in range(101)]
    manager.get_schema.return_value = {"vertexlabels": labels}
    normalize = Mock(wraps=inspect_schema._normalize_vertex_label)
    monkeypatch.setattr(inspect_schema, "_normalize_vertex_label", normalize)
    assert json.loads(_snapshot(counts_only=True))["counts"]["vertex_label_count"] == 101
    with pytest.raises(ResourceError, match="item limit"):
        _snapshot(counts_only=False)
    normalize.assert_not_called()
    labels.pop()
    assert len(json.loads(_snapshot(counts_only=False))["schema"]["vertex_labels"]) == 100
    assert normalize.call_count == 100


def test_discover_and_read_large_schema(manager, core_app, monkeypatch):
    names = ["person", "路径 / 100% ?#", "literal%2F"] + [f"item{i:03}" for i in range(100)]
    manager.get_schema.return_value["vertexlabels"] = [{"name": n} for n in reversed(names)]
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "100")
    normalize = Mock(wraps=inspect_schema._normalize_vertex_label)
    monkeypatch.setattr(inspect_schema, "_normalize_vertex_label", normalize)

    async def check():
        async with Client(core_app) as client:
            assert len(await client.list_resource_templates()) == 2
            manager.get_schema.assert_not_called()
            with pytest.raises(MCPError, match=FIRST_PAGE):
                await client.read_resource(SCHEMA_URI)
            uri = FIRST_PAGE
            found = {}
            visited = set()
            while uri:
                assert uri not in visited
                visited.add(uri)
                page = json.loads((await client.read_resource(uri))[0].text)
                assert page["total"] == len(names)
                assert 0 < len(page["items"]) <= 20
                for item in page["items"]:
                    assert item["name"] not in found
                    found[item["name"]] = item["uri"]
                uri = page["next_uri"]
            assert list(found) == sorted(names)
            normalize.assert_not_called()
            for name in names[:3]:
                result = json.loads((await client.read_resource(found[name]))[0].text)
                assert result["definition"]["name"] == name
                assert "summary" not in result
            assert normalize.call_count == 3
            with pytest.raises(MCPError, match=FIRST_PAGE):
                await client.read_resource(SCHEMA_URI + "/vertex_label/name/missing")

    asyncio.run(check())


@pytest.mark.parametrize(
    "kind, name",
    [("vertex_label", "person"), ("edge_label", "knows"), ("property_key", "name"), ("index_label", "byName")],
)
def test_catalog_matches_tool(manager, kind, name):
    manager.get_schema.return_value["propertykeys"] = [{"name": "name"}]
    manager.get_schema.return_value["indexlabels"] = [{"name": "byName", "fields": ["name"]}]
    page = json.loads(_catalog(kind, "0"))
    assert page["next_uri"] is None and page["total"] == 1
    item = page["items"][0]
    assert item["name"] == name
    if kind == "edge_label":
        assert item["source_label"] == item["target_label"] == "person"
    detail = json.loads(_definition(kind, name))
    tool = server.inspect_schema_tool(filter_kind=kind, filter_name=name, include_relations=False)
    assert detail["definition"] == tool["data"]["filtered"]


@pytest.mark.parametrize("item", ["person", SimpleNamespace(name="person")])
def test_named_entries_agree_across_views(manager, item):
    manager.get_schema.return_value["vertexlabels"] = [item]
    assert json.loads(_catalog("vertex_label", "0"))["items"][0]["name"] == "person"
    tool = server.inspect_schema_tool(filter_kind="vertex_label", filter_name="person", include_relations=False)
    assert tool["data"]["filtered"]["name"] == "person"
    assert tool["data"]["filtered"] == json.loads(_definition("vertex_label", "person"))["definition"]


def test_catalog_falls_back_for_names_that_cannot_be_uri_segments(manager, core_app):
    names = [".", "..", "/", "//", "../x", "a:b"]
    manager.get_schema.return_value["vertexlabels"] = [{"name": name} for name in names]

    async def check():
        async with Client(core_app) as client:
            page = json.loads((await client.read_resource(FIRST_PAGE))[0].text)
            assert [item["name"] for item in page["items"]] == sorted(names)
            for item in page["items"]:
                assert item["uri"] is None
                result = server.inspect_schema_tool(
                    filter_kind=page["kind"], filter_name=item["name"], include_relations=False
                )
                assert result["data"]["filtered"]["name"] == item["name"]

    asyncio.run(check())


def test_catalog_limits_and_empty_page(manager, monkeypatch):
    assert json.loads(_catalog("index_label", "0"))["items"] == []
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "3")
    manager.get_schema.return_value["vertexlabels"] = [{"name": f"person{i}"} for i in range(4)]
    page = json.loads(_catalog("vertex_label", "0"))
    assert len(page["items"]) == 3 and page["next_uri"].endswith("/3")
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_BYTES", "280")
    text = _catalog("vertex_label", "0")
    assert len(text.encode()) <= 280 and json.loads(text)["next_uri"].endswith("/1")
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_BYTES", "5")
    with pytest.raises(ResourceError, match="byte limit"):
        _catalog("vertex_label", "0")
    with pytest.raises(ResourceError, match="byte limit"):
        _definition("vertex_label", "person0")


def test_bad_catalog_requests(manager):
    for offset in ["-1", "1.5", "x", "1" * 20]:
        with pytest.raises(ResourceError):
            _catalog("vertex_label", offset)
    with pytest.raises(ResourceError):
        _definition("invalid", "person")
    manager.get_schema.assert_not_called()
    with pytest.raises(ResourceError, match=FIRST_PAGE):
        _catalog("vertex_label", "2")


def test_oversized_property_only_schema_links_to_nonempty_catalog(manager, monkeypatch):
    manager.get_schema.return_value = {"propertykeys": [{"name": "one"}, {"name": "two"}]}
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "1")
    with pytest.raises(ResourceError, match=SCHEMA_URI + "/property_key/page/0"):
        _snapshot(counts_only=False)
    assert json.loads(_catalog("property_key", "0"))["items"][0]["name"] == "one"


def test_mixed_schema_aliases_are_consistent(manager):
    raw = {"propertykeys": [], "vertexLabels": ["person"], "edge_labels": ["knows"], "indexLabels": ["by_name"]}
    manager.get_schema.return_value = {"schema": raw}
    data = server.inspect_schema_tool(include_raw_schema=True, include_relations=False)["data"]
    assert data["raw_schema"] == raw
    counts = json.loads(_snapshot(counts_only=True))["counts"]
    for kind, name in (("vertex_label", "person"), ("edge_label", "knows"), ("index_label", "by_name")):
        assert counts[kind + "_count"] == 1
        assert data["summary"][kind + "s"][0]["name"] == name
        assert json.loads(_catalog(kind, "0"))["items"][0]["name"] == name
        assert json.loads(_definition(kind, name))["definition"]["name"] == name


def test_conflicting_schema_aliases_fail_closed(manager):
    manager.get_schema.return_value = {"vertexlabels": [], "vertexLabels": ["person"]}
    with pytest.raises(ResourceError):
        _snapshot(counts_only=True)


def test_tool_fallback_matches_exact_name_before_trimming(manager):
    manager.get_schema.return_value = {"vertexlabels": ["a:b", "a:b "]}
    item = json.loads(_catalog("vertex_label", "0"))["items"][1]
    assert item["uri"] is None
    for query, expected in [(item["name"], "a:b "), (" a:b", "a:b")]:
        result = server.inspect_schema_tool(filter_kind="vertex_label", filter_name=query, include_relations=False)
        assert result["data"]["filtered"]["name"] == expected


@pytest.mark.parametrize(
    "edge",
    [
        SimpleNamespace(name="hosts", source_label="lab", target_label="project"),
        SimpleNamespace(name="hosts", sourceLabel="lab", targetLabel="project"),
    ],
)
def test_object_edge_endpoints_match_across_views(manager, edge):
    manager.get_schema.return_value = {"edgelabels": [edge]}
    for item in (
        json.loads(_catalog("edge_label", "0"))["items"][0],
        json.loads(_definition("edge_label", "hosts"))["definition"],
        json.loads(_snapshot(counts_only=False))["schema"]["edge_labels"][0],
    ):
        assert (item["source_label"], item["target_label"]) == ("lab", "project")
