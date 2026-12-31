# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from types import SimpleNamespace
from unittest.mock import Mock

from hugegraph_llm.config import huge_settings
from hugegraph_llm.nodes.hugegraph_node import graph_query_node as module


def _make_node() -> SimpleNamespace:
    node = SimpleNamespace(
        _client=Mock(),
        _max_deep=2,
        _max_items=10,
        _prop_to_match=None,
        _num_gremlin_generate_example=1,
        gremlin_prompt="",
        operator_list=Mock(),
    )
    node.operator_list.gremlin_generate_synthesize.return_value.run.return_value = {"result": "g.V().drop()"}
    node._format_graph_from_vertex = lambda query_result: module.GraphQueryNode._format_graph_from_vertex(
        node, query_result
    )
    node._format_graph_query_result = lambda query_paths: module.GraphQueryNode._format_graph_query_result(
        node, query_paths
    )
    return node


def test_generated_write_gremlin_is_rejected_before_execution(monkeypatch):
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", True)
    node = _make_node()

    result = module.GraphQueryNode._gremlin_generate_query(
        node,
        {"query": "delete everything", "simple_schema": ""},
    )

    assert result["graph_result"] == []
    assert result["graph_result_flag"] == -1
    node._client.gremlin().exec.assert_not_called()


def test_rejected_query_falls_back_with_escaped_vertex_id(monkeypatch):
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", True)
    node = _make_node()
    node.init_client = lambda context: None
    node._gremlin_generate_query = lambda context: module.GraphQueryNode._gremlin_generate_query(node, context)
    node._subgraph_query = lambda context: module.GraphQueryNode._subgraph_query(node, context)
    node._extract_labels_from_schema = lambda: (["person"], ["knows"])

    executed = []

    def exec_gremlin(*, gremlin):
        executed.append(gremlin)
        return {"data": []}

    node._client.gremlin.return_value.exec.side_effect = exec_gremlin

    context = module.GraphQueryNode.operator_schedule(
        node,
        {"query": "delete", "simple_schema": "", "match_vids": ["a'b"]},
    )

    assert context["graph_result"] == []
    assert executed[0] == "g.V(['a\\'b']).limit(8).as('subj').toList()"
    assert executed[1].startswith("g.V('a\\'b')")
    assert "g.V().drop()" not in executed


def test_property_fallback_escapes_keywords_and_property(monkeypatch):
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", True)
    node = _make_node()
    node._prop_to_match = "na'me"
    node._extract_labels_from_schema = lambda: (["person"], ["knows"])

    executed = []

    def exec_gremlin(*, gremlin):
        executed.append(gremlin)
        return {"data": []}

    node._client.gremlin.return_value.exec.side_effect = exec_gremlin

    module.GraphQueryNode._subgraph_query(
        node,
        {"query": "find", "keywords": ["a'b"]},
    )

    assert len(executed) == 1
    assert executed[0].startswith("g.V().has('na\\'me', within('a\\'b'))")


def test_fallback_escapes_schema_edge_labels():
    node = _make_node()
    node._prop_to_match = None
    node._extract_labels_from_schema = lambda: (["person"], ["k'nows"])
    executed = []

    def exec_gremlin(*, gremlin):
        executed.append(gremlin)
        return {"data": []}

    node._client.gremlin.return_value.exec.side_effect = exec_gremlin

    module.GraphQueryNode._subgraph_query(node, {"match_vids": ["1"]})

    assert executed
    assert "bothE('k\\'nows')" in executed[1]
