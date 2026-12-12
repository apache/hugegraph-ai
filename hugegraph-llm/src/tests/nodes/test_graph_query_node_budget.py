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

import re

from hugegraph_llm.nodes.hugegraph_node.graph_query_node import GraphQueryNode


class FakeGremlin:
    def __init__(self, first_vid_paths=None):
        self.queries = []
        self.first_vid_paths = first_vid_paths

    def exec(self, gremlin):
        self.queries.append(gremlin)
        if ".repeat(" not in gremlin:
            return {"data": []}
        limit = int(re.findall(r"\.limit\((\d+)\)", gremlin)[-1])
        if self.first_vid_paths is not None:
            limit = min(limit, self.first_vid_paths)
            self.first_vid_paths = None
        return {"data": [f"path-{i}" for i in range(limit)]}


class FakeClient:
    def __init__(self, first_vid_paths=None):
        self.gremlin_api = FakeGremlin(first_vid_paths)

    def gremlin(self):
        return self.gremlin_api


def make_node(client, max_items, budget):
    node = GraphQueryNode()
    node._client = client
    node._max_deep = 2
    node._max_items = max_items
    node._max_recall_paths = budget
    node._prop_to_match = None
    node._extract_labels_from_schema = lambda: ([], [])
    node._format_graph_from_vertex = lambda query_result: {}
    captured = {}

    def format_result(query_paths):
        captured["paths"] = list(query_paths)
        return {}, [], {}

    node._format_graph_query_result = format_result
    return node, captured


def test_subgraph_query_bounds_vids_and_paths():
    client = FakeClient()
    node, captured = make_node(client, 3, 3)
    result = node._subgraph_query({"match_vids": [f"v{i}" for i in range(10)]})

    # Three paths total, one for each of the first three sorted vids.
    assert len(client.gremlin_api.queries) == 4  # one vertex query + three neighbors
    assert captured["paths"] == ["path-0", "path-0", "path-0"]
    assert result["graph_result"] == []


def test_unused_budget_goes_to_the_remaining_vids():
    client = FakeClient(first_vid_paths=2)
    node, captured = make_node(client, 30, 100)
    node._subgraph_query({"match_vids": ["v1", "v2", "v3", "v4"]})

    # First vid yields 2, then each remaining vid gets up to 30: 92 total.
    assert len(captured["paths"]) == 92
    limits = [int(re.findall(r"\.limit\((\d+)\)", q)[-1]) for q in client.gremlin_api.queries[1:]]
    assert limits == [25, 30, 30, 30]
