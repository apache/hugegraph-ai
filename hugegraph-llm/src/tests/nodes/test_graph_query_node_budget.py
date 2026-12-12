# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

from hugegraph_llm.nodes.hugegraph_node.graph_query_node import GraphQueryNode


class FakeGremlin:
    def __init__(self):
        self.queries = []

    def exec(self, gremlin):
        self.queries.append(gremlin)
        if ".repeat(" not in gremlin:
            return {"data": []}
        return {"data": ["path-1", "path-2", "path-3", "path-4"]}


class FakeClient:
    def __init__(self):
        self.gremlin_api = FakeGremlin()

    def gremlin(self):
        return self.gremlin_api


def test_subgraph_query_bounds_vids_and_paths():
    node = GraphQueryNode()
    client = FakeClient()
    node._client = client
    node._max_deep = 2
    node._max_items = 3
    node._max_recall_paths = 3
    node._prop_to_match = None
    node._extract_labels_from_schema = lambda: ([], [])
    node._format_graph_from_vertex = lambda query_result: {}
    captured = {}

    def format_result(query_paths):
        captured["paths"] = list(query_paths)
        return {}, [], {}

    node._format_graph_query_result = format_result

    context = {"match_vids": [f"v{i}" for i in range(10)]}
    result = node._subgraph_query(context)

    # Ten matched vids are cut to the item budget, and the per-vertex results
    # are trimmed so the total path count never exceeds it.
    assert len(client.gremlin_api.queries) == 2  # one vertex query + the first neighbor
    assert captured["paths"] == ["path-1", "path-2", "path-3"]
    assert result["graph_result"] == []
