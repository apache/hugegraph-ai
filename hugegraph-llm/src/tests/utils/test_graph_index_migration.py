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

from hugegraph_llm.utils import graph_index_migration as module


class FaissVectorIndex:
    pass


class MilvusVectorIndex:
    pass


def test_copies_legacy_faiss_index_without_removing_it(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy = tmp_path / "hugegraph" / "graph_vids"
    legacy.mkdir(parents=True)
    (legacy / "index.faiss").write_bytes(b"index")
    (legacy / "properties.pkl").write_bytes(b"properties")

    copied = module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc12345", "hugegraph")

    assert copied is True
    scoped = tmp_path / "hugegraph_abc12345" / "graph_vids"
    assert (scoped / "index.faiss").read_bytes() == b"index"
    assert (scoped / "properties.pkl").read_bytes() == b"properties"
    assert legacy.exists()


def test_does_not_copy_non_faiss_or_existing_scoped_index(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy = tmp_path / "hugegraph" / "graph_vids"
    legacy.mkdir(parents=True)
    (legacy / "index.faiss").write_bytes(b"index")

    assert module.copy_legacy_faiss_index(MilvusVectorIndex, "hugegraph_abc", "hugegraph") is False
    assert not (tmp_path / "hugegraph_abc").exists()

    scoped = tmp_path / "hugegraph_abc" / "graph_vids"
    scoped.mkdir(parents=True)
    (scoped / "index.faiss").write_bytes(b"new")
    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc", "hugegraph") is False
    assert (scoped / "index.faiss").read_bytes() == b"new"


def test_scoped_name_equal_to_legacy_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    (tmp_path / "hugegraph" / "graph_vids").mkdir(parents=True)

    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph", "hugegraph") is False
