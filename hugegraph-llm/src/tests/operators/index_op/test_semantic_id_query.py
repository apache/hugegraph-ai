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

# pylint: disable=unused-argument,unused-variable

import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from hugegraph_llm.operators.index_op.semantic_id_query import SemanticIdQuery
from tests.utils.mock import MockEmbedding


class MockVectorStore:
    """Mock VectorStore for testing"""

    def __init__(self):
        self.search = MagicMock()

    @classmethod
    def from_name(cls, dim, *name, read_only=False):
        return cls()


class MockPyHugeClient:
    """Mock PyHugeClient for testing"""

    def __init__(self, *args, **kwargs):
        self._schema = MagicMock()
        self._schema.get_vertex_labels.return_value = ["person", "movie"]
        self._gremlin = MagicMock()
        self._gremlin.exec.return_value = {
            "data": [
                {"id": "1:keyword1", "properties": {"name": "keyword1"}},
                {"id": "2:keyword2", "properties": {"name": "keyword2"}},
            ]
        }

    def schema(self):
        return self._schema

    def gremlin(self):
        return self._gremlin


class TestSemanticIdQuery(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.embedding = MockEmbedding()
        self.mock_vector_store_class = MockVectorStore

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_init(self, mock_settings, mock_resource_path):
        # Configure mocks
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_url = "http://127.0.0.1:8080"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(
                self.embedding,
                self.mock_vector_store_class,  # Pass the vector_index parameter.
                by="query",
                topk_per_query=3,
            )

            # Verify the instance was initialized correctly
            self.assertEqual(query.embedding, self.embedding)
            self.assertEqual(query.by, "query")
            self.assertEqual(query.topk_per_query, 3)
            self.assertIsInstance(query.vector_index, MockVectorStore)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_run_by_query(self, mock_settings, mock_resource_path):
        # Configure mocks
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_url = "http://127.0.0.1:8080"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        context = {"query": "query1"}

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="query", topk_per_query=2)

            # Mock the search result
            query.vector_index.search.return_value = ["1:vid1", "2:vid2"]

            result_context = query.run(context)

            # Verify the results
            self.assertIn("match_vids", result_context)
            self.assertEqual(set(result_context["match_vids"]), {"1:vid1", "2:vid2"})

            # Verify the search was called
            query.vector_index.search.assert_called_once_with([1.0, 0.0, 0.0, 0.0], top_k=2)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_run_by_keywords_with_exact_match(self, mock_settings, mock_resource_path):
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_url = "http://127.0.0.1:8080"
        mock_settings.topk_per_keyword = 2
        mock_settings.vector_dis_threshold = 1.5

        context = {"keywords": ["keyword1", "keyword2"]}

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords", topk_per_keyword=2)

            result_context = query.run(context)

            # Should find exact matches from the mock client
            self.assertIn("match_vids", result_context)
            expected_vids = {"1:keyword1", "2:keyword2"}
            self.assertTrue(expected_vids.issubset(set(result_context["match_vids"])))

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_run_with_empty_keywords(self, mock_settings, mock_resource_path):
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_url = "http://127.0.0.1:8080"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        context = {"keywords": []}

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")

            result_context = query.run(context)

            self.assertIn("match_vids", result_context)
            self.assertEqual(result_context["match_vids"], [])

            # Verify search was not called for empty keywords
            query.vector_index.search.assert_not_called()

    def test_ignores_unowned_legacy_index_and_url_mismatch_without_creating_index(self):
        from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _write_vid_index_meta,
            legacy_vid_index_name_parts,
            vid_index_name_parts,
        )

        mock_settings = MagicMock()
        mock_settings.graph_name = "app_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_url = "http://server-a:8080"
        mock_settings.topk_per_keyword = 2
        mock_settings.vector_dis_threshold = 1.5

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.test_dir),
            patch("hugegraph_llm.operators.index_op.build_semantic_index.resource_path", self.test_dir),
            patch("hugegraph_llm.operators.index_op.build_semantic_index.huge_settings", mock_settings),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path", self.test_dir),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings", mock_settings),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient),
        ):
            # Unowned legacy (graph_name, "graph_vids") exists on disk.
            legacy_parts = legacy_vid_index_name_parts("app_graph")
            legacy_index = FaissVectorIndex(4)
            legacy_index.add([[1.0, 0.0, 0.0, 0.0]], ["1:legacy_secret"])
            legacy_index.save_index_by_name(*legacy_parts)

            for space in ("DEFAULT", "tenant_a"):
                mock_settings.graph_space = space
                canonical_parts = vid_index_name_parts("app_graph", space)
                query = SemanticIdQuery(self.embedding, FaissVectorIndex, by="query", topk_per_query=5)
                self.assertIsNone(query.vector_index)
                self.assertEqual(query.run({"query": "query1"})["match_vids"], [])
                self.assertFalse(FaissVectorIndex.exist(*canonical_parts))

            # Verified canonical index for server-a works, then fails closed after graph_url switch.
            mock_settings.graph_space = "DEFAULT"
            canonical_parts = vid_index_name_parts("app_graph", "DEFAULT")
            canonical_index = FaissVectorIndex(4)
            canonical_index.add([[1.0, 0.0, 0.0, 0.0]], ["1:owned_vid"])
            canonical_index.save_index_by_name(*canonical_parts)
            _write_vid_index_meta(
                "app_graph",
                "DEFAULT",
                total_vids=1,
                added_count=1,
                removed_count=0,
                graph_url="http://server-a:8080",
                backend="FaissVectorIndex",
                embed_dim=4,
            )

            ok_query = SemanticIdQuery(self.embedding, FaissVectorIndex, by="query", topk_per_query=5)
            self.assertIsNotNone(ok_query.vector_index)
            self.assertEqual(ok_query.run({"query": "query1"})["match_vids"], ["1:owned_vid"])

            mock_settings.graph_url = "http://server-b:8080"
            switched_query = SemanticIdQuery(self.embedding, FaissVectorIndex, by="query", topk_per_query=5)
            self.assertIsNone(switched_query.vector_index)
            self.assertEqual(switched_query.run({"query": "query1"})["match_vids"], [])
