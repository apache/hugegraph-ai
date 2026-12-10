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

# pylint: disable=protected-access

import asyncio
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from hugegraph_llm.indices.vector_index.base import VectorStoreBase
from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
from hugegraph_llm.models.embeddings.base import BaseEmbedding
from hugegraph_llm.operators.index_op.build_semantic_index import BuildSemanticIndex


class TestBuildSemanticIndex(unittest.TestCase):
    def setUp(self):
        # Create a mock embedding model
        self.mock_embedding = MagicMock(spec=BaseEmbedding)
        self.mock_embedding.get_embedding_dim.return_value = 384
        self.mock_embedding.get_texts_embeddings.return_value = [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]

        # Create a temporary directory for testing
        self.temp_dir = tempfile.mkdtemp()

        # Mock huge_settings and resource_path
        self.patcher1 = patch("hugegraph_llm.operators.index_op.build_semantic_index.huge_settings")
        self.mock_settings = self.patcher1.start()
        self.mock_settings.graph_name = "test_graph"
        self.mock_settings.graph_space = None
        self.patcher_res = patch("hugegraph_llm.operators.index_op.build_semantic_index.resource_path", self.temp_dir)
        self.patcher_res.start()

        # Mock VectorStoreBase and its subclass
        self.mock_vector_store = MagicMock(spec=VectorStoreBase)
        self.mock_vector_store.get_all_properties.return_value = ["vertex1", "vertex2"]
        self.mock_vector_store.remove.return_value = 0
        self.mock_vector_store.add.return_value = None
        self.mock_vector_store.save_index_by_name.return_value = None

        # Mock the vector store class
        self.mock_vector_store_class = MagicMock()
        self.mock_vector_store_class.from_name.return_value = self.mock_vector_store

        # Mock SchemaManager
        self.patcher2 = patch("hugegraph_llm.operators.index_op.build_semantic_index.SchemaManager")
        self.mock_schema_manager_class = self.patcher2.start()
        self.mock_schema_manager = MagicMock()
        self.mock_schema_manager_class.return_value = self.mock_schema_manager
        self.mock_schema_manager.schema.get_schema.return_value = {
            "vertexlabels": [{"id_strategy": "PRIMARY_KEY"}, {"id_strategy": "PRIMARY_KEY"}]
        }

    def tearDown(self):
        # Remove the temporary directory
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

        # Stop the patchers
        self.patcher_res.stop()
        self.patcher1.stop()
        self.patcher2.stop()

    def test_init(self):
        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Check if the embedding and vector store are set correctly
        self.assertEqual(builder.embedding, self.mock_embedding)
        self.assertEqual(builder.vid_index, self.mock_vector_store)

        # Verify from_name was called with correct parameters
        self.mock_vector_store_class.from_name.assert_called_once_with(384, "test_graph", "graph_vids")

    def test_extract_names(self):
        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Test _extract_names method
        vertices = ["label1:name1", "label2:name2", "label3:name3"]
        result = builder._extract_names(vertices)

        # Check if the names are extracted correctly
        self.assertEqual(result, ["name1", "name2", "name3"])

    def test_get_embeddings_parallel(self):
        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Test data
        vids = ["vid1", "vid2", "vid3"]

        # Run the async method
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(builder._get_embeddings_parallel(vids))
            # The result should be flattened from batches
            self.assertIsInstance(result, list)
            # Should call get_texts_embeddings at least once
            self.mock_embedding.get_texts_embeddings.assert_called()
        finally:
            loop.close()

    def test_get_embeddings_parallel_empty(self):
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        self.assertEqual(asyncio.run(builder._get_embeddings_parallel([])), [])
        self.mock_embedding.get_texts_embeddings.assert_not_called()

    def test_get_embeddings_parallel_propagates_errors(self):
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)
        self.mock_embedding.get_texts_embeddings.side_effect = RuntimeError("embedding failed")

        with self.assertRaisesRegex(RuntimeError, "embedding failed"):
            asyncio.run(builder._get_embeddings_parallel(["vid1"]))

    def test_run_preserves_embedding_alignment_across_batches(self):
        vertices = [f"person:vid{i}" for i in range(1001)]
        self.mock_embedding.get_embedding_dim.return_value = 1

        for strategy in ("PRIMARY_KEY", "CUSTOMIZE"):
            with self.subTest(strategy=strategy):
                self.mock_settings.graph_name = os.path.join(self.temp_dir, strategy)
                self.mock_schema_manager.schema.get_schema.return_value = {"vertexlabels": [{"id_strategy": strategy}]}
                second_batch_completed = threading.Event()

                def embed_batch(batch):
                    if len(batch) == 1000:
                        if not second_batch_completed.wait(timeout=5):
                            raise RuntimeError("The second batch did not complete")
                    return [[float(vid.rsplit("vid", 1)[1])] for vid in batch]

                self.mock_embedding.get_texts_embeddings.side_effect = embed_batch
                builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)

                with patch("hugegraph_llm.operators.index_op.build_semantic_index.tqdm") as mock_tqdm:
                    progress = mock_tqdm.return_value.__enter__.return_value
                    # Release the first batch only after the second batch reports completion.
                    progress.update.side_effect = lambda _: second_batch_completed.set()
                    result = builder.run({"vertices": vertices})

                self.assertEqual(result["added_vid_vector_num"], len(vertices))
                self.assertEqual(progress.update.call_count, 2)
                loaded_index = FaissVectorIndex.from_name(1, self.mock_settings.graph_name, "graph_vids")
                for i in (0, 500, 1000):
                    self.assertEqual(loaded_index.search([float(i)], top_k=1), [f"person:vid{i}"])

    def test_run_with_primary_key_strategy(self):
        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Mock _get_embeddings_parallel to avoid async complexity in test.
        # MagicMock (not the auto-AsyncMock): the mocked asyncio.run discards the call's
        # result, so a mock coroutine would be left un-awaited behind.
        with patch.object(builder, '_get_embeddings_parallel', new_callable=MagicMock) as mock_get_embeddings:
            mock_get_embeddings.return_value = [[0.1, 0.2], [0.3, 0.4]]

            # Create a context with new vertices
            context = {"vertices": ["label1:vertex3", "label2:vertex4"]}

            # Run the builder
            with patch('asyncio.run', return_value=[[0.1, 0.2], [0.3, 0.4]]):
                result = builder.run(context)

            # Check if the context is updated correctly
            self.assertEqual(result["vertices"], ["label1:vertex3", "label2:vertex4"])
            self.assertEqual(result["removed_vid_vector_num"], 0)
            self.assertEqual(result["added_vid_vector_num"], 2)
            self.assertEqual(result["index_generation"], 1)
            self.assertIsNotNone(result["refreshed_at"])

            # Verify that add and save_index_by_name were called
            self.mock_vector_store.add.assert_called_once()
            self.mock_vector_store.save_index_by_name.assert_called_once_with("test_graph", "graph_vids")

    def test_run_without_primary_key_strategy(self):
        # Change schema to non-PRIMARY_KEY strategy
        self.mock_schema_manager.schema.get_schema.return_value = {
            "vertexlabels": [{"id_strategy": "AUTOMATIC"}, {"id_strategy": "CUSTOMIZE"}]
        }

        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Mock _get_embeddings_parallel (MagicMock, same reason as above)
        with patch.object(builder, '_get_embeddings_parallel', new_callable=MagicMock) as mock_get_embeddings:
            mock_get_embeddings.return_value = [[0.1, 0.2], [0.3, 0.4]]

            # Create a context with new vertices
            context = {"vertices": ["vertex3", "vertex4"]}

            # Run the builder
            with patch('asyncio.run', return_value=[[0.1, 0.2], [0.3, 0.4]]):
                result = builder.run(context)

            # Check if the context is updated correctly
            self.assertEqual(result["vertices"], ["vertex3", "vertex4"])
            self.assertEqual(result["removed_vid_vector_num"], 0)
            self.assertEqual(result["added_vid_vector_num"], 2)
            self.assertEqual(result["index_generation"], 1)
            self.assertIsNotNone(result["refreshed_at"])

    def test_run_with_no_new_vertices(self):
        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Create a context with vertices that are already in the index
        context = {"vertices": ["vertex1", "vertex2"], "vid_scan_complete": True}

        # Run the builder
        result = builder.run(context)

        # Check if add and save_index_by_name were not called
        self.mock_vector_store.add.assert_not_called()
        self.mock_vector_store.save_index_by_name.assert_not_called()

        # Check if the context is updated correctly
        self.assertEqual(result["vertices"], ["vertex1", "vertex2"])
        self.assertEqual(result["removed_vid_vector_num"], 0)
        self.assertEqual(result["added_vid_vector_num"], 0)
        self.assertEqual(result["index_generation"], 1)
        self.assertIsNotNone(result["refreshed_at"])

    def test_run_with_removed_vertices(self):
        # Set up existing vertices that are not in the new context
        self.mock_vector_store.get_all_properties.return_value = ["vertex1", "vertex2", "vertex3"]
        self.mock_vector_store.remove.return_value = 1  # One vertex removed

        # Create a builder
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        # Create a context with fewer vertices (vertex3 will be removed)
        context = {"vertices": ["vertex1", "vertex2"], "vid_scan_complete": True}

        # Run the builder
        result = builder.run(context)

        # Check if remove was called
        self.mock_vector_store.remove.assert_called_once()

        # Check if the context is updated correctly
        self.assertEqual(result["vertices"], ["vertex1", "vertex2"])
        self.assertEqual(result["removed_vid_vector_num"], 1)
        self.assertEqual(result["added_vid_vector_num"], 0)
        self.assertEqual(result["index_generation"], 1)
        self.assertIsNotNone(result["refreshed_at"])

    def test_run_skips_deletion_when_vid_scan_unproven(self):
        self.mock_vector_store.get_all_properties.return_value = ["vertex1", "vertex2", "vertex3"]
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        result = builder.run({"vertices": ["vertex1", "vertex2"]})

        self.mock_vector_store.remove.assert_not_called()
        self.assertEqual(result["removed_vid_vector_num"], 0)
        self.assertNotIn("index_generation", result)

    def test_run_skips_deletion_when_vid_scan_incomplete(self):
        self.mock_vector_store.get_all_properties.return_value = ["vertex1", "vertex2", "vertex3"]
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        result = builder.run(
            {
                "vertices": ["vertex1", "vertex2"],
                "vid_scan_complete": False,
                "vid_scan_incomplete_reason": "invalid_vertex_id",
            }
        )

        self.mock_vector_store.remove.assert_not_called()
        self.assertEqual(result["removed_vid_vector_num"], 0)
        self.assertNotIn("index_generation", result)

    def test_run_processes_large_added_vids_in_bounded_windows(self):
        vertices = [f"person:vid{i}" for i in range(5)]
        self.mock_embedding.get_embedding_dim.return_value = 1
        self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[float(len(x))] for x in batch]
        self.mock_schema_manager.schema.get_schema.return_value = {"vertexlabels": [{"id_strategy": "CUSTOMIZE"}]}

        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)
        self.mock_vector_store.get_all_properties.return_value = []

        with patch("hugegraph_llm.operators.index_op.build_semantic_index._EMBED_WINDOW_SIZE", 2):
            result = builder.run({"vertices": vertices, "vid_scan_complete": True})

        self.assertEqual(result["added_vid_vector_num"], 5)
        self.assertEqual(self.mock_vector_store.add.call_count, 3)
        added_chunks = [len(call.args[1]) for call in self.mock_vector_store.add.call_args_list]
        self.assertEqual(added_chunks, [2, 2, 1])
        self.mock_vector_store.save_index_by_name.assert_called_once_with("test_graph", "graph_vids")

    def test_run_persists_completed_windows_on_partial_failure(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import read_vid_index_meta

        vertices = [f"person:vid{i}" for i in range(5)]
        self.mock_embedding.get_embedding_dim.return_value = 1
        self.mock_schema_manager.schema.get_schema.return_value = {"vertexlabels": [{"id_strategy": "CUSTOMIZE"}]}
        call_count = 0

        def embed_with_failure(batch):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("embedding quota exceeded")
            return [[float(i + 1)] for i in range(len(batch))]

        self.mock_embedding.get_texts_embeddings.side_effect = embed_with_failure
        with patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir):
            builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            context = {"vertices": vertices, "vid_scan_complete": True}
            with patch("hugegraph_llm.operators.index_op.build_semantic_index._EMBED_WINDOW_SIZE", 2):
                with self.assertRaisesRegex(RuntimeError, "embedding quota exceeded"):
                    builder.run(context)

            loaded_index = FaissVectorIndex.from_name(1, "test_graph", "graph_vids", read_only=True)
            self.assertEqual(len(loaded_index.get_all_properties()), 2)

        meta = read_vid_index_meta("test_graph", None)
        self.assertEqual(meta["index_generation"], 1)
        self.assertEqual(meta["added_vid_vector_num"], 2)
        self.assertEqual(meta["total_vids"], 2)
        self.assertEqual(context["added_vid_vector_num"], 2)

    def test_run_does_not_save_or_bump_meta_when_first_window_fails_without_removals(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import read_vid_index_meta

        self.mock_embedding.get_texts_embeddings.side_effect = RuntimeError("embedding service down")
        self.mock_vector_store.get_all_properties.return_value = []
        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)

        with patch("hugegraph_llm.operators.index_op.build_semantic_index._EMBED_WINDOW_SIZE", 2):
            with self.assertRaisesRegex(RuntimeError, "embedding service down"):
                builder.run({"vertices": ["vertex1", "vertex2"], "vid_scan_complete": True})

        self.mock_vector_store.save_index_by_name.assert_not_called()
        meta = read_vid_index_meta("test_graph", None)
        self.assertEqual(meta["index_generation"], 0)

    def test_run_persists_faiss_removals_without_additions(self):
        self.mock_settings.graph_name = self.temp_dir
        self.mock_embedding.get_embedding_dim.return_value = 2
        index = FaissVectorIndex(2)
        index.add([[1.0, 0.0], [0.0, 1.0]], ["1:keep", "1:remove"])
        index.save_index_by_name(self.temp_dir, "graph_vids")

        builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
        result = builder.run({"vertices": ["1:keep"], "vid_scan_complete": True})

        self.assertEqual(result["removed_vid_vector_num"], 1)
        self.assertEqual(result["added_vid_vector_num"], 0)
        self.mock_embedding.get_texts_embeddings.assert_not_called()
        reloaded = FaissVectorIndex.from_name(2, self.temp_dir, "graph_vids")
        self.assertEqual(reloaded.get_all_properties(), ["1:keep"])
        self.assertEqual(reloaded.search([0.0, 1.0], top_k=1), [])

    def test_non_default_graphspace_falls_back_to_legacy_vid_index_and_migrates(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            legacy_vid_index_name_parts,
            read_vid_index_meta,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )
        from hugegraph_llm.operators.index_op.semantic_id_query import SemanticIdQuery

        self.mock_settings.graph_name = "app_graph"
        self.mock_settings.graph_space = "tenant_a"
        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_embedding.get_text_embedding.return_value = [1.0, 0.0]

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path", self.temp_dir),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings", self.mock_settings),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient"),
        ):
            legacy_parts = legacy_vid_index_name_parts("app_graph")
            namespaced_parts = vid_index_name_parts("app_graph", "tenant_a")
            legacy_index = FaissVectorIndex(2)
            legacy_index.add([[1.0, 0.0]], ["1:alice"])
            legacy_index.save_index_by_name(*legacy_parts)

            # Before rebuild, SemanticIdQuery falls back to the legacy index instead of opening an empty one.
            self.assertEqual(
                resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", "tenant_a"),
                legacy_parts,
            )
            query_op = SemanticIdQuery(self.mock_embedding, FaissVectorIndex, by="query", topk_per_query=5)
            query_result = query_op.run({"query": "alice"})
            self.assertEqual(query_result["match_vids"], ["1:alice"])

            # Running BuildSemanticIndex migrates the legacy index to the namespaced path without re-embedding.
            builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            build_result = builder.run({"vertices": ["1:alice"], "vid_scan_complete": True})
            self.assertEqual(build_result["added_vid_vector_num"], 0)
            self.assertEqual(build_result["removed_vid_vector_num"], 0)
            self.mock_embedding.get_texts_embeddings.assert_not_called()
            self.assertTrue(FaissVectorIndex.exist(*namespaced_parts))
            self.assertEqual(
                resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", "tenant_a"),
                namespaced_parts,
            )
            meta = read_vid_index_meta("app_graph", "tenant_a")
            self.assertEqual(meta["graphspace"], "tenant_a")
            self.assertEqual(meta["index_generation"], 1)

    def test_non_default_graphspace_does_not_hijack_default_owned_legacy_index(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _write_vid_index_meta,
            legacy_vid_index_name_parts,
            resolve_existing_vid_index_parts,
        )

        with patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir):
            legacy_parts = legacy_vid_index_name_parts("shared_graph")
            default_index = FaissVectorIndex(2)
            default_index.add([[1.0, 0.0]], ["1:default_only"])
            default_index.save_index_by_name(*legacy_parts)
            _write_vid_index_meta(
                "shared_graph",
                "DEFAULT",
                total_vids=1,
                added_count=1,
                removed_count=0,
            )
            self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "shared_graph", "tenant_b"))

    def test_clean_all_graph_index_removes_legacy_index_for_non_default_graphspace(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _write_vid_index_meta,
            legacy_vid_index_name_parts,
            vid_index_name_parts,
        )
        from hugegraph_llm.utils import graph_index_utils

        self.mock_settings.graph_name = "clean_graph"
        self.mock_settings.graph_space = "tenant_c"
        legacy_parts = legacy_vid_index_name_parts("clean_graph")
        ns_parts = vid_index_name_parts("clean_graph", "tenant_c")

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir),
            patch("hugegraph_llm.config.resource_path", self.temp_dir),
            patch.object(graph_index_utils, "huge_settings", self.mock_settings),
            patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=FaissVectorIndex),
            patch.object(graph_index_utils.gr, "Info"),
        ):
            # Case 1a: unmigrated non-default graphspace (no canonical index yet) cleans unowned legacy index.
            idx = FaissVectorIndex(2)
            idx.add([[1.0, 0.0]], ["1:v1"])
            idx.save_index_by_name(*legacy_parts)
            graph_index_utils.clean_all_graph_index()
            self.assertFalse(FaissVectorIndex.exist(*legacy_parts))

            # Case 1b: migrated non-default graphspace (canonical exists) cleans ONLY canonical and preserves legacy.
            idx.save_index_by_name(*legacy_parts)
            idx.save_index_by_name(*ns_parts)
            graph_index_utils.clean_all_graph_index()
            self.assertFalse(FaissVectorIndex.exist(*ns_parts))
            self.assertTrue(FaissVectorIndex.exist(*legacy_parts))

            # Case 2: DEFAULT-owned legacy index is preserved even when canonical does not exist.
            _write_vid_index_meta("clean_graph", "DEFAULT", total_vids=1, added_count=1, removed_count=0)
            graph_index_utils.clean_all_graph_index()
            self.assertTrue(FaissVectorIndex.exist(*legacy_parts))

    def test_remote_vector_store_does_not_mutate_legacy_collection_in_place(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            legacy_vid_index_name_parts,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        self.mock_settings.graph_name = "remote_graph"
        self.mock_settings.graph_space = "tenant_r"
        opened_parts: list[tuple[str, ...]] = []
        legacy = legacy_vid_index_name_parts("remote_graph")
        canonical = vid_index_name_parts("remote_graph", "tenant_r")

        class _FakeRemoteStore(VectorStoreBase):
            @staticmethod
            def exist(*name: str) -> bool:
                return tuple(name) == legacy

            @staticmethod
            def from_name(embed_dim: int, *name: str, read_only: bool = False):
                opened_parts.append(tuple(name))
                return MagicMock(spec=VectorStoreBase)

            def add(self, vectors, props):
                pass

            def remove(self, props):
                return 0

            def search(self, query_vector, top_k, dis_threshold=0.9):
                return []

            def get_all_properties(self):
                return []

            def save_index_by_name(self, *name: str):
                pass

            def get_vector_index_info(self):
                return {}

            @staticmethod
            def clean(*name: str):
                pass

        # Read fallback still resolves legacy when unowned.
        self.assertEqual(resolve_existing_vid_index_parts(_FakeRemoteStore, "remote_graph", "tenant_r"), legacy)
        # Write builder must open canonical namespaced collection directly (never legacy in place).
        BuildSemanticIndex(self.mock_embedding, _FakeRemoteStore)
        self.assertEqual(opened_parts, [canonical])

    def test_corrupt_legacy_meta_fails_closed_and_traversal_graphspace_rejected(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            legacy_vid_index_name_parts,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        with self.assertRaises(ValueError):
            vid_index_name_parts("g", "../escape")
        with self.assertRaises(ValueError):
            vid_index_name_parts("g", "a/b")

        with patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir):
            legacy = legacy_vid_index_name_parts("corrupt_graph")
            idx = FaissVectorIndex(2)
            idx.add([[1.0, 0.0]], ["1:a"])
            idx.save_index_by_name(*legacy)
            meta_path = os.path.join(self.temp_dir, *legacy, _VID_META_FILE)
            with open(meta_path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            # Corrupt metadata fails closed so non-DEFAULT cannot hijack legacy index.
            self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "corrupt_graph", "tenant_x"))


if __name__ == "__main__":
    unittest.main()
