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

import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest

pytestmark = pytest.mark.contract

MODULE_NAME = "hugegraph_llm.indices.vector_index.qdrant_vector_store"


@pytest.fixture
def qdrant_vector_store(monkeypatch):
    """Load the optional adapter without installing the Qdrant dependency."""
    qdrant_client = ModuleType("qdrant_client")
    qdrant_client.__path__ = []
    qdrant_client.QdrantClient = Mock
    qdrant_http = ModuleType("qdrant_client.http")
    qdrant_http.models = SimpleNamespace()
    qdrant_client.http = qdrant_http

    monkeypatch.setitem(sys.modules, "qdrant_client", qdrant_client)
    monkeypatch.setitem(sys.modules, "qdrant_client.http", qdrant_http)
    previous = sys.modules.pop(MODULE_NAME, None)
    try:
        yield importlib.import_module(MODULE_NAME)
    finally:
        sys.modules.pop(MODULE_NAME, None)
        if previous is not None:
            sys.modules[MODULE_NAME] = previous


def test_search_uses_qdrant_query_points_contract(qdrant_vector_store):
    client = Mock(spec_set=["query_points"])
    client.query_points.return_value = SimpleNamespace(
        points=[
            SimpleNamespace(score=0.95, payload={"property": "near"}),
            SimpleNamespace(score=0.05, payload={"property": "far"}),
            SimpleNamespace(score=0.99, payload=None),
        ]
    )
    index = qdrant_vector_store.QdrantVectorIndex.__new__(qdrant_vector_store.QdrantVectorIndex)
    index.client = client
    index.name = "hugegraph_llm_contract"

    assert index.search([0.1, 0.2], top_k=7, dis_threshold=0.9) == ["near"]
    client.query_points.assert_called_once_with(
        collection_name="hugegraph_llm_contract",
        query=[0.1, 0.2],
        limit=7,
    )


@pytest.fixture
def removal_index(qdrant_vector_store):
    models = qdrant_vector_store.models
    models.PointIdsList = models.Filter = models.FieldCondition = models.MatchValue = SimpleNamespace
    index = qdrant_vector_store.QdrantVectorIndex.__new__(qdrant_vector_store.QdrantVectorIndex)
    index.client = Mock(spec_set=["scroll", "delete"])
    index.name = "hugegraph_llm_contract"
    return index


def point(point_id, value):
    return SimpleNamespace(id=point_id, payload={"property": value})


def test_remove_matches_whole_structured_properties_once(removal_index):
    client = removal_index.client
    client.scroll.return_value = (
        [
            point(1, {"b": [2], "a": 1}),
            point(2, {"a": 1}),
            point(3, [1, 2]),
            point(4, [2, 1]),
            point(5, True),
            point(6, 1),
            SimpleNamespace(id=7, payload=None),
            SimpleNamespace(id=8, payload={}),
        ],
        None,
    )
    target = {"a": 1, "b": [2]}
    assert removal_index.remove([target, target, [1, 2], True, None]) == 3
    client.scroll.assert_called_once()
    assert client.scroll.call_args.kwargs.get("scroll_filter") is None
    client.delete.assert_called_once_with(
        collection_name=removal_index.name, points_selector=SimpleNamespace(points=[1, 3, 5]), wait=True
    )


def test_remove_follows_offsets_and_keeps_arrays_containing_the_scalar(removal_index):
    client = removal_index.client
    client.scroll.side_effect = [
        ([point(1, "x")], 0),
        ([point(2, ["x"])], "next"),
        ([point(3, "x")], None),
    ]
    assert removal_index.remove({"x"}) == 2
    assert [c.kwargs.get("offset") for c in client.scroll.call_args_list] == [None, 0, "next"]
    assert all(c.kwargs["scroll_filter"] is not None for c in client.scroll.call_args_list)
    assert client.delete.call_args_list == [
        call(collection_name=removal_index.name, points_selector=SimpleNamespace(points=[i]), wait=True) for i in (1, 3)
    ]


def test_remove_empty_input_does_not_scan(removal_index):
    assert removal_index.remove([]) == 0
    removal_index.client.scroll.assert_not_called()
    removal_index.client.delete.assert_not_called()
