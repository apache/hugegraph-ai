# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


import asyncio
import inspect
import threading
from functools import partial
from typing import Any

from tqdm import tqdm

from hugegraph_llm.models.embeddings.base import BaseEmbedding, EmbeddingCancelled


def _accepts_should_stop(embedding: BaseEmbedding) -> bool:
    """Whether this embedding honours the cooperative-stop hook.

    The hook is an optional parameter on `BaseEmbedding.get_texts_embeddings`, so an
    embedding written against the previous signature is still valid; it just cannot be
    stopped between its internal requests.
    """
    try:
        parameters = inspect.signature(embedding.get_texts_embeddings).parameters
    except (TypeError, ValueError):  # builtins and C callables expose no signature
        return False
    return "should_stop" in parameters


async def get_embeddings_parallel(embedding: BaseEmbedding, vids: list[str]) -> list[Any]:
    """Get embeddings for texts in parallel.

    This function processes text embeddings asynchronously in parallel, using batching and a
    semaphore to control concurrency, improving processing efficiency while preventing resource
    overuse.

    Args:
        embedding (BaseEmbedding): The embedding model instance used to compute text embeddings.
        vids (list[str]): List of texts to compute embeddings for.

    Returns:
        list[Any]: List of embedding vectors corresponding to the input texts, maintaining the same
                  order as the input vids list.

    Note:
        - Processes texts in batches of 500 with at most 10 batches in flight
        - Fetches through get_texts_embeddings on the loop's executor: callers run this
          helper on short-lived loops (asyncio.run per index update), and an async
          client's pooled connections outlive those loops
        - The first failing batch stops the rest: batches that have not started are
          skipped, and a batch already inside the embedding aborts between its internal
          requests through `should_stop`, so a failure stops spending provider calls.
          A request already in flight cannot be interrupted.
        - Displays progress using a progress bar that updates as each batch completes
        - Preserves order correspondence between input and output
    """
    batch_size = 500
    # Bound concurrent batches so a large input cannot fan out one request per batch.
    sem = asyncio.Semaphore(10)
    # Set as soon as one batch fails; read by the batches that have not started yet.
    stop = threading.Event()
    failures: list[BaseException] = []
    accepts_stop = _accepts_should_stop(embedding)

    async def get_batch_with_progress(batch: list[str], pbar: tqdm) -> Any:
        if stop.is_set():
            return None
        async with sem:
            if stop.is_set():
                return None
            loop = asyncio.get_running_loop()
            try:
                # Callers run this helper on a fresh loop per update, while the embedding
                # instance (and its clients) outlives those loops. The synchronous client
                # holds no loop-bound state, so repeated runs on one instance stay safe.
                if accepts_stop:
                    fetch = partial(embedding.get_texts_embeddings, batch, should_stop=stop.is_set)
                else:
                    fetch = partial(embedding.get_texts_embeddings, batch)
                return await loop.run_in_executor(None, fetch)
            except EmbeddingCancelled:
                # A sibling batch failed first and this one stopped mid-way; the failure
                # that triggered it is the one worth reporting.
                return None
            except BaseException as error:  # re-raised below, once the siblings stopped
                stop.set()
                failures.append(error)
                return None
            finally:
                pbar.update(1)

    # Split vids into batches of size batch_size
    vid_batches = [vids[i : i + batch_size] for i in range(0, len(vids), batch_size)]

    embeddings = []
    with tqdm(total=len(vid_batches)) as pbar:
        # Create tasks for each batch with progress bar updates
        tasks = [get_batch_with_progress(batch, pbar) for batch in vid_batches]

        # Gather keeps the input order; the tasks report their own failures
        batch_results = await asyncio.gather(*tasks)

    # Combine all batch results in order, then surface the failure that stopped the fetch
    for batch_embeddings in batch_results:
        if batch_embeddings is not None:
            embeddings.extend(batch_embeddings)

    if failures:
        raise failures[0]

    return embeddings


def get_index_folder_name(graph_name: str, space_name: str = None) -> str:
    if not (space_name and space_name.strip()):
        folder_name = graph_name
    else:
        folder_name = f"{space_name}_{graph_name}"
    return folder_name
