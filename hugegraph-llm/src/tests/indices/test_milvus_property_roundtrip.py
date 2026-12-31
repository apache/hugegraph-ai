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

"""Tests for MilvusVectorIndex type-preserving VID property serialization and deletion."""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_MILVUS_MODULE = "hugegraph_llm.indices.vector_index.milvus_vector_store"


def _has_pymilvus() -> bool:
    if "pymilvus" in sys.modules:
        return True
    try:
        return importlib.util.find_spec("pymilvus") is not None
    except (ImportError, ValueError):
        return False


@pytest.fixture
def milvus_vector_index_cls(monkeypatch):
    """Load MilvusVectorIndex without leaking stubbed pymilvus modules across tests."""
    if _has_pymilvus():
        yield importlib.import_module(_MILVUS_MODULE).MilvusVectorIndex
        return

    fake_pymilvus = ModuleType("pymilvus")
    fake_pymilvus.Collection = MagicMock()
    fake_pymilvus.CollectionSchema = MagicMock()
    fake_pymilvus.DataType = MagicMock()
    fake_pymilvus.FieldSchema = MagicMock()
    fake_pymilvus.connections = MagicMock()
    fake_pymilvus.utility = MagicMock()

    parent_pkg = importlib.import_module("hugegraph_llm.indices.vector_index")
    had_attr = hasattr(parent_pkg, "milvus_vector_store")
    previous_attr = getattr(parent_pkg, "milvus_vector_store", None)
    previous_mod = sys.modules.pop(_MILVUS_MODULE, None)
    monkeypatch.setitem(sys.modules, "pymilvus", fake_pymilvus)
    try:
        yield importlib.import_module(_MILVUS_MODULE).MilvusVectorIndex
    finally:
        sys.modules.pop(_MILVUS_MODULE, None)
        if previous_mod is not None:
            sys.modules[_MILVUS_MODULE] = previous_mod
        if had_attr:
            setattr(parent_pkg, "milvus_vector_store", previous_attr)
        elif hasattr(parent_pkg, "milvus_vector_store"):
            delattr(parent_pkg, "milvus_vector_store")


def test_milvus_property_roundtrip_preserves_numeric_and_json_like_string_ids(milvus_vector_index_cls):
    idx = object.__new__(milvus_vector_index_cls)

    samples = [
        123,
        "123",
        "007",
        '{"a": 1}',
        "[1, 2, 3]",
        "true",
        "null",
        "1:alice",
        "__hg_typed_v1__:123",
        {"label": "person", "id": "123"},
    ]
    for sample in samples:
        encoded = idx._deserialize_property(sample)
        decoded = idx._serialize_property(encoded)
        assert decoded == sample
        assert type(decoded) is type(sample)

    # Legacy unquoted plain string continues to decode cleanly.
    assert idx._serialize_property("1:legacy_plain_vid") == "1:legacy_plain_vid"


def test_milvus_remove_string_id_preserves_distinct_numeric_id_and_handles_legacy_rows(milvus_vector_index_cls):
    idx = object.__new__(milvus_vector_index_cls)
    rows: list[dict[str, object]] = []

    class _FakeCollection:
        @property
        def num_entities(self) -> int:
            return len(rows)

        def insert(self, entities: list[dict[str, object]]):
            rows.extend(entities)

        def load(self):
            return None

        def release(self):
            return None

        def flush(self):
            return None

        def query(self, expr: str, output_fields: list[str]):
            assert expr == 'property != ""'
            assert output_fields == ["property"]
            return [{"property": r["property"]} for r in rows]

        def delete(self, expr: str):
            prefix = "property == "
            assert expr.startswith(prefix)
            target = json.loads(expr[len(prefix) :])
            before = len(rows)
            rows[:] = [r for r in rows if r["property"] != target]
            res = MagicMock()
            res.delete_count = before - len(rows)
            return res

    idx.collection = _FakeCollection()
    # Store typed string "123", typed int 123, and prefix-like string "__hg_typed_v1__:123".
    idx.add(
        [[1.0, 0.0], [0.0, 1.0], [0.5, 0.5]],
        ["123", 123, "__hg_typed_v1__:123"],
    )
    # Also seed a legacy unprefixed plain string row.
    rows.append({"embedding": [0.2, 0.8], "property": "1:legacy_plain_vid", "original_id": 99})

    # Deleting string "123" MUST remove only string "123" and leave numeric 123 untouched.
    assert idx.remove(["123"]) == 1
    remaining = idx.get_all_properties()
    assert any(type(v) is int and v == 123 for v in remaining)
    assert not any(type(v) is str and v == "123" for v in remaining)
    assert any(type(v) is str and v == "__hg_typed_v1__:123" for v in remaining)
    assert any(type(v) is str and v == "1:legacy_plain_vid" for v in remaining)

    # Deleting prefix-shaped string MUST NOT touch numeric 123 either.
    assert idx.remove(["__hg_typed_v1__:123"]) == 1
    remaining_after_prefix = idx.get_all_properties()
    assert any(type(v) is int and v == 123 for v in remaining_after_prefix)
    assert not any(type(v) is str and v == "__hg_typed_v1__:123" for v in remaining_after_prefix)

    # Deleting an unambiguous legacy plain string removes the legacy row cleanly.
    assert idx.remove(["1:legacy_plain_vid"]) == 1
    assert idx.get_all_properties() == [123]
    assert type(idx.get_all_properties()[0]) is int
