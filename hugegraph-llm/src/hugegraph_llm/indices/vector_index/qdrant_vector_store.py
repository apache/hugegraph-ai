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

import hashlib
import re
import uuid
from typing import Any, Dict, List, Set, Union

from qdrant_client import QdrantClient  # pylint: disable=import-error
from qdrant_client.http import models  # pylint: disable=import-error

from hugegraph_llm.config import index_settings
from hugegraph_llm.indices.vector_index.base import VectorDimensionMismatch, VectorStoreBase
from hugegraph_llm.utils.log import log

COLLECTION_NAME_PREFIX = "hugegraph_llm_"
_VALID_QDRANT_CHARS = re.compile(r"^[A-Za-z0-9_.-]+$")


def _sanitize_collection_name(*name: str) -> str:
    raw = "_".join(name)
    max_body = 255 - len(COLLECTION_NAME_PREFIX)
    if _VALID_QDRANT_CHARS.fullmatch(raw) and len(raw) <= max_body:
        return raw
    encoded = re.sub(r"[^A-Za-z0-9_.-]", lambda m: f"_x{ord(m.group(0)):02x}_", raw)
    # Include a structured tuple digest whenever escaping or truncation occurs so
    # escaped names (e.g. 'a/b' -> 'a_x2f_b') never collide with literal names
    # and truncated names preserve trailing physical-target fingerprints.
    framed = "|".join(f"{len(seg)}:{seg}" for seg in name)
    digest = hashlib.sha256(framed.encode("utf-8")).hexdigest()[:16]
    prefix = encoded[: max_body - 17] if len(encoded) + 17 > max_body else encoded
    return f"{prefix}_{digest}"


class QdrantVectorIndex(VectorStoreBase):
    def __init__(
        self,
        name: str,
        host: str,
        port: int,
        api_key=None,
        embed_dim: int = 1024,
        *,
        read_only: bool = False,
    ):
        self.embed_dim = embed_dim
        self.host = host
        self.port = port
        self.name = COLLECTION_NAME_PREFIX + name
        self.client = QdrantClient(host=host, port=port, api_key=api_key)
        collections = self.client.get_collections().collections
        collection_names = [collection.name for collection in collections]
        if self.name not in collection_names:
            if read_only:
                raise FileNotFoundError(f"Qdrant collection '{self.name}' does not exist")
            self._create_collection()
        else:
            collection_info = self.client.get_collection(self.name)
            existing_dim = collection_info.config.params.vectors.size  # type: ignore
            if existing_dim != self.embed_dim:
                if read_only:
                    raise VectorDimensionMismatch(
                        f"Qdrant collection '{self.name}' dimension mismatch: {existing_dim} != {self.embed_dim}"
                    )
                log.debug(
                    "Qdrant collection '%s' dimension mismatch: %d != %d. Recreating.",
                    self.name,
                    existing_dim,
                    self.embed_dim,
                )
                self.client.delete_collection(self.name)
                self._create_collection()

    def _create_collection(self):
        """Create a new collection in Qdrant."""
        self.client.create_collection(
            collection_name=self.name,
            vectors_config=models.VectorParams(size=self.embed_dim, distance=models.Distance.COSINE),
        )
        log.info("Created Qdrant collection '%s'", self.name)

    def save_index_by_name(self, *name: str):
        # nothing to do when qdrant
        pass

    def add(self, vectors: List[List[float]], props: List[Any]):
        if len(vectors) == 0:
            return

        points = []

        for vector, prop in zip(vectors, props, strict=False):
            # Use UUID to ensure unique point IDs across multiple add operations
            # This prevents data loss from ID collisions
            points.append(
                models.PointStruct(
                    id=str(uuid.uuid4()),
                    vector=vector,
                    payload={"property": prop},
                )
            )

        self.client.upsert(collection_name=self.name, points=points, wait=True)

    def remove(self, props: Union[Set[Any], List[Any]]) -> int:
        if isinstance(props, list):
            props = set(props)

        remove_num = 0

        for prop in props:
            serialized_prop = prop
            search_result = self.client.scroll(
                collection_name=self.name,
                scroll_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="property",
                            match=models.MatchValue(value=serialized_prop),
                        )
                    ]
                ),
                limit=1000,
            )
            if search_result and search_result[0]:
                point_ids = [point.id for point in search_result[0]]

                if point_ids:
                    _ = self.client.delete(
                        collection_name=self.name,
                        points_selector=models.PointIdsList(points=point_ids),
                        wait=True,
                    )
                    remove_num += len(point_ids)

        return remove_num

    def search(self, query_vector: List[float], top_k: int = 5, dis_threshold: float = 0.9):
        search_result = self.client.query_points(
            collection_name=self.name,
            query=query_vector,
            limit=top_k,
        ).points

        result_properties = []

        for hit in search_result:
            distance = 1.0 - hit.score
            if distance < dis_threshold:
                if hit.payload is not None:
                    result_properties.append(hit.payload.get("property"))
                    log.debug("[✓] Add valid distance %s to results.", distance)
                else:
                    log.debug("[x] Hit payload is None, skipping.")
            else:
                log.debug(
                    "[x] Distance %s >= threshold %s, ignore this result.",
                    distance,
                    dis_threshold,
                )

        return result_properties

    def get_all_properties(self) -> list[str]:
        all_properties = []
        offset = None
        page_size = 100
        while True:
            scroll_result = self.client.scroll(
                collection_name=self.name,
                offset=offset,
                limit=page_size,
                with_payload=True,
                with_vectors=False,
            )

            points, next_offset = scroll_result

            for point in points:
                payload = point.payload
                if payload and "property" in payload:
                    all_properties.append(payload["property"])

            if next_offset is None or not points:
                break

            offset = next_offset

        return all_properties

    def get_vector_index_info(self) -> Dict:
        collection_info = self.client.get_collection(self.name)
        points_count = collection_info.points_count
        embed_dim = collection_info.config.params.vectors.size  # type: ignore

        all_properties = self.get_all_properties()
        return {
            "embed_dim": embed_dim,
            "vector_info": {
                "chunk_vector_num": points_count,
                "graph_vid_vector_num": points_count,
                "graph_properties_vector_num": len(all_properties),
            },
        }

    @staticmethod
    def clean(*name: str):
        name_str = _sanitize_collection_name(*name)
        client = QdrantClient(
            host=index_settings.qdrant_host,
            port=index_settings.qdrant_port,
            api_key=index_settings.qdrant_api_key,
        )
        collections = client.get_collections().collections
        collection_names = [collection.name for collection in collections]
        name_str = COLLECTION_NAME_PREFIX + name_str
        if name_str in collection_names:
            client.delete_collection(collection_name=name_str)

    @staticmethod
    def from_name(embed_dim: int, *name: str, read_only: bool = False) -> "QdrantVectorIndex":
        assert index_settings.qdrant_host, "Qdrant host is not configured"
        name_str = _sanitize_collection_name(*name)
        return QdrantVectorIndex(
            name=name_str,
            host=index_settings.qdrant_host,
            port=index_settings.qdrant_port,
            embed_dim=embed_dim,
            api_key=index_settings.qdrant_api_key,
            read_only=read_only,
        )

    @staticmethod
    def exist(*name: str) -> bool:
        name_str = _sanitize_collection_name(*name)
        client = QdrantClient(
            host=index_settings.qdrant_host,
            port=index_settings.qdrant_port,
            api_key=index_settings.qdrant_api_key,
        )
        collections = client.get_collections().collections
        collection_names = [collection.name for collection in collections]
        name_str = COLLECTION_NAME_PREFIX + name_str
        return name_str in collection_names
