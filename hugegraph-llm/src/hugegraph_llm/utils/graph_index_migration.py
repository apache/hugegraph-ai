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

"""Adopt a legacy graph_vids index for the target-scoped index name."""

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional

from hugegraph_llm.config import resource_path
from hugegraph_llm.utils.log import log

PROVENANCE_FILE = "provenance.json"
_PROVENANCE_KEYS = ("graph", "graphspace", "server")
_STALE_TEMP_SECONDS = 3600
_INDEX_FILES = ("index.faiss", "properties.pkl")


def write_index_provenance(scoped_name: str, provenance: Mapping[str, str]) -> bool:
    """Record which target the on-disk scoped index belongs to."""

    directory = Path(resource_path) / scoped_name / "graph_vids"
    if not directory.is_dir():
        return False
    marker = directory / PROVENANCE_FILE
    try:
        with open(marker, "w", encoding="utf-8") as handle:
            json.dump({key: provenance[key] for key in _PROVENANCE_KEYS}, handle, sort_keys=True)
    except OSError as error:
        log.warning("Failed to write index provenance for %s: %s", scoped_name, error)
        return False
    return True


def _read_provenance(directory: Path) -> Optional[dict]:
    try:
        with open(directory / PROVENANCE_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or any(key not in value for key in _PROVENANCE_KEYS):
        return None
    return value


def _matches(recorded: dict, provenance: Mapping[str, str]) -> bool:
    return all(recorded.get(key) == provenance[key] for key in _PROVENANCE_KEYS)


def _target_string(provenance: Mapping[str, str]) -> str:
    return "|".join(provenance[key] for key in _PROVENANCE_KEYS)


def _file_snapshot(directory: Path) -> Optional[dict]:
    snapshot = {}
    for name in _INDEX_FILES:
        try:
            stat = (directory / name).stat()
        except OSError:
            return None
        if stat.st_size <= 0:
            return None
        snapshot[name] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def _file_sizes(directory: Path) -> Optional[dict]:
    snapshot = _file_snapshot(directory)
    return {name: value[0] for name, value in snapshot.items()} if snapshot else None


def _cleanup_stale_temps(parent: Path, name: str) -> None:
    for candidate in parent.glob(f".{name}.tmp-*"):
        try:
            if time.time() - candidate.stat().st_mtime > _STALE_TEMP_SECONDS:
                shutil.rmtree(candidate, ignore_errors=True)
        except OSError:
            # A concurrent migration may be about to publish this directory.
            continue


def migrate_scoped_index_name(old_scoped_name: str, new_scoped_name: str, provenance: Mapping[str, str]) -> bool:
    """Rename an index built with the old short digest to the wider name."""

    if old_scoped_name == new_scoped_name or not old_scoped_name:
        return False
    old = Path(resource_path) / old_scoped_name / "graph_vids"
    new = Path(resource_path) / new_scoped_name / "graph_vids"
    if new.exists() or not old.exists():
        return False
    recorded = _read_provenance(old)
    if recorded is not None and not _matches(recorded, provenance):
        log.warning("Skipped old scoped index %s: its provenance does not match", old_scoped_name)
        return False
    Path(resource_path).mkdir(parents=True, exist_ok=True)
    try:
        if new.parent.exists() and not any(new.parent.iterdir()):
            new.parent.rmdir()
        os.replace(old.parent, new.parent)
    except OSError as error:
        log.warning("Failed to rename old scoped index %s: %s", old_scoped_name, error)
        return False
    log.warning("Renamed old scoped index %s to %s", old_scoped_name, new_scoped_name)
    return True


def verify_index_provenance(scoped_name: str, provenance: Mapping[str, str]) -> bool:
    """Reject a scoped index whose recorded target differs; missing is legacy."""

    recorded = _read_provenance(Path(resource_path) / scoped_name / "graph_vids")
    return recorded is None or _matches(recorded, provenance)


def copy_legacy_faiss_index(
    vector_index_class: Any,
    scoped_name: str,
    legacy_name: str,
    provenance: Mapping[str, str],
    verified_target: str = "",
) -> bool:
    """Copy a pre-scoping FAISS index without removing the legacy copy.

    The legacy directory is written first to a temporary sibling and published
    with a rename, so a lookup never observes a half-copied index.  A recorded
    target must match the current one; an index without provenance is adopted
    only for the single target the operator verified in
    ``GRAPH_INDEX_LEGACY_ADOPTION_TARGET``, because a bare-name index can belong
    to a different graphspace or server.  The two index files must also be
    unchanged while the copy runs, and both must be present and non-empty.
    Other vector backends keep their data server-side, so they still need an
    explicit rebuild.
    """

    if getattr(vector_index_class, "__name__", "") != "FaissVectorIndex":
        return False
    if scoped_name == legacy_name:
        return False
    source = Path(resource_path) / legacy_name / "graph_vids"
    target = Path(resource_path) / scoped_name / "graph_vids"
    if target.exists() or not source.exists():
        return False

    recorded = _read_provenance(source)
    if recorded is not None and not _matches(recorded, provenance):
        log.warning(
            "Skipped legacy graph_vids index %s: it belongs to graph %s in graphspace %s "
            + "on %s, not the requested target",
            legacy_name,
            recorded["graph"],
            recorded["graphspace"],
            recorded["server"],
        )
        return False
    if recorded is None and verified_target.strip() != _target_string(provenance):
        log.warning(
            "Skipped legacy graph_vids index %s: it has no target provenance. "
            + "Set GRAPH_INDEX_LEGACY_ADOPTION_TARGET=%s only after verifying that it "
            + "belongs to this graph, graphspace and server",
            legacy_name,
            _target_string(provenance),
        )
        return False

    before = _file_snapshot(source)
    if before is None:
        log.warning("Skipped legacy graph_vids index %s: it is missing a non-empty index file", legacy_name)
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_temps(target.parent, target.name)
    temporary = target.parent / f".{target.name}.tmp-{uuid.uuid4().hex}"
    try:
        shutil.copytree(source, temporary)
        if _file_snapshot(source) != before:
            log.warning("Discarded legacy graph_vids copy %s: the source changed during the copy", legacy_name)
            return False
        if _file_sizes(temporary) != _file_sizes(source):
            log.warning("Discarded legacy graph_vids copy %s: the copied files are incomplete", legacy_name)
            return False
        with open(temporary / PROVENANCE_FILE, "w", encoding="utf-8") as handle:
            json.dump({key: provenance[key] for key in _PROVENANCE_KEYS}, handle, sort_keys=True)
        try:
            os.replace(temporary, target)
        except OSError:
            # Another process published the same target first, or the
            # destination is held open; the complete copy already exists.
            return False
        log.warning("Copied legacy graph_vids index %s to scoped index %s", legacy_name, scoped_name)
        return True
    except OSError as error:
        log.warning("Failed to copy legacy graph_vids index %s: %s", legacy_name, error)
        return False
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
