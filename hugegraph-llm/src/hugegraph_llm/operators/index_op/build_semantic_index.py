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

import asyncio
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit
from uuid import uuid4

from tqdm import tqdm

from hugegraph_llm.config import huge_settings, resource_path, runtime_config_lock
from hugegraph_llm.indices.vector_index.base import VectorDimensionMismatch, VectorStoreBase
from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
from hugegraph_llm.models.embeddings.base import BaseEmbedding
from hugegraph_llm.operators.hugegraph_op.schema_manager import SchemaManager
from hugegraph_llm.utils.log import log

_VID_META_FILE = "vid_index_meta.json"
_EMBED_WINDOW_SIZE = 10_000
_UNSET_GRAPH_URL: Any = object()


def _validate_path_segment(value: str, *, field_name: str, allow_separators: bool = False) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain null bytes")
    if ".." in Path(value).parts:
        raise ValueError(f"{field_name} must not contain parent-directory traversal ('..')")
    if not allow_separators and ("/" in value or "\\" in value):
        raise ValueError(f"{field_name} must not contain path separators")
    return value


def normalize_graph_url(url: Optional[str]) -> Optional[str]:
    """Normalize a HugeGraph server URL for ownership provenance checks.

    Strips whitespace and trailing slashes, lowercases scheme and host, omits
    default HTTP/HTTPS ports, and strips any embedded userinfo credentials.
    """
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if not scheme:
        return None
    path = parsed.path.rstrip("/")
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        netloc = parsed.netloc.rsplit("@", 1)[-1].lower()
        return f"{scheme}://{netloc}{path}"
    if hostname is None:
        netloc = parsed.netloc.rsplit("@", 1)[-1].lower()
        return f"{scheme}://{netloc}{path}"
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host_display}:{port}"
    else:
        netloc = host_display
    return f"{scheme}://{netloc}{path}"


def effective_graphspace(graph_space: Optional[str]) -> str:
    if isinstance(graph_space, str) and graph_space.strip():
        return _validate_path_segment(graph_space.strip(), field_name="graph_space", allow_separators=False)
    return "DEFAULT"


def legacy_vid_index_name_parts(graph_name: str) -> tuple[str, ...]:
    _validate_path_segment(str(graph_name), field_name="graph_name", allow_separators=True)
    return (graph_name, "graph_vids")


def snapshot_graph_target() -> tuple[str, Optional[str], Optional[str]]:
    """Atomically snapshot ``(graph_name, graph_space, normalized_graph_url)`` under ``runtime_config_lock``."""
    with runtime_config_lock:
        graph_name = huge_settings.graph_name
        graph_space = huge_settings.graph_space
        graph_url = normalize_graph_url(getattr(huge_settings, "graph_url", None))
    return graph_name, graph_space, graph_url


