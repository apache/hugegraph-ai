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
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from tqdm import tqdm

from hugegraph_llm.config import huge_settings, resource_path
from hugegraph_llm.indices.vector_index.base import VectorStoreBase
from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
from hugegraph_llm.models.embeddings.base import BaseEmbedding
from hugegraph_llm.operators.hugegraph_op.schema_manager import SchemaManager
from hugegraph_llm.utils.log import log

_VID_META_FILE = "vid_index_meta.json"
_EMBED_WINDOW_SIZE = 10_000


def _validate_path_segment(value: str, *, field_name: str, allow_separators: bool = False) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain null bytes")
    if ".." in Path(value).parts:
        raise ValueError(f"{field_name} must not contain parent-directory traversal ('..')")
    if not allow_separators and ("/" in value or "\\" in value):
        raise ValueError(f"{field_name} must not contain path separators")
    return value


def effective_graphspace(graph_space: Optional[str]) -> str:
    if isinstance(graph_space, str) and graph_space.strip():
        return _validate_path_segment(graph_space.strip(), field_name="graph_space", allow_separators=False)
    return "DEFAULT"


def legacy_vid_index_name_parts(graph_name: str) -> tuple[str, ...]:
    _validate_path_segment(str(graph_name), field_name="graph_name", allow_separators=True)
    return (graph_name, "graph_vids")


def vid_index_name_parts(graph_name: str, graph_space: Optional[str] = None) -> tuple[str, ...]:
    space = effective_graphspace(graph_space)
    if space == "DEFAULT":
        return legacy_vid_index_name_parts(graph_name)
    _validate_path_segment(str(graph_name), field_name="graph_name", allow_separators=True)
    return (f"{len(space)}_{space}", graph_name, "graph_vids_ns")


def _legacy_vid_index_owned_by_other_graphspace(graph_name: str, space: str) -> bool:
    """Return True if the legacy path records metadata for another graphspace or cannot be verified."""
    legacy_meta = os.path.join(resource_path, *legacy_vid_index_name_parts(graph_name), _VID_META_FILE)
    if not os.path.exists(legacy_meta):
        return False
    try:
        with open(legacy_meta, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return True
        recorded = data.get("graphspace")
        if isinstance(recorded, str) and recorded.strip():
            return effective_graphspace(recorded) != space
        return True
    except Exception:  # pylint: disable=broad-except
        # Fail closed when legacy ownership metadata exists but is unreadable or corrupt.
        return True


def resolve_existing_vid_index_parts(
    vector_index_class: type[VectorStoreBase],
    graph_name: str,
    graph_space: Optional[str] = None,
) -> Optional[tuple[str, ...]]:
    """Return the existing VID index name parts, falling back to legacy un-namespaced storage.

    Pre-namespacing deployments stored non-``DEFAULT`` graphspace VID indexes under
    ``(graph_name, "graph_vids")`` without a ``vid_index_meta.json`` owner file.
    When the namespaced index does not yet exist, fall back to that legacy index
    unless it is explicitly owned by another graphspace (e.g. ``DEFAULT``).
    """
    canonical = vid_index_name_parts(graph_name, graph_space)
    exist_fn = getattr(vector_index_class, "exist", None)
    if not callable(exist_fn):
        return None
    if exist_fn(*canonical):
        return canonical
    space = effective_graphspace(graph_space)
    if space != "DEFAULT":
        legacy = legacy_vid_index_name_parts(graph_name)
        if exist_fn(*legacy) and not _legacy_vid_index_owned_by_other_graphspace(graph_name, space):
            log.info(
                "Falling back to legacy VID index %s for graphspace '%s' until rebuilt.",
                "/".join(legacy),
                space,
            )
            return legacy
    return None


def read_vid_index_meta(graph_name: str, graph_space: Optional[str] = None) -> Dict[str, Any]:
    space = effective_graphspace(graph_space)
    parts = vid_index_name_parts(graph_name, graph_space)
    meta_path = os.path.join(resource_path, *parts, _VID_META_FILE)
    if not os.path.exists(meta_path):
        return {
            "graph": graph_name,
            "graphspace": space,
            "index_generation": 0,
            "refreshed_at": None,
        }
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:  # pylint: disable=broad-except
        pass
    return {
        "graph": graph_name,
        "graphspace": space,
        "index_generation": 0,
        "refreshed_at": None,
    }


def _write_vid_index_meta(
    graph_name: str,
    graph_space: Optional[str],
    *,
    total_vids: int,
    added_count: int,
    removed_count: int,
) -> Dict[str, Any]:
    space = effective_graphspace(graph_space)
    parts = vid_index_name_parts(graph_name, graph_space)
    prev = read_vid_index_meta(graph_name, graph_space)
    generation = int(prev.get("index_generation") or 0) + 1
    meta = {
        "graph": graph_name,
        "graphspace": space,
        "index_generation": generation,
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "total_vids": total_vids,
        "added_vid_vector_num": added_count,
        "removed_vid_vector_num": removed_count,
    }
    meta_dir = os.path.join(resource_path, *parts)
    os.makedirs(meta_dir, exist_ok=True)
    with open(os.path.join(meta_dir, _VID_META_FILE), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return meta


class BuildSemanticIndex:
    def __init__(self, embedding: BaseEmbedding, vector_index: type[VectorStoreBase]):
        self._index_parts = vid_index_name_parts(huge_settings.graph_name, huge_settings.graph_space)
        # Copy-on-save migration from a legacy un-namespaced index is only safe for local
        # FaissVectorIndex, where save_index_by_name(*self._index_parts) writes to a new path
        # without mutating the legacy store in place. Remote stores (Milvus/Qdrant) mutate
        # the opened collection immediately on add()/remove(), so always target canonical parts.
        supports_copy_on_save = isinstance(vector_index, type) and issubclass(vector_index, FaissVectorIndex)
        if supports_copy_on_save:
            resolved_parts = resolve_existing_vid_index_parts(
                vector_index, huge_settings.graph_name, huge_settings.graph_space
            )
            load_parts = resolved_parts or self._index_parts
        else:
            load_parts = self._index_parts
        self._migrated_from_legacy = load_parts != self._index_parts
        self.vid_index = vector_index.from_name(embedding.get_embedding_dim(), *load_parts)
        self.embedding = embedding
        self.sm = SchemaManager(huge_settings.graph_name)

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

        past_vids = self.vid_index.get_all_properties()
        # TODO: We should build vid vector index separately, especially when the vertices may be very large
        present_vids = context["vertices"]  # Warning: data truncated by fetch_graph_data.py
        scan_complete = context.get("vid_scan_complete") is True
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
            migrated = succeeded and scan_complete and self._migrated_from_legacy
            if added_count > 0 or removed_num > 0 or migrated:
                self.vid_index.save_index_by_name(*self._index_parts)
                if migrated or added_count > 0 or removed_num > 0:
                    self._migrated_from_legacy = False

            if added_count > 0 or removed_num > 0 or migrated or (succeeded and scan_complete):
                meta = _write_vid_index_meta(
                    huge_settings.graph_name,
                    huge_settings.graph_space,
                    total_vids=len(self.vid_index.get_all_properties()),
                    added_count=added_count,
                    removed_count=removed_num,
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
