# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import pytest

from hugegraph_llm.config import huge_settings
from hugegraph_llm.indices import graph_index as graph_index_module
from hugegraph_llm.indices.graph_index import GraphIndex


class _FakeGremlin:
    def __init__(self):
        self.queries = []

    def exec(self, query):
        self.queries.append(query)
        return [{"id": 1}]


class _FakeClient:
    def __init__(self, **kwargs):
        self._gremlin = _FakeGremlin()

    def gremlin(self):
        return self._gremlin


def test_execute_gremlin_query_rejects_mutation(monkeypatch):
    monkeypatch.setattr(graph_index_module, "PyHugeClient", _FakeClient)
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", True)
    index = GraphIndex()

    with pytest.raises(ValueError, match="Refusing to execute non-read-only Gremlin"):
        index.execute_gremlin_query("g.V().drop()")

    assert index.client.gremlin().queries == []


def test_execute_gremlin_query_runs_read_only_query(monkeypatch):
    monkeypatch.setattr(graph_index_module, "PyHugeClient", _FakeClient)
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", True)
    index = GraphIndex()

    assert index.execute_gremlin_query("g.V().limit(1)") == [{"id": 1}]

    assert index.client.gremlin().queries == ["g.V().limit(1)"]


def test_execute_gremlin_query_allows_mutation_when_guard_disabled(monkeypatch):
    monkeypatch.setattr(graph_index_module, "PyHugeClient", _FakeClient)
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", False)
    index = GraphIndex()

    assert index.execute_gremlin_query("g.V().drop()") == [{"id": 1}]

    assert index.client.gremlin().queries == ["g.V().drop()"]
