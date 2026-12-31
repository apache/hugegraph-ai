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
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import List

import pytest

from hugegraph_llm.models.embeddings.base import BaseEmbedding, EmbeddingCancelled
from hugegraph_llm.utils.embedding_utils import get_embeddings_parallel

pytestmark = pytest.mark.unit


class _TrackingEmbedding(BaseEmbedding):
    """Minimal embedding that records batch sizes and tracks in-flight calls."""

    def __init__(self, batch_delay: float = 0.0) -> None:
        self.batch_sizes: List[int] = []
        self.async_batch_sizes: List[int] = []
        self.batch_delay = batch_delay
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def get_text_embedding(self, text: str) -> List[float]:
        return [float(text)]

    def get_embedding_dim(self) -> int:
        return 1

    def _record(self, texts: List[str]) -> List[List[float]]:
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.batch_sizes.append(len(texts))
        try:
            time.sleep(self.batch_delay)
            return [[float(text)] for text in texts]
        finally:
            with self._lock:
                self.in_flight -= 1

    def get_texts_embeddings(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
        return self._record(texts)

    async def async_get_texts_embeddings(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
        self.async_batch_sizes.append(len(texts))
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._record, texts)


class TestGetEmbeddingsParallel(unittest.TestCase):
    def test_preserves_order_across_batches(self):
        embedding = _TrackingEmbedding()
        texts = [str(i) for i in range(1200)]

        embeddings = asyncio.run(get_embeddings_parallel(embedding, texts))

        self.assertEqual(embeddings, [[float(i)] for i in range(1200)])
        # Executor threads enter the batches in an arbitrary order; the result above
        # already pins the ordering the helper guarantees.
        self.assertEqual(sorted(embedding.batch_sizes), [200, 500, 500])

    def test_bounds_concurrent_batches(self):
        embedding = _TrackingEmbedding(batch_delay=0.01)
        texts = [str(i) for i in range(15000)]  # 30 batches

        embeddings = asyncio.run(get_embeddings_parallel(embedding, texts))

        self.assertEqual(len(embeddings), 15000)
        self.assertGreater(embedding.max_in_flight, 1)  # batches overlap in time
        self.assertLessEqual(embedding.max_in_flight, 10)  # but stay bounded

    def test_handles_empty_input(self):
        embedding = _TrackingEmbedding()

        self.assertEqual(asyncio.run(get_embeddings_parallel(embedding, [])), [])
        self.assertEqual(embedding.batch_sizes, [])

    def test_propagates_batch_errors(self):
        class _FailingEmbedding(_TrackingEmbedding):
            def get_texts_embeddings(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
                raise RuntimeError("embedding failed")

            async def async_get_texts_embeddings(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
                raise RuntimeError("embedding failed")

        with self.assertRaisesRegex(RuntimeError, "embedding failed"):
            asyncio.run(get_embeddings_parallel(_FailingEmbedding(), ["1"]))

    def test_fetch_avoids_loop_bound_async_clients(self):
        # Callers run this helper on a fresh event loop per index update (asyncio.run),
        # while an instance-owned async client keeps its pooled connections bound to the
        # loop that first used them. The fetch must drive the loop-agnostic sync client.
        embedding = _TrackingEmbedding()

        self.assertEqual(asyncio.run(get_embeddings_parallel(embedding, ["1", "2"])), [[1.0], [2.0]])
        self.assertEqual(embedding.batch_sizes, [2])
        self.assertEqual(embedding.async_batch_sizes, [])

    def test_failure_stops_batches_that_have_not_started(self):
        # 12 batches with at most 10 in flight: the two still queued when a batch fails
        # must not start issuing requests behind the failed operation. The helper binds
        # its concurrency to the loop's default executor, so give it a fixed 10-worker
        # pool: the default pool has only min(32, cpu_count + 4) workers and a barrier
        # sized for 10 would deadlock on a small CI runner.
        all_in_flight = threading.Barrier(10, timeout=10)

        class _FailingEmbedding(_TrackingEmbedding):
            def get_texts_embeddings(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
                with self._lock:
                    self.batch_sizes.append(len(texts))
                all_in_flight.wait()  # only fails once every in-flight batch has started
                raise RuntimeError("embedding failed")

        embedding = _FailingEmbedding()
        loop = asyncio.new_event_loop()
        try:
            loop.set_default_executor(ThreadPoolExecutor(max_workers=10))
            with self.assertRaisesRegex(RuntimeError, "embedding failed"):
                loop.run_until_complete(get_embeddings_parallel(embedding, [str(i) for i in range(6000)]))
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()

        self.assertEqual(len(embedding.batch_sizes), 10)

    def test_stop_hook_aborts_requests_left_inside_a_running_batch(self):
        # A 500-text batch is up to 50 provider requests. Once a sibling batch fails, the
        # remaining requests of a running batch must stop instead of finishing the work.
        sibling_started = threading.Event()

        class _StoppableEmbedding(_TrackingEmbedding):
            def __init__(self) -> None:
                super().__init__()
                self.requests = 0

            def get_texts_embeddings(
                self,
                texts: List[str],
                batch_size: int = 10,
                should_stop=None,
            ) -> List[List[float]]:
                if "boom" in texts:
                    # Hold the failure until the sibling is inside its first request;
                    # otherwise it can stop before issuing any request at all.
                    if not sibling_started.wait(5):
                        raise AssertionError("the sibling batch never started")
                    raise RuntimeError("primary failure")
                for i in range(0, len(texts), batch_size):
                    if should_stop is not None and should_stop():
                        raise EmbeddingCancelled(f"cancelled after {i} texts")
                    with self._lock:
                        self.requests += 1
                    sibling_started.set()
                    time.sleep(0.01)
                return [[float(text)] for text in texts]

        embedding = _StoppableEmbedding()
        texts = ["boom"] + [str(i) for i in range(999)]

        with self.assertRaisesRegex(RuntimeError, "primary failure"):
            asyncio.run(get_embeddings_parallel(embedding, texts))

        # 50 requests per batch without the hook; the sibling failure cuts it short
        self.assertGreater(embedding.requests, 0)
        self.assertLess(embedding.requests, 10)

    def test_embeddings_without_the_stop_hook_still_work(self):
        # Third-party embeddings may keep the old signature; the hook is only passed to
        # implementations that declare it, so those keep working (just not stoppable).
        embedding = _TrackingEmbedding()

        self.assertEqual(asyncio.run(get_embeddings_parallel(embedding, ["1"])), [[1.0]])
        self.assertFalse(hasattr(embedding.get_texts_embeddings, "should_stop"))


if __name__ == "__main__":
    unittest.main()