def vid_index_target_fingerprint(
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
) -> str:
    """Return a deterministic 24-hex fingerprint binding ``(normalized_graph_url, graph_space, graph_name)``."""
    space = effective_graphspace(graph_space)
    normalized_url = _resolve_expected_graph_url(graph_url)
    if normalized_url is None:
        raise ValueError("A valid normalized graph_url is required to bind VID index storage.")
    payload = json.dumps([normalized_url, space, str(graph_name)], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def vid_index_name_parts(
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
) -> tuple[str, ...]:
    space = effective_graphspace(graph_space)
    _validate_path_segment(str(graph_name), field_name="graph_name", allow_separators=True)
    target_hash = vid_index_target_fingerprint(graph_name, space, graph_url=graph_url)
    return (f"{len(space)}_{space}", graph_name, f"graph_vids_pt_{target_hash}")


def _is_local_faiss_store(vector_index_class: Any) -> bool:
    return isinstance(vector_index_class, type) and issubclass(vector_index_class, FaissVectorIndex)


def _vector_index_backend_name(vector_index_class: Any) -> Optional[str]:
    if isinstance(vector_index_class, type):
        return vector_index_class.__name__
    name = getattr(vector_index_class, "__name__", None)
    return name if isinstance(name, str) and name.strip() else None


def _resolve_expected_graph_url(graph_url: Any) -> Optional[str]:
    if graph_url is _UNSET_GRAPH_URL:
        with runtime_config_lock:
            raw_url = getattr(huge_settings, "graph_url", None)
        return normalize_graph_url(raw_url)
    return normalize_graph_url(graph_url)


def _vid_index_meta_path(
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
) -> str:
    parts = vid_index_name_parts(graph_name, graph_space, graph_url=graph_url)
    return os.path.join(resource_path, *parts, _VID_META_FILE)


def _remove_vid_index_meta(
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
) -> None:
    expected_url = _resolve_expected_graph_url(graph_url)
    if expected_url is None:
        return
    meta_path = _vid_index_meta_path(graph_name, graph_space, graph_url=expected_url)
    if os.path.exists(meta_path):
        os.remove(meta_path)


def _read_raw_vid_index_meta(meta_path: str) -> tuple[bool, Optional[Dict[str, Any]]]:
    """Return ``(exists, parsed_dict_or_none)`` without throwing on corrupt files."""
    if not os.path.exists(meta_path):
        return False, None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return True, data
        return True, None
    except Exception:  # pylint: disable=broad-except
        return True, None


def _is_valid_vid_index_meta(
    data: Any,
    *,
    graph_name: str,
    space: str,
    graph_url: Optional[str],
    backend: Optional[str] = None,
) -> bool:
    if not isinstance(data, dict):
        return False

    recorded_graph = data.get("graph")
    if not isinstance(recorded_graph, str) or recorded_graph != graph_name:
        return False

    recorded_space = data.get("graphspace")
    if not isinstance(recorded_space, str) or not recorded_space.strip():
        return False
    try:
        if effective_graphspace(recorded_space) != space:
            return False
    except ValueError:
        return False

    raw_recorded_url = data.get("graph_url")
    if not isinstance(raw_recorded_url, str) or not raw_recorded_url.strip():
        return False
    recorded_url = normalize_graph_url(raw_recorded_url)
    expected_url = normalize_graph_url(graph_url)
    if recorded_url is None or expected_url is None or recorded_url != expected_url:
        return False

    recorded_backend = data.get("backend")
    if recorded_backend is not None:
        if not isinstance(recorded_backend, str) or not recorded_backend.strip():
            return False
        if backend is not None and recorded_backend != backend:
            return False

    generation = data.get("index_generation")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        return False

    return True


def resolve_existing_vid_index_parts(
    vector_index_class: type[VectorStoreBase],
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
) -> Optional[tuple[str, ...]]:
    """Return verified canonical VID index name parts, or ``None`` if absent or unverified.

    Ownership checks are strictly fail-closed:
    - Never falls back to un-namespaced legacy ``(graph_name, "graph_vids")`` storage
      for either ``DEFAULT`` or non-``DEFAULT`` graphspaces.
    - For local ``FaissVectorIndex``, requires a valid ``vid_index_meta.json`` matching
      ``(graph_name, graph_space, graph_url)`` (and backend when recorded).
    - For remote vector stores (Milvus/Qdrant), the namespaced canonical collection
      isolates ``(graph_space, graph_name)`` across replicas without a local sidecar;
      if a local ``vid_index_meta.json`` is present and corrupt or conflicting, fails closed.
    """
    space = effective_graphspace(graph_space)
    expected_url = _resolve_expected_graph_url(graph_url)
    if expected_url is None:
        log.warning(
            "Refusing to resolve VID index for graph %r (graphspace=%r): missing or invalid graph_url.",
            graph_name,
            space,
        )
        return None
    canonical = vid_index_name_parts(graph_name, space, graph_url=expected_url)
    exist_fn = getattr(vector_index_class, "exist", None)
    if not callable(exist_fn) or not exist_fn(*canonical):
        return None

    backend = _vector_index_backend_name(vector_index_class)
    meta_path = _vid_index_meta_path(graph_name, space, graph_url=expected_url)
    meta_exists, raw_meta = _read_raw_vid_index_meta(meta_path)

    if _is_local_faiss_store(vector_index_class):
        if not meta_exists or not _is_valid_vid_index_meta(
            raw_meta,
            graph_name=graph_name,
            space=space,
            graph_url=expected_url,
            backend=backend,
        ):
            log.warning(
                "Refusing to use local VID index %s: missing, corrupt, or mismatched ownership metadata.",
                "/".join(canonical),
            )
            return None
        return canonical

    if meta_exists and not _is_valid_vid_index_meta(
        raw_meta,
        graph_name=graph_name,
        space=space,
        graph_url=expected_url,
        backend=backend,
    ):
        log.warning(
            "Refusing to use remote VID index %s: local ownership metadata is corrupt or mismatched.",
            "/".join(canonical),
        )
        return None
    return canonical


def read_vid_index_meta(
    graph_name: str,
    graph_space: Optional[str] = None,
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    space = effective_graphspace(graph_space)
    expected_url = _resolve_expected_graph_url(graph_url)
    default_meta = {
        "graph": graph_name,
        "graphspace": space,
        "graph_url": expected_url,
        "index_generation": 0,
        "refreshed_at": None,
    }
    if expected_url is None:
        return default_meta
    meta_path = _vid_index_meta_path(graph_name, space, graph_url=expected_url)
    meta_exists, data = _read_raw_vid_index_meta(meta_path)
    if not meta_exists or not _is_valid_vid_index_meta(
        data,
        graph_name=graph_name,
        space=space,
        graph_url=expected_url,
        backend=backend,
    ):
        return default_meta
    assert data is not None
    return data


def _write_rebuilding_vid_index_meta(
    graph_name: str,
    graph_space: Optional[str],
    *,
    graph_url: Any = _UNSET_GRAPH_URL,
    backend: Optional[str] = None,
    embed_dim: Optional[int] = None,
) -> None:
    """Persist a fail-closed rebuilding marker (index_generation=0) before replacing a remote index."""
    space = effective_graphspace(graph_space)
    effective_url = _resolve_expected_graph_url(graph_url)
    parts = vid_index_name_parts(graph_name, space, graph_url=effective_url)
    meta = {
        "graph": graph_name,
        "graphspace": space,
        "graph_url": effective_url,
        "backend": backend,
        "embed_dim": embed_dim,
        "index_generation": 0,
        "status": "rebuilding",
        "refreshed_at": None,
    }
    meta_dir = os.path.join(resource_path, *parts)
    os.makedirs(meta_dir, exist_ok=True)
    meta_file = os.path.join(meta_dir, _VID_META_FILE)
    tmp_file = os.path.join(meta_dir, f".{_VID_META_FILE}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, meta_file)
    except Exception:
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass
        raise


def _write_vid_index_meta(
    graph_name: str,
    graph_space: Optional[str],
    *,
    total_vids: int,
    added_count: int,
    removed_count: int,
    graph_url: Any = _UNSET_GRAPH_URL,
    backend: Optional[str] = None,
    embed_dim: Optional[int] = None,
    incomplete_reason: Optional[str] = None,
) -> Dict[str, Any]:
    space = effective_graphspace(graph_space)
    effective_url = _resolve_expected_graph_url(graph_url)
    parts = vid_index_name_parts(graph_name, space, graph_url=effective_url)
    prev = read_vid_index_meta(graph_name, space, graph_url=effective_url, backend=backend)
    generation = int(prev.get("index_generation") or 0) + 1
    meta = {
        "graph": graph_name,
        "graphspace": space,
        "graph_url": effective_url,
        "backend": backend,
        "embed_dim": embed_dim,
        "index_generation": generation,
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "coverage_status": "partial" if incomplete_reason else "ready",
        "coverage_reason": incomplete_reason,
        "total_vids": total_vids,
        "added_vid_vector_num": added_count,
        "removed_vid_vector_num": removed_count,
    }
    meta_dir = os.path.join(resource_path, *parts)
    os.makedirs(meta_dir, exist_ok=True)
    meta_file = os.path.join(meta_dir, _VID_META_FILE)
    tmp_file = os.path.join(meta_dir, f".{_VID_META_FILE}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, meta_file)
    except Exception:
        if os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass
        raise
    return meta


class BuildSemanticIndex:
    def __init__(
        self,
        embedding: BaseEmbedding,
        vector_index: type[VectorStoreBase],
        *,
        graph_connection: Optional[Dict[str, Any]] = None,
    ):
        self._graph_connection = dict(graph_connection) if graph_connection is not None else None
        if self._graph_connection is not None:
            raw_graph = self._graph_connection.get("graph")
            if not isinstance(raw_graph, str) or not raw_graph.strip():
                raise ValueError("graph_connection must include a non-empty 'graph' name.")
            self._graph_name = raw_graph
            self._graph_space = self._graph_connection.get("graphspace")
            self._graph_url = normalize_graph_url(self._graph_connection.get("url"))
        else:
            self._graph_name, self._graph_space, self._graph_url = snapshot_graph_target()
        self._index_parts = vid_index_name_parts(
            self._graph_name,
            self._graph_space,
            graph_url=self._graph_url,
        )
        self._vector_index_class = vector_index
        self._backend_name = _vector_index_backend_name(vector_index)
        raw_dim = embedding.get_embedding_dim()
        self._raw_dim = raw_dim
        self._embed_dim = raw_dim if isinstance(raw_dim, int) and not isinstance(raw_dim, bool) else None
        self._rebuilt_from_fresh = False
        self._pending_remote_rebuild = False

        if _is_local_faiss_store(vector_index):
            verified_parts = resolve_existing_vid_index_parts(
                vector_index,
                self._graph_name,
                self._graph_space,
                graph_url=self._graph_url,
            )
            if verified_parts is not None:
                existing_meta = read_vid_index_meta(
                    self._graph_name,
                    self._graph_space,
                    graph_url=self._graph_url,
                    backend=self._backend_name,
                )
                if (
                    existing_meta.get("embed_dim") is not None
                    and self._embed_dim is not None
                    and existing_meta.get("embed_dim") != self._embed_dim
                ):
                    self._rebuilt_from_fresh = True
                self.vid_index = vector_index.from_name(raw_dim, *self._index_parts)
            else:
                # Never seed from legacy or unverified indexes; build clean in memory.
                self.vid_index = vector_index(raw_dim)
                self._rebuilt_from_fresh = True
        elif isinstance(vector_index, type) and issubclass(vector_index, VectorStoreBase):
            exist_fn = getattr(vector_index, "exist", None)
            canonical_exists = callable(exist_fn) and bool(exist_fn(*self._index_parts))
            if canonical_exists:
                verified_parts = resolve_existing_vid_index_parts(
                    vector_index,
                    self._graph_name,
                    self._graph_space,
                    graph_url=self._graph_url,
                )
                if verified_parts is not None:
                    try:
                        # Remote stores use read_only to prevent recreation during open.
                        # A matching collection still supports incremental updates.
                        self.vid_index = vector_index.from_name(raw_dim, *self._index_parts, read_only=True)
                    except VectorDimensionMismatch:
                        self._pending_remote_rebuild = True
                else:
                    self._pending_remote_rebuild = True
                if self._pending_remote_rebuild:
                    log.warning(
                        "Deferring remote VID index rebuild for %s due to incompatible dimension or metadata "
                        "until a complete scan and embedding pass succeeds.",
                        "/".join(self._index_parts),
                    )
                    self._rebuilt_from_fresh = True
                    self.vid_index = None  # type: ignore[assignment]
            else:
                self._rebuilt_from_fresh = True
                self.vid_index = vector_index.from_name(raw_dim, *self._index_parts)
        else:
            self.vid_index = vector_index.from_name(raw_dim, *self._index_parts)

        self.embedding = embedding
        if self._graph_connection is not None:
            self.sm = SchemaManager(self._graph_name, connection=self._graph_connection)
        else:
            self.sm = SchemaManager(self._graph_name)

    def _extract_names(self, vertices: list[Any]) -> list[str]:
        names = []
        for v in vertices:
            text = str(v)
            names.append(text.split(":", 1)[1] if ":" in text else text)
        return names

    async def _get_embeddings_parallel(self, vids: list[str]) -> list[Any]:
        sem = asyncio.Semaphore(10)
        batch_size = 1000

        async def get_embeddings_with_semaphore(vid_list: list[str], pbar: tqdm) -> Any:
            async with sem:
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(None, self.embedding.get_texts_embeddings, vid_list)
                pbar.update(1)
                return result

        vid_batches = [vids[i : i + batch_size] for i in range(0, len(vids), batch_size)]
        embeddings = []
        with tqdm(total=len(vid_batches)) as pbar:
            tasks = [get_embeddings_with_semaphore(batch, pbar) for batch in vid_batches]
            for batch_embeddings in await asyncio.gather(*tasks):
                embeddings.extend(batch_embeddings)
        return embeddings

    def run(self, context: Dict[str, Any]) -> Dict[str, Any]:
        vertexlabels = self.sm.schema.get_schema()["vertexlabels"]
        all_pk_flag = bool(vertexlabels) and all(data.get("id_strategy") == "PRIMARY_KEY" for data in vertexlabels)

        # TODO: We should build vid vector index separately, especially when the vertices may be very large
        present_vids = context["vertices"]  # Warning: data truncated by fetch_graph_data.py
        scan_complete = context.get("vid_scan_complete") is True

        if self._pending_remote_rebuild:
            if not scan_complete:
                raise RuntimeError("Refusing to replace remote VID index from an incomplete vertex scan.")
            added_vids = list(dict.fromkeys(present_vids))
            precomputed_chunks: list[tuple[list[Any], list[Any]]] = []
            if added_vids:
                log.info(
                    "Precomputing embeddings for %s vertices before replacing remote VID index...", len(added_vids)
                )
                for start in range(0, len(added_vids), _EMBED_WINDOW_SIZE):
                    chunk_vids = added_vids[start : start + _EMBED_WINDOW_SIZE]
                    vids_to_process = self._extract_names(chunk_vids) if all_pk_flag else [str(v) for v in chunk_vids]
                    chunk_embeddings = asyncio.run(self._get_embeddings_parallel(vids_to_process))
                    if len(chunk_embeddings) != len(chunk_vids) or (
                        self._embed_dim is not None and any(len(row) != self._embed_dim for row in chunk_embeddings)
                    ):
                        raise ValueError("Refusing to replace remote VID index with an invalid embedding batch.")
                    precomputed_chunks.append((chunk_embeddings, chunk_vids))
            # All scan & embedding steps succeeded; persist a fail-closed rebuilding sidecar before
            # touching the remote collection and clean any partially uploaded collection on failure
            # so neither local readers nor fresh replicas without a sidecar treat it as ready.
            _write_rebuilding_vid_index_meta(
                self._graph_name,
                self._graph_space,
                graph_url=self._graph_url,
                backend=self._backend_name,
                embed_dim=self._embed_dim,
            )
            try:
                self._vector_index_class.clean(*self._index_parts)
                self.vid_index = self._vector_index_class.from_name(self._raw_dim, *self._index_parts)
                added_count = 0
                for chunk_embeddings, chunk_vids in precomputed_chunks:
                    self.vid_index.add(chunk_embeddings, chunk_vids)
                    added_count += len(chunk_vids)
                self.vid_index.save_index_by_name(*self._index_parts)
            except Exception:
                log.exception(
                    "Remote VID index rebuild failed while publishing %s; cleaning partially populated collection.",
                    "/".join(self._index_parts),
                )
                try:
                    self._vector_index_class.clean(*self._index_parts)
                except Exception:
                    log.exception(
                        "Failed to clean partially uploaded remote VID index %s; local rebuilding marker remains.",
                        "/".join(self._index_parts),
                    )
                self.vid_index = None  # type: ignore[assignment]
                self._pending_remote_rebuild = True
                raise
            self._pending_remote_rebuild = False
            self._rebuilt_from_fresh = False
            meta = _write_vid_index_meta(
                self._graph_name,
                self._graph_space,
                total_vids=len(self.vid_index.get_all_properties()),
                added_count=added_count,
                removed_count=0,
                graph_url=self._graph_url,
                backend=self._backend_name,
                embed_dim=self._embed_dim,
            )
            context.update(
                {
                    "removed_vid_vector_num": 0,
                    "added_vid_vector_num": added_count,
                    "index_generation": meta["index_generation"],
                    "refreshed_at": meta["refreshed_at"],
                }
            )
            return context

        past_vids = self.vid_index.get_all_properties()
        if scan_complete:
            removed_vids = set(past_vids) - set(present_vids)
            removed_num = self.vid_index.remove(removed_vids)
        else:
            log.warning(
                "Skipping VID vector deletion because paginated scan was incomplete: %s",
                context.get("vid_scan_incomplete_reason"),
            )
            removed_num = 0
        added_vids = list(set(present_vids) - set(past_vids))

        added_count = 0
        succeeded = False
        try:
            if added_vids:
                log.info("Building vector index for %s vertices...", len(added_vids))
                for start in range(0, len(added_vids), _EMBED_WINDOW_SIZE):
                    chunk_vids = added_vids[start : start + _EMBED_WINDOW_SIZE]
                    vids_to_process = self._extract_names(chunk_vids) if all_pk_flag else [str(v) for v in chunk_vids]
                    chunk_embeddings = asyncio.run(self._get_embeddings_parallel(vids_to_process))
                    self.vid_index.add(chunk_embeddings, chunk_vids)
                    added_count += len(chunk_vids)
            else:
                log.debug("No update vertices to build vector index.")
            succeeded = True
        finally:
            should_save = (
                added_count > 0 or removed_num > 0 or (succeeded and scan_complete and self._rebuilt_from_fresh)
            )
            if should_save:
                self.vid_index.save_index_by_name(*self._index_parts)
                self._rebuilt_from_fresh = False

            if should_save or (succeeded and scan_complete):
                incomplete_reason = None
                if not succeeded:
                    incomplete_reason = "index_update_failed"
                elif not scan_complete:
                    incomplete_reason = context.get("vid_scan_incomplete_reason") or "incomplete_scan"
                meta = _write_vid_index_meta(
                    self._graph_name,
                    self._graph_space,
                    total_vids=len(self.vid_index.get_all_properties()),
                    added_count=added_count,
                    removed_count=removed_num,
                    graph_url=self._graph_url,
                    backend=self._backend_name,
                    embed_dim=self._embed_dim,
                    incomplete_reason=incomplete_reason,
                )
                context.update(
                    {
                        "removed_vid_vector_num": removed_num,
                        "added_vid_vector_num": added_count,
                        "index_generation": meta["index_generation"],
                        "refreshed_at": meta["refreshed_at"],
                    }
                )
            else:
                context.update(
                    {
                        "removed_vid_vector_num": removed_num,
                        "added_vid_vector_num": added_count,
                    }
                )
        return context
