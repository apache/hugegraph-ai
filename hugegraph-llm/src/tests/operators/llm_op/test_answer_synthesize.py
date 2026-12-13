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
from contextlib import aclosing
from typing import Dict, List, cast

import pytest

from hugegraph_llm.models.llms.base import BaseLLM
from hugegraph_llm.operators.llm_op.answer_synthesize import AnswerSynthesize

pytestmark = pytest.mark.unit


class _MultiSpeedStreamingLLM:
    def __init__(self):
        self.prompts: List[str] = []
        self.closed_prompts: List[str] = []
        self.cancelled_prompts: List[str] = []

    def _classify(self, prompt: str) -> str:
        has_phrases = "Phrases related to the query:" in prompt
        has_graph = "Knowledge from graphdb for the query:" in prompt
        if has_phrases and has_graph:
            return "graph_vector"
        if has_phrases:
            return "vector"
        if has_graph:
            return "graph"
        return "raw"

    async def agenerate_streaming(self, prompt: str):
        kind = self._classify(prompt)
        self.prompts.append(prompt)
        try:
            if kind == "raw":
                yield "R1"
                return
            if kind == "graph":
                # Empty stream: stops immediately without yielding tokens.
                return
                yield  # pragma: no cover
            if kind == "vector":
                await asyncio.sleep(0.02)
                yield "V1"
                await asyncio.sleep(0.02)
                yield "V2"
                return
            yield "GV1"
            await asyncio.sleep(0.01)
            yield "GV2"
        except asyncio.CancelledError:
            self.cancelled_prompts.append(kind)
            raise
        finally:
            self.closed_prompts.append(kind)


def test_async_streaming_uneven_streams_do_not_busy_loop():
    llm = _MultiSpeedStreamingLLM()
    op = AnswerSynthesize(
        llm=cast(BaseLLM, llm),
        question="test?",
        raw_answer=True,
        vector_only_answer=True,
        graph_only_answer=True,
        graph_vector_answer=False,
    )
    context: Dict[str, object] = {"query": "test?", "vector_result": ["fact"], "graph_result": ["edge"]}

    async def _collect():
        snapshots = []
        async for item in op.run_streaming(context):
            snapshots.append((item.get("raw_answer"), item.get("vector_only_answer"), item.get("graph_only_answer")))
        return snapshots

    snapshots = asyncio.run(asyncio.wait_for(_collect(), timeout=2.0))

    assert snapshots == [
        ("R1", None, None),
        ("R1", "V1", None),
        ("R1", "V1V2", None),
    ]
    assert context["raw_answer"] == "R1"
    assert context["vector_only_answer"] == "V1V2"
    assert "graph_only_answer" not in context
    assert context["call_count"] == 3


def test_async_streaming_all_modes_and_graph_ratio_order():
    llm = _MultiSpeedStreamingLLM()
    op = AnswerSynthesize(
        llm=cast(BaseLLM, llm),
        question="test?",
        raw_answer=True,
        vector_only_answer=True,
        graph_only_answer=True,
        graph_vector_answer=True,
    )
    context: Dict[str, object] = {
        "query": "test?",
        "vector_result": ["vec_item"],
        "graph_result": ["graph_item"],
        "graph_ratio": 0.2,
    }

    async def _collect():
        count = 0
        async for _ in op.run_streaming(context):
            count += 1
        return count

    chunk_count = asyncio.run(asyncio.wait_for(_collect(), timeout=2.0))

    assert 1 <= chunk_count <= 5  # Total tokens across streams; simultaneous ready tokens batch cleanly
    assert context["raw_answer"] == "R1"
    assert context["vector_only_answer"] == "V1V2"
    assert context["graph_vector_answer"] == "GV1GV2"
    assert context["call_count"] == 4

    gv_prompts = [p for p in llm.prompts if "Phrases related to the query:" in p and "Knowledge" in p]
    assert len(gv_prompts) == 1
    assert gv_prompts[0].index("Knowledge from graphdb") < gv_prompts[0].index("Phrases related to the query:")


