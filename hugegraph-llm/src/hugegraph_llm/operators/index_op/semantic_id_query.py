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
import os
from typing import Any, Dict, List, Literal, Optional, Tuple

from pyhugegraph.client import PyHugeClient

from hugegraph_llm.config import huge_settings, resource_path
from hugegraph_llm.indices.vector_index.base import VectorStoreBase
from hugegraph_llm.models.embeddings.base import BaseEmbedding
from hugegraph_llm.utils.log import log


class SemanticIdQuery:
    ID_QUERY_TEMPL = "g.V({vids_str}).limit(8)"

    def __init__(
        self,
        embedding: BaseEmbedding,
        vector_index: type[VectorStoreBase],
        by: Literal["query", "keywords"] = "keywords",
        topk_per_query: int = 10,
        topk_per_keyword: int = huge_settings.topk_per_keyword,
        vector_dis_threshold: float = huge_settings.vector_dis_threshold,
        graph_client_config: Optional[Dict[str, Any]] = None,
    ):
        if graph_client_config:
            graph_name = graph_client_config.get("graph") or huge_settings.graph_name
            url = graph_client_config.get("url") or huge_settings.graph_url
            user = graph_client_config.get("user", huge_settings.graph_user)
            pwd = graph_client_config.get("pwd", huge_settings.graph_pwd)
            graphspace = graph_client_config.get("graphspace")
        else:
            graph_name = huge_settings.graph_name
            url = huge_settings.graph_url
            user = huge_settings.graph_user
            pwd = huge_settings.graph_pwd
            graphspace = huge_settings.graph_space
        index_key = self._index_key(graph_name, graphspace, url)
        self.index_dir = str(os.path.join(resource_path, index_key, "graph_vids"))
        self.vector_index = vector_index.from_name(embedding.get_embedding_dim(), index_key, "graph_vids")
        self.embedding = embedding
        self.by = by
        self.topk_per_query = topk_per_query
        self.topk_per_keyword = topk_per_keyword
        self.vector_dis_threshold = vector_dis_threshold
        self._client = PyHugeClient(
            url=url,
            graph=graph_name,
            user=user,
            pwd=pwd,
            graphspace=graphspace,
        )

    @staticmethod
    def _index_key(graph_name: str, graphspace: Optional[str], url: str) -> str:
        """Keep legacy indexes for the default target, scope others by target."""
        space = str(graphspace or "").strip() or "DEFAULT"
        server = SemanticIdQuery._normalize_server(str(url or ""))
        global_server = SemanticIdQuery._normalize_server(str(huge_settings.graph_url or ""))
        if space == "DEFAULT" and server == global_server:
            return graph_name
        target = space + "|" + server
        return f"{graph_name}_{hashlib.md5(target.encode()).hexdigest()[:8]}"

    @staticmethod
    def _normalize_server(url: str) -> str:
        value = str(url or "").strip().lower()
        if "://" in value:
            value = value.split("://", 1)[1]
        return value.split("/", 1)[0]

    def _exact_match_vids(self, keywords: List[str]) -> Tuple[List[str], List[str]]:
        assert keywords, "keywords can't be empty, please check the logic"
        # TODO: we should add a global GraphSchemaCache to avoid calling the server every time
        vertex_label_num = len(self._client.schema().get_vertex_labels())
        possible_vids = set(keywords)
        for i in range(vertex_label_num):
            possible_vids.update([f"{i + 1}:{keyword}" for keyword in keywords])

        vids_str = ",".join([f"'{vid}'" for vid in possible_vids])
        resp = self._client.gremlin().exec(SemanticIdQuery.ID_QUERY_TEMPL.format(vids_str=vids_str))
        searched_vids = [v["id"] for v in resp["data"]]

        unsearched_keywords = set(keywords)
        for vid in searched_vids:
            for keyword in unsearched_keywords:
                if keyword in vid:
                    unsearched_keywords.remove(keyword)
                    break
        return searched_vids, list(unsearched_keywords)

    def _fuzzy_match_vids(self, keywords: List[str]) -> List[str]:
        fuzzy_match_result = []
        for keyword in keywords:
            keyword_vector = self.embedding.get_text_embedding(keyword)
            results = self.vector_index.search(
                keyword_vector,
                top_k=self.topk_per_keyword,
                dis_threshold=float(self.vector_dis_threshold),
            )
            if results:
                fuzzy_match_result.extend(results[: self.topk_per_keyword])
        return fuzzy_match_result

    def run(self, context: Dict[str, Any]) -> Dict[str, Any]:
        graph_query_list = set()
        if self.by == "query":
            query = context["query"]
            query_vector = self.embedding.get_text_embedding(query)
            results = self.vector_index.search(query_vector, top_k=self.topk_per_query)
            if results:
                graph_query_list.update(results[: self.topk_per_query])
        else:  # by keywords
            keywords = context.get("keywords", [])
            if not keywords:
                context["match_vids"] = []
                return context

            exact_match_vids, unmatched_vids = self._exact_match_vids(keywords)
            graph_query_list.update(exact_match_vids)
            fuzzy_match_vids = self._fuzzy_match_vids(unmatched_vids)
            log.debug("Fuzzy match vids: %s", fuzzy_match_vids)
            graph_query_list.update(fuzzy_match_vids)
        context["match_vids"] = list(graph_query_list)
        return context
