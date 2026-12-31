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

import json

from hugegraph_llm.utils import graph_index_migration as module
from hugegraph_llm.utils.graph_index_naming import graph_index_provenance


class FaissVectorIndex:
    pass


class MilvusVectorIndex:
    pass


PROVENANCE = graph_index_provenance("hugegraph", "DEFAULT", "http://127.0.0.1:8080")
TARGET = "hugegraph|DEFAULT|http://127.0.0.1:8080"


def write_provenance(directory, provenance):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / module.PROVENANCE_FILE).write_text(json.dumps(dict(provenance)), encoding="utf-8")


def legacy_index(tmp_path, provenance=None):
    legacy = tmp_path / "hugegraph" / "graph_vids"
    legacy.mkdir(parents=True)
    (legacy / "index.faiss").write_bytes(b"index")
    (legacy / "properties.pkl").write_bytes(b"properties")
    if provenance is not None:
        write_provenance(legacy, provenance)
    return legacy


def test_copies_verified_legacy_index_atomically(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy = legacy_index(tmp_path, PROVENANCE)

    copied = module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc12345", "hugegraph", PROVENANCE)

    assert copied is True
    scoped = tmp_path / "hugegraph_abc12345" / "graph_vids"
    assert (scoped / "index.faiss").read_bytes() == b"index"
    assert (scoped / "properties.pkl").read_bytes() == b"properties"
    assert json.loads((scoped / module.PROVENANCE_FILE).read_text()) == PROVENANCE
    assert legacy.exists()
    assert not list(scoped.parent.glob(".graph_vids.tmp-*"))


def test_skips_a_legacy_index_recorded_for_another_target(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    other = graph_index_provenance("hugegraph", "OTHER", "http://127.0.0.1:8081")
    legacy_index(tmp_path, other)

    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc12345", "hugegraph", PROVENANCE) is False
    assert not (tmp_path / "hugegraph_abc12345").exists()


def test_unverified_legacy_index_requires_explicit_adoption(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy_index(tmp_path)

    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc12345", "hugegraph", PROVENANCE) is False
    assert not (tmp_path / "hugegraph_abc12345").exists()

    wrong = "hugegraph|DEFAULT|http://127.0.0.1:8081"
    assert (
        module.copy_legacy_faiss_index(
            FaissVectorIndex,
            "hugegraph_abc12345",
            "hugegraph",
            PROVENANCE,
            verified_target=wrong,
        )
        is False
    )
    assert (
        module.copy_legacy_faiss_index(
            FaissVectorIndex,
            "hugegraph_abc12345",
            "hugegraph",
            PROVENANCE,
            verified_target=TARGET,
        )
        is True
    )
    scoped = tmp_path / "hugegraph_abc12345" / "graph_vids"
    assert json.loads((scoped / module.PROVENANCE_FILE).read_text()) == PROVENANCE


def test_does_not_copy_non_faiss_or_existing_scoped_index(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy_index(tmp_path, PROVENANCE)

    assert module.copy_legacy_faiss_index(MilvusVectorIndex, "hugegraph_abc", "hugegraph", PROVENANCE) is False
    assert not (tmp_path / "hugegraph_abc").exists()

    scoped = tmp_path / "hugegraph_abc" / "graph_vids"
    scoped.mkdir(parents=True)
    (scoped / "index.faiss").write_bytes(b"new")
    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc", "hugegraph", PROVENANCE) is False
    assert (scoped / "index.faiss").read_bytes() == b"new"


def test_scoped_name_equal_to_legacy_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    (tmp_path / "hugegraph" / "graph_vids").mkdir(parents=True)

    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph", "hugegraph", PROVENANCE) is False


def test_renames_an_old_scoped_index_when_provenance_matches(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    old = tmp_path / "hugegraph_old12345" / "graph_vids"
    old.mkdir(parents=True)
    (old / "index.faiss").write_bytes(b"index")
    write_provenance(old, PROVENANCE)

    assert module.migrate_scoped_index_name("hugegraph_old12345", "hugegraph_new12345", PROVENANCE) is True
    renamed = tmp_path / "hugegraph_new12345" / "graph_vids"
    assert (renamed / "index.faiss").read_bytes() == b"index"
    assert not old.parent.exists()


def test_does_not_rename_an_old_scoped_index_for_another_target(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    old = tmp_path / "hugegraph_old12345" / "graph_vids"
    old.mkdir(parents=True)
    (old / "index.faiss").write_bytes(b"index")
    write_provenance(old, graph_index_provenance("hugegraph", "OTHER", "http://127.0.0.1:8081"))

    assert module.migrate_scoped_index_name("hugegraph_old12345", "hugegraph_new12345", PROVENANCE) is False
    assert old.exists()


def test_verifies_scoped_provenance_and_allows_missing_marker(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    scoped = tmp_path / "hugegraph_new12345" / "graph_vids"
    scoped.mkdir(parents=True)
    (scoped / "index.faiss").write_bytes(b"index")

    assert module.verify_index_provenance("hugegraph_new12345", PROVENANCE) is True
    write_provenance(scoped, graph_index_provenance("hugegraph", "OTHER", "http://127.0.0.1:8081"))
    assert module.verify_index_provenance("hugegraph_new12345", PROVENANCE) is False


def test_source_change_during_copy_is_discarded(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy = legacy_index(tmp_path, PROVENANCE)
    real_copytree = module.shutil.copytree

    def changing_copy(source, target):
        real_copytree(source, target)
        (legacy / "index.faiss").write_bytes(b"index-changed")

    monkeypatch.setattr(module.shutil, "copytree", changing_copy)

    assert (
        module.copy_legacy_faiss_index(
            FaissVectorIndex,
            "hugegraph_abc12345",
            "hugegraph",
            PROVENANCE,
        )
        is False
    )
    assert not (tmp_path / "hugegraph_abc12345" / "graph_vids").exists()
    assert not list((tmp_path / "hugegraph_abc12345").glob(".graph_vids.tmp-*"))


def test_missing_index_file_is_not_adopted(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy = tmp_path / "hugegraph" / "graph_vids"
    legacy.mkdir(parents=True)
    (legacy / "index.faiss").write_bytes(b"index")

    assert (
        module.copy_legacy_faiss_index(
            FaissVectorIndex,
            "hugegraph_abc12345",
            "hugegraph",
            PROVENANCE,
            verified_target=TARGET,
        )
        is False
    )
    assert not (tmp_path / "hugegraph_abc12345").exists()


def test_incomplete_copy_never_publishes_a_partial_target(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "resource_path", str(tmp_path))
    legacy_index(tmp_path, PROVENANCE)

    def broken_copy(source, target):
        target.mkdir(parents=True)
        (target / "index.faiss").write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(module.shutil, "copytree", broken_copy)

    assert module.copy_legacy_faiss_index(FaissVectorIndex, "hugegraph_abc12345", "hugegraph", PROVENANCE) is False
    assert not (tmp_path / "hugegraph_abc12345" / "graph_vids").exists()
    assert not list((tmp_path / "hugegraph_abc12345").glob(".graph_vids.tmp-*"))
