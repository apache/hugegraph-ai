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

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.contract


def test_installed_milvus_client_constructs_adapter_schema():
    milvus = pytest.importorskip("pymilvus", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index.milvus_vector_store import MilvusVectorIndex

    schema = milvus.CollectionSchema(
        fields=[
            milvus.FieldSchema(name="id", dtype=milvus.DataType.INT64, is_primary=True),
            milvus.FieldSchema(name="embedding", dtype=milvus.DataType.FLOAT_VECTOR, dim=3),
        ]
    )
    assert schema.fields[1].params["dim"] == 3
    assert callable(MilvusVectorIndex.search)


def _fake_milvus(monkeypatch, store, collections, created):
    class FakeCollection:
        def __init__(self, name, schema=None, using=None):
            if schema is not None:
                collections[name] = next(f.params["dim"] for f in schema.fields if f.name == "embedding")
                created.append(name)
            elif name not in collections:
                raise RuntimeError(f"collection {name} does not exist and no schema given")
            self.name = name
            self.schema = SimpleNamespace(fields=[SimpleNamespace(name="embedding", params={"dim": collections[name]})])

        def create_index(self, **kwargs):
            pass

    monkeypatch.setattr(store, "Collection", FakeCollection)
    monkeypatch.setattr(store, "connections", SimpleNamespace(connect=lambda **kwargs: None))
    monkeypatch.setattr(
        store,
        "utility",
        SimpleNamespace(
            has_collection=lambda name, using=None: name in collections,
            drop_collection=lambda name, using=None: collections.pop(name),
        ),
    )


@pytest.mark.parametrize(("existing_dim", "expected_created"), [(768, ["hugegraph_llm_graph_vids"]), (1024, [])])
def test_milvus_index_recreates_collection_only_when_dimension_changes(monkeypatch, existing_dim, expected_created):
    pytest.importorskip("pymilvus", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index import milvus_vector_store as store

    collections = {"hugegraph_llm_graph_vids": existing_dim}
    created = []
    _fake_milvus(monkeypatch, store, collections, created)

    index = store.MilvusVectorIndex("graph_vids", "localhost", 19530, embed_dim=1024)

    assert created == expected_created
    assert collections == {"hugegraph_llm_graph_vids": 1024}
    assert index.collection.name == "hugegraph_llm_graph_vids"


def test_milvus_connection_takes_one_locked_snapshot(monkeypatch):
    """Endpoint and credentials must come from one refresh generation, not four reads."""
    pytest.importorskip("pymilvus", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index import milvus_vector_store as store

    snapshot = Mock(
        return_value=SimpleNamespace(
            milvus_host="snapshot-host",
            milvus_port=1234,
            milvus_user="snapshot-user",
            milvus_password="snapshot-pass",
        )
    )
    connect = Mock()
    monkeypatch.setattr(store, "snapshot_index_settings", snapshot)
    monkeypatch.setattr(store.connections, "connect", connect)
    monkeypatch.setattr(store.utility, "has_collection", lambda name, using=None: False)

    store.MilvusVectorIndex.exist()

    snapshot.assert_called_once_with()
    connect.assert_called_once_with(
        alias="hgllm_snapshot_host_1234_snapshot_user",
        host="snapshot-host",
        port=1234,
        user="snapshot-user",
        password="snapshot-pass",
    )


def test_milvus_uses_an_endpoint_specific_alias(monkeypatch):
    """A reloaded host/port must not collide with the open 'default' connection."""
    pytest.importorskip("pymilvus", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index import milvus_vector_store as store

    connects = []
    collection_aliases = []

    class FakeCollection:
        def __init__(self, name, schema=None, using=None):
            collection_aliases.append(using)
            self.schema = SimpleNamespace(fields=[SimpleNamespace(name="embedding", params={"dim": 1024})])

        def create_index(self, **kwargs):
            pass

    monkeypatch.setattr(store, "Collection", FakeCollection)
    monkeypatch.setattr(store.connections, "connect", lambda **kwargs: connects.append(kwargs))
    monkeypatch.setattr(store.utility, "has_collection", lambda name, using=None: True)

    first = store.MilvusVectorIndex("graph_vids", "host-a", 19530, embed_dim=1024)
    second = store.MilvusVectorIndex("graph_vids", "host-b", 19530, embed_dim=1024)

    assert first.alias != second.alias
    assert [c["alias"] for c in connects] == [first.alias, second.alias]
    # Each constructor opens the collection twice (schema check + handle), both under its alias.
    assert collection_aliases == [first.alias, first.alias, second.alias, second.alias]
    assert all(c["alias"].startswith("hgllm_") for c in connects)


def test_qdrant_connection_takes_one_locked_snapshot(monkeypatch):
    pytest.importorskip("qdrant_client", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index import qdrant_vector_store as store

    snapshot = Mock(
        return_value=SimpleNamespace(qdrant_host="snapshot-host", qdrant_port=1234, qdrant_api_key="snapshot-key")
    )
    client = Mock()
    client.get_collections.return_value = SimpleNamespace(collections=[])
    constructor = Mock(return_value=client)
    monkeypatch.setattr(store, "snapshot_index_settings", snapshot)
    monkeypatch.setattr(store, "QdrantClient", constructor)

    store.QdrantVectorIndex.exist()

    snapshot.assert_called_once_with()
    constructor.assert_called_once_with(host="snapshot-host", port=1234, api_key="snapshot-key")


def test_installed_qdrant_client_searches_real_local_storage(monkeypatch):
    qdrant = pytest.importorskip("qdrant_client", reason="Install the vectordb extra")
    from hugegraph_llm.indices.vector_index import qdrant_vector_store

    client = qdrant.QdrantClient(":memory:")
    monkeypatch.setattr(qdrant_vector_store, "QdrantClient", lambda **kwargs: client)
    try:
        index = qdrant_vector_store.QdrantVectorIndex("contract", "localhost", 6333, embed_dim=3)
        index.add([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], ["Alice", "Acme"])
        assert index.search([1.0, 0.0, 0.0], top_k=2, dis_threshold=0.2) == ["Alice"]
        assert index.remove(["Alice"]) == 1
        assert index.search([1.0, 0.0, 0.0], top_k=2, dis_threshold=0.2) == []
    finally:
        client.close()
