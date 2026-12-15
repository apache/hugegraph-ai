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

from hugegraph_mcp.tools import traverse_graph


def test_traverse_snapshot_pagination_does_not_reinvoke_backend(monkeypatch):
    calls = []

    class _FakeTraverser:
        def k_neighbor(self, source_id, max_depth, **kwargs):
            calls.append((source_id, max_depth))
            return {"vertices": [f"v-{i}" for i in range(5)]}

    class _FakeClient:
        def traverser(self):
            return _FakeTraverser()

    monkeypatch.setattr(traverse_graph, "_build_client", lambda cfg: _FakeClient())

    page1 = traverse_graph.traverse_graph(operation="neighbors", source_id="v-0", max_depth=1, limit=10, page_size=2)
    assert page1["ok"] is True
    assert page1["data"]["vertices"] == ["v-0", "v-1"]
    assert page1["data"]["continuation_scope"] == "snapshot"
    assert page1["data"]["has_more"] is True

    page2 = traverse_graph.traverse_graph(
        operation="neighbors",
        source_id="v-0",
        max_depth=1,
        limit=10,
        page_size=2,
        cursor=page1["data"]["next_cursor"],
    )
    assert page2["ok"] is True
    assert page2["data"]["vertices"] == ["v-2", "v-3"]
    assert page2["data"]["has_more"] is True

    page3 = traverse_graph.traverse_graph(
        operation="neighbors",
        source_id="v-0",
        max_depth=1,
        limit=10,
        page_size=2,
        cursor=page2["data"]["next_cursor"],
    )
    assert page3["ok"] is True
    assert page3["data"]["vertices"] == ["v-4"]
    assert page3["data"]["has_more"] is False
    assert page3["data"]["capture_exhausted"] is True
    assert len(calls) == 1


def test_traversal_budget_accounts_for_cursor_metadata_and_public_wrapper(monkeypatch):
    from types import SimpleNamespace

    from hugegraph_mcp.config import MCPConfig
    from hugegraph_mcp.pagination import serialized_utf8_bytes
    from hugegraph_mcp.server import _align_public_tool_envelope

    cfg = MCPConfig(core_profile="lean", max_result_bytes=1024)
    ids = ["v" * 390, "b"]
    traverser = SimpleNamespace(k_neighbor=lambda *args, **kwargs: {"vertices": ids})
    monkeypatch.setattr(traverse_graph, "_build_client", lambda cfg: SimpleNamespace(traverser=lambda: traverser))
    monkeypatch.setattr(traverse_graph, "get_effective_config", lambda: cfg)
    args = {"operation": "neighbors", "source_id": "1:marko", "max_depth": 1, "limit": 2, "page_size": 1}
    result = traverse_graph.traverse_graph(**args)
    assert not result["ok"]
    assert result["error"]["details"]["reason_code"] == "SINGLE_ITEM_TOO_LARGE"

    ids[:] = ["界" * 90, "z" * 200]
    args["page_size"] = 2
    page = traverse_graph.traverse_graph(**args)
    assert page["ok"] and page["data"]["truncated"]
    assert page["data"]["vertices"] == ids[:1]
    public = _align_public_tool_envelope(page, tool_name="traverse_graph_tool", duration_ms=0.123456789)
    assert serialized_utf8_bytes(public) <= 1024
    tail = traverse_graph.traverse_graph(**args, cursor=page["data"]["next_cursor"])
    assert tail["data"]["vertices"] == ids[1:]
    assert not tail["data"]["has_more"]
