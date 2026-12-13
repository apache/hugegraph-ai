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
from typing import Any, Dict

from tqdm import tqdm

from hugegraph_llm.config import huge_settings
from hugegraph_llm.indices.vector_index.base import VectorStoreBase
from hugegraph_llm.models.embeddings.base import BaseEmbedding
from hugegraph_llm.operators.hugegraph_op.schema_manager import SchemaManager
from hugegraph_llm.utils.graph_index_migration import (
    copy_legacy_faiss_index,
    migrate_scoped_index_name,
    verify_index_provenance,
    write_index_provenance,
)
from hugegraph_llm.utils.graph_index_naming import (
    graph_index_provenance,
    graph_vids_index_name_legacy,
    graph_vids_index_names,
)
from hugegraph_llm.utils.log import log


class BuildSemanticIndex:
    def __init__(self, embedding: BaseEmbedding, vector_index: type[VectorStoreBase], graph_client_config=None):
        if graph_client_config:
            # One snapshot for the schema client, the graph name and the index
            # key, so a concurrent /config/graph update cannot mix targets.
            self.graph_name = graph_client_config.get("graph") or huge_settings.graph_name
            graphspace = graph_client_config.get("graphspace")
            url = graph_client_config.get("url") or huge_settings.graph_url
        else:
            self.graph_name = huge_settings.graph_name
            graphspace = huge_settings.graph_space
            url = huge_settings.graph_url
        index_names = graph_vids_index_names(self.graph_name, graphspace, url)
        self.provenance = graph_index_provenance(self.graph_name, graphspace, url)
        migrate_scoped_index_name(
            graph_vids_index_name_legacy(self.graph_name, graphspace, url),
            index_names[0],
            self.provenance,
        )
        copy_legacy_faiss_index(
            vector_index,
            index_names[0],
            index_names[1],
            self.provenance,
            verified_target=huge_settings.graph_index_legacy_adoption_target,
        )
        self.index_name = index_names[0]
        if not verify_index_provenance(self.index_name, self.provenance):
            raise RuntimeError(f"Index {self.index_name} belongs to a different target")
        self.vid_index = vector_index.from_name(embedding.get_embedding_dim(), self.index_name, "graph_vids")
        write_index_provenance(self.index_name, self.provenance)
        self.embedding = embedding
        self.sm = SchemaManager(self.graph_name, connection=graph_client_config)

    def _extract_names(self, vertices: list[str]) -> list[str]:
        return [v.split(":")[1] for v in vertices]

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
        removed_vids = set(past_vids) - set(present_vids)
        removed_num = self.vid_index.remove(removed_vids)
        added_vids = list(set(present_vids) - set(past_vids))

        if added_vids:
            vids_to_process = self._extract_names(added_vids) if all_pk_flag else added_vids
            added_embeddings = asyncio.run(self._get_embeddings_parallel(vids_to_process))
            log.info("Building vector index for %s vertices...", len(added_vids))
            self.vid_index.add(added_embeddings, added_vids)

        if removed_num or added_vids:
            self.vid_index.save_index_by_name(self.index_name, "graph_vids")
            write_index_provenance(self.index_name, self.provenance)
        else:
            log.debug("No vertex index changes to save.")
        context.update(
            {
                "removed_vid_vector_num": removed_num,
                "added_vid_vector_num": len(added_vids),
            }
        )
        return context
