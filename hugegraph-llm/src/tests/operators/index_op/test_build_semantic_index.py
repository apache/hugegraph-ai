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
        self.mock_settings.graph_url = "http://127.0.0.1:8080"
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

        # Verify from_name was called with canonical physical-target bound parameters (including DEFAULT)
        from hugegraph_llm.operators.index_op.build_semantic_index import vid_index_name_parts

        expected_parts = vid_index_name_parts("test_graph", "DEFAULT", graph_url=self.mock_settings.graph_url)
        self.mock_vector_store_class.from_name.assert_called_once_with(384, *expected_parts)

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
                from hugegraph_llm.operators.index_op.build_semantic_index import vid_index_name_parts

                loaded_index = FaissVectorIndex.from_name(1, *vid_index_name_parts(self.mock_settings.graph_name, None))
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

            # Verify that add and save_index_by_name were called with physical-target bound parts
            from hugegraph_llm.operators.index_op.build_semantic_index import vid_index_name_parts

            expected_parts = vid_index_name_parts("test_graph", "DEFAULT", graph_url=self.mock_settings.graph_url)
            self.mock_vector_store.add.assert_called_once()
            self.mock_vector_store.save_index_by_name.assert_called_once_with(*expected_parts)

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
        from hugegraph_llm.operators.index_op.build_semantic_index import vid_index_name_parts

        expected_parts = vid_index_name_parts("test_graph", "DEFAULT", graph_url=self.mock_settings.graph_url)
        self.mock_vector_store.save_index_by_name.assert_called_once_with(*expected_parts)

    def test_run_persists_completed_windows_on_partial_failure(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            read_vid_index_meta,
            vid_index_name_parts,
        )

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

            loaded_index = FaissVectorIndex.from_name(1, *vid_index_name_parts("test_graph", None), read_only=True)
            self.assertEqual(len(loaded_index.get_all_properties()), 2)

        meta = read_vid_index_meta("test_graph", None)
        self.assertEqual(meta["index_generation"], 1)
        self.assertEqual(meta["added_vid_vector_num"], 2)
        self.assertEqual(meta["total_vids"], 2)
        self.assertEqual(meta["coverage_status"], "partial")
        self.assertEqual(meta["coverage_reason"], "index_update_failed")
        self.assertEqual(meta["graph_url"], "http://127.0.0.1:8080")
        self.assertEqual(meta["backend"], "FaissVectorIndex")
        self.assertEqual(meta["embed_dim"], 1)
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
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _write_vid_index_meta,
            vid_index_name_parts,
        )

        self.mock_settings.graph_name = self.temp_dir
        self.mock_embedding.get_embedding_dim.return_value = 2
        canonical_parts = vid_index_name_parts(self.temp_dir, None)
        index = FaissVectorIndex(2)
        index.add([[1.0, 0.0], [0.0, 1.0]], ["1:keep", "1:remove"])
        index.save_index_by_name(*canonical_parts)
        _write_vid_index_meta(
            self.temp_dir,
            None,
            total_vids=2,
            added_count=2,
            removed_count=0,
            graph_url=self.mock_settings.graph_url,
            backend="FaissVectorIndex",
            embed_dim=2,
        )

        builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
        result = builder.run({"vertices": ["1:keep"], "vid_scan_complete": True})

        self.assertEqual(result["removed_vid_vector_num"], 1)
        self.assertEqual(result["added_vid_vector_num"], 0)
        self.mock_embedding.get_texts_embeddings.assert_not_called()
        reloaded = FaissVectorIndex.from_name(2, *canonical_parts)
        self.assertEqual(reloaded.get_all_properties(), ["1:keep"])
        self.assertEqual(reloaded.search([0.0, 1.0], top_k=1), [])

    def test_normalize_graph_url(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import normalize_graph_url

        self.assertEqual(normalize_graph_url("127.0.0.1:8080"), "http://127.0.0.1:8080")
        self.assertEqual(normalize_graph_url("HTTP://127.0.0.1:8080///"), "http://127.0.0.1:8080")
        self.assertEqual(normalize_graph_url("https://HG.Example.COM:443/API/"), "https://hg.example.com/API")
        self.assertEqual(normalize_graph_url("http://Example.COM:80/"), "http://example.com")
        self.assertEqual(normalize_graph_url("http://user:secret@Example.COM:8080/"), "http://example.com:8080")
        self.assertEqual(normalize_graph_url("http://[2001:DB8::1]:8080/"), "http://[2001:db8::1]:8080")
        self.assertIsNone(normalize_graph_url(None))
        self.assertIsNone(normalize_graph_url("   "))
        self.assertIsNone(normalize_graph_url(MagicMock()))

    def test_unowned_legacy_vid_index_is_never_reused_or_migrated_by_any_graphspace(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            legacy_vid_index_name_parts,
            read_vid_index_meta,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )
        from hugegraph_llm.operators.index_op.semantic_id_query import SemanticIdQuery

        self.mock_settings.graph_name = "app_graph"
        self.mock_settings.graph_url = "http://127.0.0.1:8080"
        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_embedding.get_text_embedding.return_value = [1.0, 0.0]
        self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[0.0, 1.0] for _ in batch]

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.resource_path", self.temp_dir),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.huge_settings", self.mock_settings),
            patch("hugegraph_llm.operators.index_op.semantic_id_query.PyHugeClient"),
        ):
            legacy_parts = legacy_vid_index_name_parts("app_graph")
            legacy_index = FaissVectorIndex(2)
            legacy_index.add([[1.0, 0.0]], ["1:legacy_foreign"])
            legacy_index.save_index_by_name(*legacy_parts)

            for space in ("DEFAULT", "tenant_a", "tenant_b"):
                self.mock_settings.graph_space = space
                self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", space))
                query_op = SemanticIdQuery(self.mock_embedding, FaissVectorIndex, by="query", topk_per_query=5)
                self.assertIsNone(query_op.vector_index)
                self.assertEqual(query_op.run({"query": "alice"})["match_vids"], [])

            # Building for tenant_a builds a fresh canonical index without copying legacy VIDs.
            self.mock_settings.graph_space = "tenant_a"
            namespaced_parts = vid_index_name_parts("app_graph", "tenant_a")
            builder = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            build_result = builder.run({"vertices": ["1:tenant_a_live"], "vid_scan_complete": True})
            self.assertEqual(build_result["added_vid_vector_num"], 1)
            self.assertEqual(build_result["removed_vid_vector_num"], 0)
            self.assertTrue(FaissVectorIndex.exist(*namespaced_parts))
            loaded = FaissVectorIndex.from_name(2, *namespaced_parts, read_only=True)
            self.assertEqual(loaded.get_all_properties(), ["1:tenant_a_live"])
            self.assertEqual(
                resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", "tenant_a"),
                namespaced_parts,
            )
            # Legacy remains untouched and is still not resolved by DEFAULT or tenant_b.
            self.assertTrue(FaissVectorIndex.exist(*legacy_parts))
            self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", "DEFAULT"))
            self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "app_graph", "tenant_b"))
            meta = read_vid_index_meta("app_graph", "tenant_a")
            self.assertEqual(meta["graph"], "app_graph")
            self.assertEqual(meta["graphspace"], "tenant_a")
            self.assertEqual(meta["graph_url"], "http://127.0.0.1:8080")
            self.assertEqual(meta["backend"], "FaissVectorIndex")
            self.assertEqual(meta["embed_dim"], 2)
            self.assertEqual(meta["index_generation"], 1)
            self.assertEqual(meta["total_vids"], 1)

    def test_canonical_faiss_missing_corrupt_or_mismatched_meta_fails_closed(self):
        import json

        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            read_vid_index_meta,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        with patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir):
            for space in ("DEFAULT", "tenant_b"):
                canonical_parts = vid_index_name_parts("shared_graph", space)
                idx = FaissVectorIndex(2)
                idx.add([[1.0, 0.0]], ["1:v1"])
                idx.save_index_by_name(*canonical_parts)
                meta_path = os.path.join(self.temp_dir, *canonical_parts, _VID_META_FILE)

                # 1. Missing vid_index_meta.json -> unknown ownership -> fail closed.
                if os.path.exists(meta_path):
                    os.remove(meta_path)
                self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "shared_graph", space))

                # 2. Corrupt JSON -> fail closed.
                with open(meta_path, "w", encoding="utf-8") as fh:
                    fh.write("{corrupt")
                self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "shared_graph", space))
                self.assertEqual(read_vid_index_meta("shared_graph", space)["index_generation"], 0)

                base_valid = {
                    "graph": "shared_graph",
                    "graphspace": space,
                    "graph_url": "http://127.0.0.1:8080",
                    "backend": "FaissVectorIndex",
                    "embed_dim": 2,
                    "index_generation": 1,
                    "refreshed_at": "2026-12-10T00:00:00+00:00",
                    "total_vids": 1,
                }
                # 3. Mismatched graph, graphspace, graph_url, backend, or zero generation -> fail closed.
                invalid_variants = [
                    {**base_valid, "graph": "other_graph"},
                    {**base_valid, "graphspace": "other_space"},
                    {**base_valid, "graph_url": "http://other-server:8080"},
                    {**base_valid, "graph_url": None},
                    {**base_valid, "backend": "MilvusVectorIndex"},
                    {**base_valid, "index_generation": 0},
                ]
                for variant in invalid_variants:
                    with open(meta_path, "w", encoding="utf-8") as fh:
                        json.dump(variant, fh)
                    self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "shared_graph", space))
                    self.assertEqual(
                        read_vid_index_meta("shared_graph", space, backend="FaissVectorIndex")["index_generation"],
                        0,
                    )

                # 4. Valid matching metadata (even with trailing slash/case diff in URL) -> resolves.
                with open(meta_path, "w", encoding="utf-8") as fh:
                    json.dump({**base_valid, "graph_url": "HTTP://127.0.0.1:8080/"}, fh)
                self.assertEqual(
                    resolve_existing_vid_index_parts(FaissVectorIndex, "shared_graph", space),
                    canonical_parts,
                )

    def test_build_semantic_index_incomplete_scan_cannot_poison_from_legacy_or_old_url(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            legacy_vid_index_name_parts,
            read_vid_index_meta,
            vid_index_name_parts,
        )

        self.mock_settings.graph_name = "poison_graph"
        self.mock_settings.graph_space = "tenant_p"
        self.mock_settings.graph_url = "http://server-a:8080"
        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[0.5, 0.5] for _ in batch]

        with patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir):
            # Seed unowned legacy index with foreign VIDs.
            legacy_parts = legacy_vid_index_name_parts("poison_graph")
            legacy_idx = FaissVectorIndex(2)
            legacy_idx.add([[1.0, 0.0]], ["1:legacy_poison"])
            legacy_idx.save_index_by_name(*legacy_parts)

            parts_a = vid_index_name_parts("poison_graph", "tenant_p", graph_url="http://server-a:8080")
            # Build with incomplete scan: must start clean and NEVER copy legacy_poison.
            builder_a = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            builder_a.run(
                {
                    "vertices": ["1:server_a_vid"],
                    "vid_scan_complete": False,
                    "vid_scan_incomplete_reason": "truncated",
                }
            )
            loaded_a = FaissVectorIndex.from_name(2, *parts_a, read_only=True)
            self.assertEqual(loaded_a.get_all_properties(), ["1:server_a_vid"])

            # Switch graph_url to server-b and run with incomplete scan: physically isolated from server-a.
            self.mock_settings.graph_url = "http://server-b:8080"
            parts_b = vid_index_name_parts("poison_graph", "tenant_p", graph_url="http://server-b:8080")
            self.assertNotEqual(parts_a, parts_b)
            builder_b = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            builder_b.run(
                {
                    "vertices": ["1:server_b_vid"],
                    "vid_scan_complete": False,
                    "vid_scan_incomplete_reason": "truncated",
                }
            )
            loaded_b = FaissVectorIndex.from_name(2, *parts_b, read_only=True)
            self.assertEqual(loaded_b.get_all_properties(), ["1:server_b_vid"])
            # Server A's index remains completely intact and un-clobbered!
            self.assertEqual(
                FaissVectorIndex.from_name(2, *parts_a, read_only=True).get_all_properties(), ["1:server_a_vid"]
            )
            meta_b = read_vid_index_meta("poison_graph", "tenant_p")
            self.assertEqual(meta_b["graph_url"], "http://server-b:8080")
            self.assertEqual(meta_b["total_vids"], 1)

            # Switch graph_url to server-c whose graph is empty (complete scan): isolated empty index created.
            self.mock_settings.graph_url = "http://server-c:8080"
            parts_c = vid_index_name_parts("poison_graph", "tenant_p", graph_url="http://server-c:8080")
            builder_c = BuildSemanticIndex(self.mock_embedding, FaissVectorIndex)
            builder_c.run({"vertices": [], "vid_scan_complete": True})
            loaded_c = FaissVectorIndex.from_name(2, *parts_c, read_only=True)
            self.assertEqual(loaded_c.get_all_properties(), [])
            meta_c = read_vid_index_meta("poison_graph", "tenant_p")
            self.assertEqual(meta_c["graph_url"], "http://server-c:8080")
            self.assertEqual(meta_c["total_vids"], 0)
            self.assertEqual(meta_c["index_generation"], 1)

    def test_clean_all_graph_index_never_deletes_unowned_legacy_or_other_target(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            _write_vid_index_meta,
            legacy_vid_index_name_parts,
            vid_index_name_parts,
        )
        from hugegraph_llm.utils import graph_index_utils

        self.mock_settings.graph_name = "clean_graph"
        self.mock_settings.graph_url = "http://server-a:8080"
        legacy_parts = legacy_vid_index_name_parts("clean_graph")

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir),
            patch("hugegraph_llm.config.resource_path", self.temp_dir),
            patch.object(graph_index_utils, "huge_settings", self.mock_settings),
            patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=FaissVectorIndex),
            patch.object(graph_index_utils.gr, "Info"),
        ):
            idx = FaissVectorIndex(2)
            idx.add([[1.0, 0.0]], ["1:v1"])
            idx.save_index_by_name(*legacy_parts)

            for space in ("DEFAULT", "tenant_c"):
                self.mock_settings.graph_space = space
                ns_parts = vid_index_name_parts("clean_graph", space)
                idx.save_index_by_name(*ns_parts)
                _write_vid_index_meta(
                    "clean_graph",
                    space,
                    total_vids=1,
                    added_count=1,
                    removed_count=0,
                    graph_url="http://server-a:8080",
                    backend="FaissVectorIndex",
                    embed_dim=2,
                )

                # 1st click: deletes ONLY the verified canonical index & its meta; legacy is preserved.
                graph_index_utils.clean_all_graph_index()
                self.assertFalse(FaissVectorIndex.exist(*ns_parts))
                self.assertFalse(os.path.exists(os.path.join(self.temp_dir, *ns_parts, _VID_META_FILE)))
                self.assertTrue(FaissVectorIndex.exist(*legacy_parts))

                # 2nd click (when canonical no longer exists): legacy MUST STILL be preserved!
                graph_index_utils.clean_all_graph_index()
                self.assertTrue(FaissVectorIndex.exist(*legacy_parts))

            # Canonical index owned by server-a must NOT be deleted after switching graph_url to server-b.
            self.mock_settings.graph_space = "DEFAULT"
            default_parts = vid_index_name_parts("clean_graph", "DEFAULT")
            idx.save_index_by_name(*default_parts)
            _write_vid_index_meta(
                "clean_graph",
                "DEFAULT",
                total_vids=1,
                added_count=1,
                removed_count=0,
                graph_url="http://server-a:8080",
                backend="FaissVectorIndex",
                embed_dim=2,
            )
            self.mock_settings.graph_url = "http://server-b:8080"
            graph_index_utils.clean_all_graph_index()
            self.assertTrue(FaissVectorIndex.exist(*default_parts))
            self.assertTrue(FaissVectorIndex.exist(*legacy_parts))

    def test_remote_vector_stores_isolate_canonical_and_never_read_or_delete_legacy(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            legacy_vid_index_name_parts,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )
        from hugegraph_llm.utils import graph_index_utils

        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_settings.graph_name = "remote_graph"
        self.mock_settings.graph_url = "http://server-a:8080"
        legacy = legacy_vid_index_name_parts("remote_graph")
        default_canonical = vid_index_name_parts("remote_graph", "DEFAULT")
        tenant_canonical = vid_index_name_parts("remote_graph", "tenant_r")

        for store_name in ("_FakeMilvusStore", "_FakeQdrantStore"):
            with self.subTest(store=store_name):
                collections: dict[tuple[str, ...], list[str]] = {legacy: ["1:legacy_foreign"]}
                opened_parts: list[tuple[str, ...]] = []
                cleaned_parts: list[tuple[str, ...]] = []

                def _make_store(cls_name: str):
                    class _FakeRemote(VectorStoreBase):
                        def __init__(self, key: tuple[str, ...]):
                            self._key = key

                        @staticmethod
                        def exist(*name: str) -> bool:
                            return tuple(name) in collections

                        @staticmethod
                        def from_name(embed_dim: int, *name: str, read_only: bool = False):
                            key = tuple(name)
                            opened_parts.append(key)
                            if key not in collections:
                                if read_only:
                                    raise FileNotFoundError(key)
                                collections[key] = []
                            return _FakeRemote(key)

                        def add(self, vectors, props):
                            collections[self._key].extend(props)

                        def remove(self, props):
                            before = len(collections[self._key])
                            collections[self._key] = [p for p in collections[self._key] if p not in props]
                            return before - len(collections[self._key])

                        def search(self, query_vector, top_k, dis_threshold=0.9):
                            return list(collections[self._key][:top_k])

                        def get_all_properties(self):
                            return list(collections[self._key])

                        def save_index_by_name(self, *name: str):
                            pass

                        def get_vector_index_info(self):
                            return {"vector_info": {"graph_vid_vector_num": len(collections[self._key])}}

                        @staticmethod
                        def clean(*name: str):
                            key = tuple(name)
                            cleaned_parts.append(key)
                            collections.pop(key, None)

                    _FakeRemote.__name__ = cls_name
                    return _FakeRemote

                remote_cls = _make_store(store_name)
                # Fresh replica (no local vid_index_meta.json): neither DEFAULT nor tenant_r falls back to legacy.
                self.assertIsNone(resolve_existing_vid_index_parts(remote_cls, "remote_graph", "DEFAULT"))
                self.assertIsNone(resolve_existing_vid_index_parts(remote_cls, "remote_graph", "tenant_r"))

                # Build DEFAULT canonical collection directly (never legacy in place).
                self.mock_settings.graph_space = "DEFAULT"
                self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[1.0, 0.0] for _ in batch]
                builder = BuildSemanticIndex(self.mock_embedding, remote_cls)
                builder.run({"vertices": ["1:default_vid"], "vid_scan_complete": True})
                self.assertEqual(opened_parts[-1], default_canonical)
                self.assertEqual(collections[legacy], ["1:legacy_foreign"])
                self.assertEqual(collections[default_canonical], ["1:default_vid"])

                # Simulate fresh replica (delete local vid_index_meta.json): DEFAULT canonical still resolves,
                # tenant_r still does NOT resolve DEFAULT or legacy!
                meta_path = os.path.join(self.temp_dir, *default_canonical, _VID_META_FILE)
                os.remove(meta_path)
                self.assertEqual(
                    resolve_existing_vid_index_parts(remote_cls, "remote_graph", "DEFAULT"),
                    default_canonical,
                )
                self.assertIsNone(resolve_existing_vid_index_parts(remote_cls, "remote_graph", "tenant_r"))

                # Switching to server-b (even on a fresh replica with NO local sidecar!) resolves to a
                # distinct physical-target remote collection: NEVER reads, mutates, or drops server-a's collection!
                self.mock_settings.graph_url = "http://server-b:8080"
                server_b_canonical = vid_index_name_parts("remote_graph", "DEFAULT", graph_url="http://server-b:8080")
                self.assertNotEqual(server_b_canonical, default_canonical)
                self.assertIsNone(resolve_existing_vid_index_parts(remote_cls, "remote_graph", "DEFAULT"))

                # clean_all_graph_index from server-b MUST NOT drop server-a's collection or legacy!
                with (
                    patch.object(graph_index_utils, "huge_settings", self.mock_settings),
                    patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=remote_cls),
                    patch.object(graph_index_utils.gr, "Info"),
                ):
                    graph_index_utils.clean_all_graph_index()
                self.assertIn(default_canonical, collections)
                self.assertNotIn(default_canonical, cleaned_parts)

                # Building on server-b creates server-b's own isolated remote collection; server-a untouched!
                rebuilder = BuildSemanticIndex(self.mock_embedding, remote_cls)
                rebuilder.run({"vertices": ["1:server_b_vid"], "vid_scan_complete": False})
                self.assertEqual(collections[server_b_canonical], ["1:server_b_vid"])
                self.assertEqual(collections[default_canonical], ["1:default_vid"])
                self.assertEqual(collections[legacy], ["1:legacy_foreign"])

                # Corrupt local metadata on server-b's own collection fails closed on read and rebuilds only server-b.
                b_meta_path = os.path.join(self.temp_dir, *server_b_canonical, _VID_META_FILE)
                with open(b_meta_path, "w", encoding="utf-8") as f:
                    f.write("{corrupt-json")
                self.assertIsNone(resolve_existing_vid_index_parts(remote_cls, "remote_graph", "DEFAULT"))
                rebuilder2 = BuildSemanticIndex(self.mock_embedding, remote_cls)
                rebuilder2.run({"vertices": ["1:server_b_v2"], "vid_scan_complete": True})
                self.assertIn(server_b_canonical, cleaned_parts)
                self.assertEqual(collections[server_b_canonical], ["1:server_b_v2"])
                self.assertEqual(collections[default_canonical], ["1:default_vid"])

                # clean_all_graph_index (2 consecutive calls) on server-b deletes ONLY server-b, NEVER server-a or legacy!
                with (
                    patch.object(graph_index_utils, "huge_settings", self.mock_settings),
                    patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=remote_cls),
                    patch.object(graph_index_utils.gr, "Info"),
                ):
                    graph_index_utils.clean_all_graph_index()
                    graph_index_utils.clean_all_graph_index()
                self.assertNotIn(server_b_canonical, collections)
                self.assertIn(default_canonical, collections)
                self.assertIn(legacy, collections)
                self.assertNotIn(default_canonical, cleaned_parts)
                self.assertNotIn(legacy, cleaned_parts)
                self.assertNotIn(tenant_canonical, cleaned_parts)
                self.mock_settings.graph_url = "http://server-a:8080"

    def test_missing_graph_url_fails_closed_and_remote_sanitizers_bind_physical_target(self):
        import importlib
        import importlib.util
        import sys
        import types

        from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _is_valid_vid_index_meta,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        def _module_available(mod_name: str) -> bool:
            if mod_name in sys.modules:
                return True
            try:
                return importlib.util.find_spec(mod_name) is not None
            except (ImportError, ValueError):
                return False

        # Stub optional pymilvus / qdrant_client drivers only when not installed in this venv,
        # and restore any stub-loaded adapter modules so later tests see the real drivers.
        stub_modules = {}
        stubbed_adapters: list[tuple[str, str]] = []
        if not _module_available("pymilvus"):
            fake_pymilvus = types.ModuleType("pymilvus")
            for attr in ("Collection", "CollectionSchema", "DataType", "FieldSchema", "connections", "utility"):
                setattr(fake_pymilvus, attr, MagicMock())
            stub_modules["pymilvus"] = fake_pymilvus
            stubbed_adapters.append(("milvus_vector_store", "hugegraph_llm.indices.vector_index.milvus_vector_store"))
        if not _module_available("qdrant_client"):
            fake_qdrant = types.ModuleType("qdrant_client")
            fake_qdrant.__path__ = []  # type: ignore[attr-defined]
            fake_qdrant.QdrantClient = MagicMock()
            fake_qdrant_http = types.ModuleType("qdrant_client.http")
            fake_qdrant_models = types.ModuleType("qdrant_client.http.models")
            for attr in ("Distance", "PointIdsList", "PointStruct", "VectorParams"):
                setattr(fake_qdrant_models, attr, MagicMock())
            fake_qdrant_http.models = fake_qdrant_models
            fake_qdrant.http = fake_qdrant_http
            stub_modules["qdrant_client"] = fake_qdrant
            stub_modules["qdrant_client.http"] = fake_qdrant_http
            stub_modules["qdrant_client.http.models"] = fake_qdrant_models
            stubbed_adapters.append(("qdrant_vector_store", "hugegraph_llm.indices.vector_index.qdrant_vector_store"))

        parent_pkg = importlib.import_module("hugegraph_llm.indices.vector_index")
        saved_adapters = [
            (
                attr_name,
                mod_name,
                hasattr(parent_pkg, attr_name),
                getattr(parent_pkg, attr_name, None),
                sys.modules.pop(mod_name, None),
            )
            for attr_name, mod_name in stubbed_adapters
        ]
        try:
            with patch.dict(sys.modules, stub_modules):
                milvus_sanitize = importlib.import_module(
                    "hugegraph_llm.indices.vector_index.milvus_vector_store"
                )._sanitize_collection_name
                qdrant_sanitize = importlib.import_module(
                    "hugegraph_llm.indices.vector_index.qdrant_vector_store"
                )._sanitize_collection_name
        finally:
            for attr_name, mod_name, had_attr, prev_attr, prev_mod in saved_adapters:
                sys.modules.pop(mod_name, None)
                if prev_mod is not None:
                    sys.modules[mod_name] = prev_mod
                if had_attr:
                    setattr(parent_pkg, attr_name, prev_attr)
                elif hasattr(parent_pkg, attr_name):
                    delattr(parent_pkg, attr_name)

        # Missing graph_url must fail closed everywhere (no None == None bypass).
        self.assertFalse(
            _is_valid_vid_index_meta(
                {"graph": "g", "graphspace": "DEFAULT", "graph_url": None, "index_generation": 1},
                graph_name="g",
                space="DEFAULT",
                graph_url=None,
            )
        )
        self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "g", "DEFAULT", graph_url=None))
        self.assertIsNone(resolve_existing_vid_index_parts(FaissVectorIndex, "g", "DEFAULT", graph_url="   "))
        with self.assertRaises(ValueError):
            vid_index_name_parts("g", "DEFAULT", graph_url=None)

        # Equivalent normalized URLs map to the exact same remote collection; distinct URLs map disjointly.
        parts_a1 = vid_index_name_parts("hugegraph", "DEFAULT", graph_url="http://staging-hg:8080/")
        parts_a2 = vid_index_name_parts("hugegraph", "DEFAULT", graph_url="HTTP://user:secret@staging-hg:8080")
        parts_b = vid_index_name_parts("hugegraph", "DEFAULT", graph_url="http://prod-hg:8080")
        self.assertEqual(parts_a1, parts_a2)
        self.assertNotEqual(parts_a1, parts_b)
        self.assertNotEqual(milvus_sanitize(*parts_a1), milvus_sanitize(*parts_b))
        self.assertNotEqual(qdrant_sanitize(*parts_a1), qdrant_sanitize(*parts_b))

        # Escaping sanitizer must be injective: 'a-b' must never collide with literal 'a_x2d_b',
        # and 'a/b' must never collide with literal 'a_x2f_b'.
        self.assertNotEqual(milvus_sanitize("a-b"), milvus_sanitize("a_x2d_b"))
        self.assertNotEqual(qdrant_sanitize("a/b"), qdrant_sanitize("a_x2f_b"))

        # Long names stay within Milvus/Qdrant 255-char total limit while preserving URL isolation!
        long_graph = "g_" + ("x" * 240)
        long_a = vid_index_name_parts(long_graph, "DEFAULT", graph_url="http://staging-hg:8080")
        long_b = vid_index_name_parts(long_graph, "DEFAULT", graph_url="http://prod-hg:8080")
        m_a, m_b = milvus_sanitize(*long_a), milvus_sanitize(*long_b)
        q_a, q_b = qdrant_sanitize(*long_a), qdrant_sanitize(*long_b)
        self.assertLessEqual(len("hugegraph_llm_") + len(m_a), 255)
        self.assertLessEqual(len("hugegraph_llm_") + len(q_a), 255)
        self.assertNotEqual(m_a, m_b)
        self.assertNotEqual(q_a, q_b)

    def test_get_graph_index_info_flow_ignores_unowned_legacy_and_mismatched_url(self):
        import json

        from hugegraph_llm.flows.get_graph_index_info import GetGraphIndexInfoFlow
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _write_vid_index_meta,
            legacy_vid_index_name_parts,
            vid_index_name_parts,
        )

        self.mock_settings.graph_name = "info_graph"
        self.mock_settings.graph_space = "DEFAULT"
        self.mock_settings.graph_url = "http://server-a:8080"
        self.mock_embedding.get_embedding_dim.return_value = 2

        fake_pipeline = MagicMock()
        fake_pipeline.getGParamWithNoEmpty.return_value.to_json.side_effect = lambda: {"vertex_num": 5}

        with (
            patch("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", self.temp_dir),
            patch("hugegraph_llm.flows.get_graph_index_info.huge_settings", self.mock_settings),
            patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=FaissVectorIndex),
            patch("hugegraph_llm.flows.get_graph_index_info.Embeddings") as mock_emb_cls,
        ):
            mock_emb_cls.return_value.get_embedding.return_value = self.mock_embedding
            legacy_parts = legacy_vid_index_name_parts("info_graph")
            legacy_idx = FaissVectorIndex(2)
            legacy_idx.add([[1.0, 0.0]], ["1:legacy_only"])
            legacy_idx.save_index_by_name(*legacy_parts)

            # Unowned legacy index must NOT be reported for DEFAULT or tenant_a.
            for space in ("DEFAULT", "tenant_a"):
                self.mock_settings.graph_space = space
                info = json.loads(GetGraphIndexInfoFlow().post_deal(fake_pipeline))
                self.assertNotIn("vid_index", info)
                self.assertEqual(info["vid_index_meta"]["index_generation"], 0)

            # Verified canonical index IS reported, then disappears after graph_url switch.
            self.mock_settings.graph_space = "DEFAULT"
            canonical_parts = vid_index_name_parts("info_graph", "DEFAULT")
            canonical_idx = FaissVectorIndex(2)
            canonical_idx.add([[1.0, 0.0], [0.0, 1.0]], ["1:a", "1:b"])
            canonical_idx.save_index_by_name(*canonical_parts)
            _write_vid_index_meta(
                "info_graph",
                "DEFAULT",
                total_vids=2,
                added_count=2,
                removed_count=0,
                graph_url="http://server-a:8080",
                backend="FaissVectorIndex",
                embed_dim=2,
            )
            ok_info = json.loads(GetGraphIndexInfoFlow().post_deal(fake_pipeline))
            self.assertEqual(ok_info["vid_index"]["vector_info"]["graph_vid_vector_num"], 2)
            self.assertEqual(ok_info["vid_index_meta"]["index_generation"], 1)

            self.mock_settings.graph_url = "http://server-b:8080"
            switched_info = json.loads(GetGraphIndexInfoFlow().post_deal(fake_pipeline))
            self.assertNotIn("vid_index", switched_info)
            self.assertEqual(switched_info["vid_index_meta"]["index_generation"], 0)

    def test_traversal_graphspace_rejected(self):
        from hugegraph_llm.operators.index_op.build_semantic_index import vid_index_name_parts

        with self.assertRaises(ValueError):
            vid_index_name_parts("g", "../escape")
        with self.assertRaises(ValueError):
            vid_index_name_parts("g", "a/b")
        with self.assertRaises(ValueError):
            vid_index_name_parts("../g", "DEFAULT")

    def test_partial_index_coverage_until_complete_retry(self):
        from hugegraph_llm.flows.update_vid_embeddings import UpdateVidEmbeddingsFlow
        from hugegraph_llm.operators.index_op.build_semantic_index import read_vid_index_meta

        builder = BuildSemanticIndex(self.mock_embedding, self.mock_vector_store_class)
        result = builder.run(
            {"vertices": ["new"], "vid_scan_complete": False, "vid_scan_incomplete_reason": "duplicate_page_token"}
        )
        meta = read_vid_index_meta("test_graph")
        self.assertEqual(meta["coverage_status"], "partial")
        self.assertEqual(meta["coverage_reason"], "duplicate_page_token")
        pipeline = MagicMock()
        pipeline.getGParamWithNoEmpty.return_value.to_json.return_value = result
        self.assertIn("duplicate_page_token", UpdateVidEmbeddingsFlow().post_deal(pipeline))
        builder.run({"vertices": ["vertex1", "vertex2"], "vid_scan_complete": True})
        meta = read_vid_index_meta("test_graph")
        self.assertEqual(meta["coverage_status"], "ready")
        self.assertIsNone(meta["coverage_reason"])

    def test_remote_dimension_change_defers_rebuild(self):
        from hugegraph_llm.indices.vector_index.base import VectorDimensionMismatch

        class Remote(VectorStoreBase):
            exist = MagicMock(return_value=True)
            clean = MagicMock()
            from_name = MagicMock(side_effect=[VectorDimensionMismatch("dimension changed"), self.mock_vector_store])

        self.mock_embedding.get_embedding_dim.return_value = 3
        builder = BuildSemanticIndex(self.mock_embedding, Remote)
        self.assertTrue(Remote.from_name.call_args.kwargs["read_only"])
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            builder.run({"vertices": ["partial"], "vid_scan_complete": False})
        self.mock_embedding.get_texts_embeddings.side_effect = RuntimeError("provider down")
        with self.assertRaisesRegex(RuntimeError, "provider down"):
            builder.run({"vertices": ["a", "b"], "vid_scan_complete": True})
        for invalid in ([[0.1, 0.2, 0.3]], [[0.1], [0.2]]):
            self.mock_embedding.get_texts_embeddings.side_effect = [invalid]
            with self.assertRaisesRegex(ValueError, "invalid embedding batch"):
                builder.run({"vertices": ["a", "b"], "vid_scan_complete": True})
        Remote.clean.assert_not_called()
        self.mock_embedding.get_texts_embeddings.side_effect = None
        builder.run({"vertices": ["a", "b"], "vid_scan_complete": True})
        Remote.clean.assert_called_once()
        self.mock_vector_store.add.assert_called_once()

    def test_remote_corrupt_metadata_rebuild_is_non_destructive_until_scan_and_embeddings_succeed(self):
        """T18: Corrupt/mismatched remote metadata must not erase a working collection on failed/partial refresh."""
        from hugegraph_llm.indices.vector_index.base import VectorStoreBase
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            vid_index_name_parts,
        )

        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_settings.graph_name = "safe_remote_graph"
        self.mock_settings.graph_space = "DEFAULT"
        self.mock_settings.graph_url = "http://server-a:8080"
        canonical = vid_index_name_parts("safe_remote_graph", "DEFAULT", graph_url="http://server-a:8080")

        collections: dict[tuple[str, ...], list[str]] = {canonical: ["1:working_v1", "1:working_v2"]}
        events: list[str] = []

        class _FakeRemoteStore(VectorStoreBase):
            def __init__(self, key: tuple[str, ...]):
                self._key = key

            @staticmethod
            def exist(*name: str) -> bool:
                return tuple(name) in collections

            @staticmethod
            def from_name(embed_dim: int, *name: str, read_only: bool = False):
                key = tuple(name)
                if key not in collections:
                    collections[key] = []
                return _FakeRemoteStore(key)

            def add(self, vectors, props):
                events.append("add")
                collections[self._key].extend(props)

            def remove(self, props):
                return 0

            def search(self, query_vector, top_k, dis_threshold=0.9):
                return list(collections[self._key][:top_k])

            def get_all_properties(self):
                return list(collections[self._key])

            def save_index_by_name(self, *name: str):
                events.append("save")

            def get_vector_index_info(self):
                return {"vector_info": {"graph_vid_vector_num": len(collections[self._key])}}

            @staticmethod
            def clean(*name: str):
                events.append("clean")
                collections.pop(tuple(name), None)

        # Write corrupt local sidecar metadata for the existing working remote collection.
        meta_dir = os.path.join(self.temp_dir, *canonical)
        os.makedirs(meta_dir, exist_ok=True)
        with open(os.path.join(meta_dir, _VID_META_FILE), "w", encoding="utf-8") as f:
            f.write("{corrupt-json")

        # 1. Constructing BuildSemanticIndex must NOT delete the remote collection.
        builder = BuildSemanticIndex(self.mock_embedding, _FakeRemoteStore)
        self.assertEqual(events, [])
        self.assertEqual(collections[canonical], ["1:working_v1", "1:working_v2"])

        # 2. Incomplete scan must fail closed without touching the existing remote collection.
        with self.assertRaises(RuntimeError):
            builder.run({"vertices": ["1:partial_only"], "vid_scan_complete": False})
        self.assertEqual(events, [])
        self.assertEqual(collections[canonical], ["1:working_v1", "1:working_v2"])

        # 3. Embedding failure must leave the existing remote collection untouched.
        def _fail_embed(_batch):
            events.append("embed_fail")
            raise RuntimeError("embedding provider down")

        self.mock_embedding.get_texts_embeddings.side_effect = _fail_embed
        with self.assertRaises(RuntimeError):
            builder.run({"vertices": ["1:new_v1", "1:new_v2"], "vid_scan_complete": True})
        self.assertEqual(events, ["embed_fail"])
        self.assertEqual(collections[canonical], ["1:working_v1", "1:working_v2"])

        # 4. Complete scan + successful embeddings cleans ONLY after embeddings finish and populates fresh data.
        events.clear()

        def _ok_embed(batch):
            events.append("embed_ok")
            return [[1.0, 0.0] for _ in batch]

        self.mock_embedding.get_texts_embeddings.side_effect = _ok_embed
        result = builder.run({"vertices": ["1:new_v1", "1:new_v2"], "vid_scan_complete": True})
        self.assertEqual(events, ["embed_ok", "clean", "add", "save"])
        self.assertEqual(collections[canonical], ["1:new_v1", "1:new_v2"])
        self.assertEqual(result["added_vid_vector_num"], 2)
        self.assertEqual(result["index_generation"], 1)

    def test_remote_rebuild_mid_upload_failure_cleans_partial_collection_and_fails_closed_on_fresh_replica(self):
        """Mid-upload failure during remote rebuild must not expose a partial collection as ready."""
        from hugegraph_llm.indices.vector_index.base import VectorStoreBase
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            _VID_META_FILE,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        self.mock_embedding.get_embedding_dim.return_value = 2
        self.mock_settings.graph_name = "partial_remote_graph"
        self.mock_settings.graph_space = "DEFAULT"
        self.mock_settings.graph_url = "http://server-a:8080"
        canonical = vid_index_name_parts("partial_remote_graph", "DEFAULT", graph_url="http://server-a:8080")
        collections: dict[tuple[str, ...], list[str]] = {canonical: ["1:old_v1"]}
        state = {"add_calls": 0, "fail_rollback_clean": False}

        class _FlakyUploadRemoteStore(VectorStoreBase):
            def __init__(self, key: tuple[str, ...]):
                self._key = key

            @staticmethod
            def exist(*name: str) -> bool:
                return tuple(name) in collections

            @staticmethod
            def from_name(embed_dim: int, *name: str, read_only: bool = False):
                key = tuple(name)
                if key not in collections:
                    collections[key] = []
                return _FlakyUploadRemoteStore(key)

            def add(self, vectors, props):
                state["add_calls"] += 1
                if state["add_calls"] == 2:
                    raise RuntimeError("remote batch 2 upload failed")
                collections[self._key].extend(props)

            def remove(self, props):
                return 0

            def search(self, query_vector, top_k, dis_threshold=0.9):
                return list(collections[self._key][:top_k])

            def get_all_properties(self):
                return list(collections[self._key])

            def save_index_by_name(self, *name: str):
                return None

            def get_vector_index_info(self):
                return {"vector_info": {"graph_vid_vector_num": len(collections[self._key])}}

            @staticmethod
            def clean(*name: str):
                if state["fail_rollback_clean"] and state["add_calls"] >= 2:
                    raise RuntimeError("rollback clean unreachable")
                collections.pop(tuple(name), None)

        meta_dir = os.path.join(self.temp_dir, *canonical)
        os.makedirs(meta_dir, exist_ok=True)
        meta_file = os.path.join(meta_dir, _VID_META_FILE)
        with open(meta_file, "w", encoding="utf-8") as fh:
            fh.write("{corrupt")

        self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[1.0, 0.0] for _ in batch]
        builder = BuildSemanticIndex(self.mock_embedding, _FlakyUploadRemoteStore)

        # Case 1: Upload fails on batch 2 -> rollback removes partial remote collection so a fresh
        # replica (with NO local sidecar) never resolves the half-uploaded collection as ready.
        with (
            patch("hugegraph_llm.operators.index_op.build_semantic_index._EMBED_WINDOW_SIZE", 1),
            self.assertRaisesRegex(RuntimeError, "remote batch 2 upload failed"),
        ):
            builder.run({"vertices": ["1:v1", "1:v2"], "vid_scan_complete": True})

        self.assertNotIn(canonical, collections)
        # Local instance fails closed.
        self.assertIsNone(
            resolve_existing_vid_index_parts(
                _FlakyUploadRemoteStore, "partial_remote_graph", "DEFAULT", graph_url="http://server-a:8080"
            )
        )
        # Fresh replica with no local sidecar ALSO fails closed because partial collection was cleaned.
        fresh_replica_dir = tempfile.mkdtemp()
        try:
            with patch("hugegraph_llm.operators.index_op.build_semantic_index.resource_path", fresh_replica_dir):
                self.assertIsNone(
                    resolve_existing_vid_index_parts(
                        _FlakyUploadRemoteStore, "partial_remote_graph", "DEFAULT", graph_url="http://server-a:8080"
                    )
                )
        finally:
            shutil.rmtree(fresh_replica_dir, ignore_errors=True)

        # Case 2: Even if rollback clean itself fails, local rebuilding sidecar still fails closed.
        collections[canonical] = ["1:old_v1"]
        state["add_calls"] = 0
        state["fail_rollback_clean"] = True
        with (
            patch("hugegraph_llm.operators.index_op.build_semantic_index._EMBED_WINDOW_SIZE", 1),
            self.assertRaisesRegex(RuntimeError, "remote batch 2 upload failed"),
        ):
            builder.run({"vertices": ["1:v1", "1:v2"], "vid_scan_complete": True})

        self.assertIn(canonical, collections)
        self.assertIsNone(
            resolve_existing_vid_index_parts(
                _FlakyUploadRemoteStore, "partial_remote_graph", "DEFAULT", graph_url="http://server-a:8080"
            )
        )

    def test_update_vid_embeddings_flow_uses_single_connection_snapshot_across_config_switch(self):
        """T22: Switching huge_settings between fetch and build must not corrupt the new target's index."""
        from types import SimpleNamespace

        from hugegraph_llm.flows.update_vid_embeddings import UpdateVidEmbeddingsFlow
        from hugegraph_llm.operators.index_op.build_semantic_index import (
            read_vid_index_meta,
            resolve_existing_vid_index_parts,
            vid_index_name_parts,
        )

        # Shared mutable settings object swapped between fetch and build.
        live_settings = SimpleNamespace(
            graph_url="http://server-a:8080",
            graph_name="graph_a",
            graph_space="SPACE_A",
            graph_user="admin",
            graph_pwd="pa",
        )
        schema_connections: list[dict | None] = []
        fetch_urls: list[str] = []

        class _FakeGraphAPI:
            def __init__(self, url: str):
                self._url = url

            def list_vertices(self, limit=1000, page=""):
                if self._url == "http://server-a:8080":
                    # Simulate operator switching global graph config right after fetch returns!
                    live_settings.graph_url = "http://server-b:8080"
                    live_settings.graph_name = "graph_b"
                    live_settings.graph_space = "SPACE_B"
                    return {"vertices": [{"id": "1:only_in_a"}], "page": None}
                return {"vertices": [{"id": "1:only_in_b"}], "page": None}

        class _FakePyHugeClient:
            def __init__(self, *, url, graph, user, pwd, graphspace):
                self.url = url
                self.graph_name = graph
                self.graphspace = graphspace
                fetch_urls.append(url)

            def graph(self):
                return _FakeGraphAPI(self.url)

        class _FakeSchemaMgr:
            def __init__(self, graph_name: str, *, connection=None):
                schema_connections.append(connection)
                self.schema = MagicMock()
                self.schema.get_schema.return_value = {
                    "vertexlabels": [{"name": "person", "id_strategy": "PRIMARY_KEY"}]
                }

        self.mock_embedding.get_texts_embeddings.side_effect = lambda batch: [[1.0, 0.0] for _ in batch]

        # Pre-seed an existing valid index for target B to verify it is NEVER overwritten or pruned by target A's scan.
        parts_b = vid_index_name_parts("graph_b", "SPACE_B", graph_url="http://server-b:8080")
        idx_b = FaissVectorIndex(2)
        idx_b.add([[0.0, 1.0]], ["1:existing_b"])
        idx_b.save_index_by_name(*parts_b)
        from hugegraph_llm.operators.index_op.build_semantic_index import _write_vid_index_meta

        _write_vid_index_meta(
            "graph_b",
            "SPACE_B",
            total_vids=1,
            added_count=1,
            removed_count=0,
            graph_url="http://server-b:8080",
            backend="FaissVectorIndex",
            embed_dim=2,
        )

        with (
            patch("hugegraph_llm.utils.hugegraph_utils.huge_settings", live_settings),
            patch("hugegraph_llm.operators.index_op.build_semantic_index.huge_settings", live_settings),
            patch("hugegraph_llm.operators.index_op.build_semantic_index.SchemaManager", _FakeSchemaMgr),
            patch("hugegraph_llm.nodes.hugegraph_node.fetch_graph_data.PyHugeClient", _FakePyHugeClient),
            patch("hugegraph_llm.utils.vector_index_utils.get_vector_index_class", return_value=FaissVectorIndex),
            patch("hugegraph_llm.nodes.index_node.build_semantic_index.Embeddings") as mock_emb_cls,
        ):
            mock_emb_cls.return_value.get_embedding.return_value = self.mock_embedding
            flow = UpdateVidEmbeddingsFlow()
            pipeline = flow.build_flow()
            self.assertFalse(pipeline.init().isErr())

            # Run 1: captured target A before fetch; config switches to target B during fetch.
            self.assertFalse(pipeline.run().isErr())
            self.assertEqual(fetch_urls, ["http://server-a:8080"])
            self.assertEqual(schema_connections[-1]["url"], "http://server-a:8080")
            self.assertEqual(schema_connections[-1]["graph"], "graph_a")

            # Target A's index received target A's VID; Target B's index & metadata remain 100% untouched!
            parts_a = vid_index_name_parts("graph_a", "SPACE_A", graph_url="http://server-a:8080")
            self.assertEqual(
                resolve_existing_vid_index_parts(
                    FaissVectorIndex, "graph_a", "SPACE_A", graph_url="http://server-a:8080"
                ),
                parts_a,
            )
            loaded_a = FaissVectorIndex.from_name(2, *parts_a, read_only=True)
            self.assertEqual(loaded_a.get_all_properties(), ["1:only_in_a"])
            loaded_b = FaissVectorIndex.from_name(2, *parts_b, read_only=True)
            self.assertEqual(loaded_b.get_all_properties(), ["1:existing_b"])
            meta_b = read_vid_index_meta(
                "graph_b", "SPACE_B", graph_url="http://server-b:8080", backend="FaissVectorIndex"
            )
            self.assertEqual(meta_b["index_generation"], 1)

            # Run 2 (reused pipeline): prepare() captures target B cleanly and updates ONLY target B.
            prepared_input = pipeline.getGParamWithNoEmpty("wkflow_input")
            flow.prepare(prepared_input)
            self.assertFalse(pipeline.run().isErr())
            self.assertEqual(fetch_urls[-1], "http://server-b:8080")
            self.assertEqual(schema_connections[-1]["url"], "http://server-b:8080")
            loaded_b_after = FaissVectorIndex.from_name(2, *parts_b, read_only=True)
            self.assertEqual(loaded_b_after.get_all_properties(), ["1:only_in_b"])
            loaded_a_after = FaissVectorIndex.from_name(2, *parts_a, read_only=True)
            self.assertEqual(loaded_a_after.get_all_properties(), ["1:only_in_a"])


if __name__ == "__main__":
    unittest.main()
