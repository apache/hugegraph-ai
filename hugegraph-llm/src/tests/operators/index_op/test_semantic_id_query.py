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
import threading
import unittest
from unittest.mock import MagicMock, patch

from hugegraph_llm.operators.index_op.semantic_id_query import SemanticIdQuery
from tests.utils.mock import MockEmbedding


class MockVectorStore:
    """Mock VectorStore for testing"""

    def __init__(self):
        self.search = MagicMock()

    @classmethod
    def from_name(cls, dim, graph_name, index_name):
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
        SemanticIdQuery.clear_vertex_label_count_cache()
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

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_hit_and_ttl_expiry(self, mock_settings, mock_resource_path, mock_monotonic):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")

            # First call populates cache
            mock_monotonic.return_value = 100.0
            self.assertEqual(query._get_vertex_label_count(), 2)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 1)

            # Second call within TTL hits cache
            mock_monotonic.return_value = 104.0
            self.assertEqual(query._get_vertex_label_count(), 2)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 1)

            # Third call after TTL expiry refetches
            query._client.schema().get_vertex_labels.return_value = ["person", "movie", "book"]
            mock_monotonic.return_value = 106.0
            self.assertEqual(query._get_vertex_label_count(), 3)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 2)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_separate_graph_keys(self, mock_settings, mock_resource_path, mock_monotonic):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            mock_settings.graph_name = "graph_a"
            q_a = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_a._client.schema().get_vertex_labels.return_value = ["person"]
            self.assertEqual(q_a._get_vertex_label_count(), 1)

            mock_settings.graph_name = "graph_b"
            q_b = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_b._client.schema().get_vertex_labels.return_value = ["person", "movie", "book", "tag"]
            self.assertEqual(q_b._get_vertex_label_count(), 4)

            self.assertEqual(q_a._client.schema().get_vertex_labels.call_count, 1)
            self.assertEqual(q_b._client.schema().get_vertex_labels.call_count, 1)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_clear_vertex_label_count_cache(self, mock_settings, mock_resource_path, mock_monotonic):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            self.assertEqual(query._get_vertex_label_count(), 2)

            SemanticIdQuery.clear_vertex_label_count_cache()
            query._client.schema().get_vertex_labels.return_value = ["person", "movie", "book"]
            self.assertEqual(query._get_vertex_label_count(), 3)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 2)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_key_snapshot(self, mock_settings, mock_resource_path, mock_monotonic):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_user = "user_a"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            mock_settings.graph_name = "graph_a"
            q_a = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_a._client.schema().get_vertex_labels.return_value = ["person"]

            # Mutate global settings to graph_b after q_a is constructed
            mock_settings.graph_name = "graph_b"
            q_b = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_b._client.schema().get_vertex_labels.return_value = ["person", "movie", "book", "tag"]

            # q_a must still read/write under graph_a's key, not graph_b's
            self.assertEqual(q_a._get_vertex_label_count(), 1)
            self.assertEqual(q_b._get_vertex_label_count(), 4)
            self.assertIn(
                ("http://localhost:8080", "graph_a", "DEFAULT", "user_a"), SemanticIdQuery._vertex_label_count_cache
            )
            self.assertIn(
                ("http://localhost:8080", "graph_b", "DEFAULT", "user_a"), SemanticIdQuery._vertex_label_count_cache
            )

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_no_stale_write_after_invalidation(
        self, mock_settings, mock_resource_path, mock_monotonic
    ):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        fetch_started = threading.Event()
        allow_finish = threading.Event()
        results = []

        def slow_get_vertex_labels():
            fetch_started.set()
            allow_finish.wait(timeout=5.0)
            return ["person"]

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            query._client.schema().get_vertex_labels.side_effect = slow_get_vertex_labels

            worker = threading.Thread(target=lambda: results.append(query._get_vertex_label_count()))
            worker.start()

            # Wait until the in-flight fetch has started, then invalidate the cache
            self.assertTrue(fetch_started.wait(timeout=5.0))
            SemanticIdQuery.clear_vertex_label_count_cache()
            allow_finish.set()
            worker.join(timeout=5.0)

            self.assertEqual(results, [1])

            # The stale in-flight fetch must not have repopulated the cache
            query._client.schema().get_vertex_labels.side_effect = None
            query._client.schema().get_vertex_labels.return_value = ["person", "movie", "book"]
            self.assertEqual(query._get_vertex_label_count(), 3)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 2)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_scoped_by_user(self, mock_settings, mock_resource_path, mock_monotonic):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        with patch("os.path.join", return_value=self.test_dir):
            mock_settings.graph_user = "restricted_user"
            q_restricted = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_restricted._client.schema().get_vertex_labels.return_value = ["person"]

            mock_settings.graph_user = "admin_user"
            q_admin = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            q_admin._client.schema().get_vertex_labels.return_value = ["person", "movie", "book"]

            self.assertEqual(q_restricted._get_vertex_label_count(), 1)
            self.assertEqual(q_admin._get_vertex_label_count(), 3)
            self.assertEqual(q_restricted._client.schema().get_vertex_labels.call_count, 1)
            self.assertEqual(q_admin._client.schema().get_vertex_labels.call_count, 1)

    @patch("hugegraph_llm.operators.index_op.semantic_id_query.time.monotonic", return_value=10.0)
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings")
    @patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient", new=MockPyHugeClient)
    def test_vertex_label_count_cache_out_of_order_fetch_does_not_overwrite_newer(
        self, mock_settings, mock_resource_path, mock_monotonic
    ):
        mock_settings.graph_url = "http://localhost:8080"
        mock_settings.graph_name = "test_graph"
        mock_settings.graph_space = "DEFAULT"
        mock_settings.graph_user = "admin_user"
        mock_settings.topk_per_keyword = 5
        mock_settings.vector_dis_threshold = 1.5

        first_started = threading.Event()
        allow_first_finish = threading.Event()
        results = []

        def fake_get_vertex_labels():
            if not first_started.is_set():
                first_started.set()
                allow_first_finish.wait(timeout=5.0)
                return ["person"]  # older, delayed response (count=1)
            return ["person", "movie"]  # newer response (count=2)

        with patch("os.path.join", return_value=self.test_dir):
            query = SemanticIdQuery(self.embedding, self.mock_vector_store_class, by="keywords")
            query._client.schema().get_vertex_labels.side_effect = fake_get_vertex_labels

            older_worker = threading.Thread(target=lambda: results.append(query._get_vertex_label_count()))
            older_worker.start()

            self.assertTrue(first_started.wait(timeout=5.0))
            # Newer request starts and finishes while older request is still in-flight
            self.assertEqual(query._get_vertex_label_count(), 2)
            allow_first_finish.set()
            older_worker.join(timeout=5.0)

            self.assertEqual(results, [1])
            # Cache must retain the newer count (2), not the delayed older count (1)
            self.assertEqual(query._get_vertex_label_count(), 2)
            self.assertEqual(query._client.schema().get_vertex_labels.call_count, 2)
