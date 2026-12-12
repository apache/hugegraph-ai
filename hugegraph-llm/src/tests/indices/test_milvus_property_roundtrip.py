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

"""Tests for MilvusVectorIndex type-preserving VID property serialization (Qodo #11)."""

from __future__ import annotations

import json
import sys
from types import ModuleType
from unittest.mock import MagicMock


def _load_milvus_cls(monkeypatch):
    fake_pymilvus = ModuleType("pymilvus")
    fake_pymilvus.Collection = MagicMock()
    fake_pymilvus.CollectionSchema = MagicMock()
    fake_pymilvus.DataType = MagicMock()
    fake_pymilvus.FieldSchema = MagicMock()
    fake_pymilvus.connections = MagicMock()
    fake_pymilvus.utility = MagicMock()
    monkeypatch.setitem(sys.modules, "pymilvus", fake_pymilvus)
    sys.modules.pop("hugegraph_llm.indices.vector_index.milvus_vector_store", None)
    from hugegraph_llm.indices.vector_index.milvus_vector_store import MilvusVectorIndex

    return MilvusVectorIndex


def test_milvus_property_roundtrip_preserves_numeric_and_json_like_string_ids(monkeypatch):
    milvus_cls = _load_milvus_cls(monkeypatch)
    idx = object.__new__(milvus_cls)

    samples = [
        123,
        "123",
        "007",
        '{"a": 1}',
        "[1, 2, 3]",
        "true",
        "null",
        "1:alice",
        {"label": "person", "id": "123"},
    ]
    for sample in samples:
        encoded = idx._deserialize_property(sample)
        decoded = idx._serialize_property(encoded)
        assert decoded == sample
        assert type(decoded) is type(sample)

    # Legacy unquoted plain string continues to decode cleanly.
    assert idx._serialize_property("1:legacy_plain_vid") == "1:legacy_plain_vid"


def test_milvus_remove_deletes_both_typed_and_legacy_unquoted_string_rows(monkeypatch):
    milvus_cls = _load_milvus_cls(monkeypatch)
    idx = object.__new__(milvus_cls)
    deleted_exprs: list[str] = []

    class _FakeCollection:
        def load(self):
            return None

        def release(self):
            return None

        def flush(self):
            return None

        def delete(self, expr: str):
            deleted_exprs.append(expr)
            res = MagicMock()
            res.delete_count = 1
            return res

    idx.collection = _FakeCollection()
    removed = idx.remove(["123", 456])
    assert removed == 3  # "123" checks typed '"123"' and legacy '123'; int 456 checks '456'
    assert f"property == {json.dumps(json.dumps('123'))}" in deleted_exprs
    assert f"property == {json.dumps('123')}" in deleted_exprs
    assert f"property == {json.dumps('456')}" in deleted_exprs
