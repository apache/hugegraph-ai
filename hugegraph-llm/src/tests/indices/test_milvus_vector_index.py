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
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.contract

MODULE_NAME = "hugegraph_llm.indices.vector_index.milvus_vector_store"


@pytest.fixture
def milvus_vector_store(monkeypatch):
    """Load the optional adapter without installing the pymilvus dependency."""
    pymilvus = ModuleType("pymilvus")
    pymilvus.Collection = Mock
    pymilvus.CollectionSchema = Mock
    pymilvus.DataType = SimpleNamespace(INT64="INT64", FLOAT_VECTOR="FLOAT_VECTOR", VARCHAR="VARCHAR")
    pymilvus.FieldSchema = Mock
    pymilvus.connections = SimpleNamespace(connect=Mock())
    pymilvus.utility = SimpleNamespace(has_collection=Mock(return_value=True), drop_collection=Mock())

    monkeypatch.setitem(sys.modules, "pymilvus", pymilvus)
    previous = sys.modules.pop(MODULE_NAME, None)
    try:
        yield importlib.import_module(MODULE_NAME)
    finally:
        sys.modules.pop(MODULE_NAME, None)
        if previous is not None:
            sys.modules[MODULE_NAME] = previous


def test_remove_escapes_quotes_backslashes_and_handles_dict_props(milvus_vector_store):
    collection = Mock()
    collection.delete.return_value = SimpleNamespace(delete_count=1)

    index = milvus_vector_store.MilvusVectorIndex.__new__(milvus_vector_store.MilvusVectorIndex)
    index.collection = collection

    removed = index.remove(['say "hi"', r"a\b", {"name": "Alice"}])

    assert removed == 3
    exprs = [call.args[0] for call in collection.delete.call_args_list]
    assert exprs == [
        f"property == {json.dumps('say "hi"', ensure_ascii=False)}",
        f"property == {json.dumps(r'a\b', ensure_ascii=False)}",
        f"property == {json.dumps(json.dumps({'name': 'Alice'}), ensure_ascii=False)}",
    ]
    collection.flush.assert_called_once()
    collection.release.assert_called_once()


def test_get_all_properties_parses_json_serialized_values(milvus_vector_store):
    collection = Mock()
    collection.num_entities = 3
    collection.query.return_value = [
        {"property": "plain text"},
        {"property": '{"name": "Alice"}'},
        {"property": '["tag1", "tag2"]'},
    ]

    index = milvus_vector_store.MilvusVectorIndex.__new__(milvus_vector_store.MilvusVectorIndex)
    index.collection = collection

    props = index.get_all_properties()

    assert props == ["plain text", {"name": "Alice"}, ["tag1", "tag2"]]
    collection.load.assert_called_once()
    collection.release.assert_called_once()
