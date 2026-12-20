#  Licensed to the Apache Software Foundation (ASF) under one or more
#  contributor license agreements.  See the NOTICE file distributed with
#  this work for additional information regarding copyright ownership.
#  The ASF licenses this file to You under the Apache License, Version 2.0
#  (the "License"); you may not use this file except in compliance with
#  the License.  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from unittest.mock import Mock

import pytest
from pyhugegraph.api.schema import SchemaManager

from hugegraph_llm.nodes.hugegraph_node.graph_query_node import GraphQueryNode


def _node(names):
    node = GraphQueryNode()
    node._max_items = 12
    node._max_deep = 2
    node._client = Mock()
    node._client.gremlin.return_value.exec.return_value = {"data": []}
    schema = SchemaManager(Mock())
    node._client.schema.return_value = schema
    edges = [
        {
            "id": i,
            "name": name,
            "source_label": "person",
            "target_label": "person",
            "frequency": "SINGLE",
            "sort_keys": [],
            "nullable_keys": [],
            "index_labels": [],
            "properties": [],
            "enable_label_index": True,
            "user_data": {},
        }
        for i, name in enumerate(names or [], 1)
    ]

    def schema_response(operation, **kwargs):
        if operation == "vertex_label.list":
            return {"vertexlabels": []}
        if operation == "edge_label.list":
            return {"edgelabels": edges} if names is not None else None
        raise AssertionError(operation)

    schema.request = Mock(side_effect=schema_response)
    return node


@pytest.mark.parametrize("match", [{"match_vids": ["1:alice"]}, {"prop_to_match": "name", "keywords": ["alice"]}])
def test_subgraph_preserves_edge_label_names(match):
    node = _node(["design, build", "knows"])
    node.operator_schedule({"query": "Who works with Alice?", **match})
    traversal = node._client.gremlin.return_value.exec.call_args.kwargs["gremlin"]
    assert "bothE('design, build','knows')" in traversal
    node._client.schema.return_value.request.assert_called_once()


def test_no_matches_skip_schema_and_traversal():
    node = _node(["knows"])
    context = {"match_vids": []}
    assert node._subgraph_query(context) == context
    node._client.schema.assert_not_called()
    node._client.gremlin.assert_not_called()


@pytest.mark.parametrize("names", [[], None])
def test_missing_edge_labels_keep_standalone_vertex(names):
    node = _node(names)
    endpoint = node._client.gremlin.return_value.exec
    endpoint.side_effect = [{"data": [{"id": "1:alice", "properties": {"name": "Alice"}}]}, {"data": []}]
    result = node.operator_schedule({"query": "Who is Alice?", "match_vids": ["1:alice"]})
    assert result["graph_result"] == ["1:alice{name: Alice}"]
    assert "bothE().limit(0)" in endpoint.call_args.kwargs["gremlin"]