def test_async_streaming_with_no_enabled_flags_returns_cleanly():
    llm = _MultiSpeedStreamingLLM()
    op = AnswerSynthesize(
        llm=cast(BaseLLM, llm),
        question="test?",
        raw_answer=False,
        vector_only_answer=False,
        graph_only_answer=False,
        graph_vector_answer=False,
    )
    context: Dict[str, object] = {"query": "test?"}

    async def _collect():
        return [item async for item in op.run_streaming(context)]

    chunks = asyncio.run(asyncio.wait_for(_collect(), timeout=2.0))

    assert chunks == []
    assert context["call_count"] == 0
    assert llm.prompts == []


def test_async_streaming_error_cancels_and_closes_sibling_streams():
    events: List[str] = []

    class _FailingLLM:
        async def agenerate_streaming(self, prompt: str):
            is_vector = "Phrases related to the query:" in prompt
            if not is_vector:
                yield "R1"
                raise RuntimeError("stream failure")
            try:
                await asyncio.sleep(10)
                yield "never"
            except asyncio.CancelledError:
                events.append("vector_cancelled")
                raise
            finally:
                events.append("vector_closed")

    op = AnswerSynthesize(
        llm=cast(BaseLLM, _FailingLLM()),
        question="test?",
        raw_answer=True,
        vector_only_answer=True,
        graph_only_answer=False,
        graph_vector_answer=False,
    )
    context: Dict[str, object] = {"query": "test?", "vector_result": ["fact"]}

    async def _run():
        with pytest.raises(RuntimeError, match="stream failure"):
            async for _ in op.run_streaming(context):
                pass
        assert "vector_cancelled" in events
        assert "vector_closed" in events

    asyncio.run(asyncio.wait_for(_run(), timeout=2.0))


def test_async_streaming_early_close_cancels_pending_and_closes_generators():
    events: List[str] = []

    class _SlowSiblingLLM:
        async def agenerate_streaming(self, prompt: str):
            kind = "vector" if "Phrases related to the query:" in prompt else "raw"
            try:
                if kind == "raw":
                    yield "R1"
                    await asyncio.sleep(10)
                    yield "R2"
                else:
                    await asyncio.sleep(10)
                    yield "V1"
            except asyncio.CancelledError:
                events.append(f"{kind}_cancelled")
                raise
            finally:
                events.append(f"{kind}_closed")

    op = AnswerSynthesize(
        llm=cast(BaseLLM, _SlowSiblingLLM()),
        question="test?",
        raw_answer=True,
        vector_only_answer=True,
        graph_only_answer=False,
        graph_vector_answer=False,
    )
    context: Dict[str, object] = {"query": "test?", "vector_result": ["fact"]}

    async def _consume_one():
        received = []
        async with aclosing(op.run_streaming(context)) as stream:
            async for item in stream:
                received.append(item.get("raw_answer"))
                break
        assert "raw_closed" in events
        assert "vector_cancelled" in events
        assert "vector_closed" in events
        return received

    received = asyncio.run(asyncio.wait_for(_consume_one(), timeout=2.0))

    assert received == ["R1"]


def test_async_streaming_supports_bare_async_iterator_without_aclose():
    class _BareAsyncIterator:
        def __init__(self, tokens):
            self._tokens = iter(tokens)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._tokens)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class _IteratorLLM:
        def agenerate_streaming(self, prompt: str):
            return _BareAsyncIterator(["hello ", "world"])

    op = AnswerSynthesize(
        llm=cast(BaseLLM, _IteratorLLM()),
        question="test?",
        raw_answer=True,
        vector_only_answer=False,
        graph_only_answer=False,
        graph_vector_answer=False,
    )
    context: Dict[str, object] = {"query": "test?"}

    async def _collect():
        return [dict(item) async for item in op.run_streaming(context)]

    chunks = asyncio.run(asyncio.wait_for(_collect(), timeout=2.0))

    assert [c["raw_answer"] for c in chunks] == ["hello ", "hello world"]
