# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from types import SimpleNamespace
from unittest.mock import Mock

from hugegraph_llm.models.embeddings.init_embedding import Embeddings
from hugegraph_llm.models.llms.init_llm import LLMs
from hugegraph_llm.nodes.hugegraph_node import graph_query_node as module
from hugegraph_llm.operators.operator_list import OperatorList
from hugegraph_llm.utils import vector_index_utils


class _FakeVectorIndex:
    @classmethod
    def exist(cls, name):
        return True

    @classmethod
    def from_name(cls, dim, name):
        instance = Mock()
        instance.search.return_value = []
        return instance


class _FakeLLM:
    def generate(self, prompt):
        return "```gremlin\ng.V().limit(1)\n```"


def test_default_gremlin_generation_path_reaches_execution(monkeypatch):
    embedding = Mock()
    embedding.get_embedding_dim.return_value = 4
    embedding.get_texts_embeddings.return_value = [[0.0, 0.0, 0.0, 0.0]]
    monkeypatch.setattr(Embeddings, "get_embedding", lambda self: embedding)
    monkeypatch.setattr(LLMs, "get_text2gql_llm", lambda self, **kwargs: _FakeLLM())
    monkeypatch.setattr(vector_index_utils, "get_vector_index_class", lambda name: _FakeVectorIndex)

    client = Mock()
    client.gremlin().exec.return_value = {"data": [{"id": "1"}]}
    node = SimpleNamespace(
        operator_list=OperatorList(None, None),
        _num_gremlin_generate_example=1,
        gremlin_prompt="",
        _client=client,
    )

    context = module.GraphQueryNode._gremlin_generate_query(
        node,
        {"query": "find one vertex", "simple_schema": ""},
    )

    assert context["graph_result_flag"] == 1
    client.gremlin().exec.assert_called_once_with(gremlin="g.V().limit(1)")


def test_zero_template_generation_uses_no_example_and_executes(monkeypatch):
    prompts = []

    class _RecordingLLM:
        def generate(self, prompt):
            prompts.append(prompt)
            return "```gremlin\ng.V().limit(1)\n```"

    embedding = Mock()
    embedding.get_embedding_dim.return_value = 4
    monkeypatch.setattr(Embeddings, "get_embedding", lambda self: embedding)
    monkeypatch.setattr(LLMs, "get_text2gql_llm", lambda self, **kwargs: _RecordingLLM())

    client = Mock()
    client.gremlin().exec.return_value = {"data": [{"id": "1"}]}
    node = SimpleNamespace(
        operator_list=OperatorList(None, None),
        _num_gremlin_generate_example=0,
        gremlin_prompt="",
        _client=client,
        init_client=lambda context: None,
    )
    node._gremlin_generate_query = lambda context: module.GraphQueryNode._gremlin_generate_query(node, context)

    context = module.GraphQueryNode.operator_schedule(
        node,
        {"query": "find one vertex", "simple_schema": ""},
    )

    assert context["graph_result_flag"] == 1
    assert len(prompts) == 2
    assert all("who is peter" not in prompt for prompt in prompts)
    assert all("g.V().has('name', 'peter')" not in prompt for prompt in prompts)
    client.gremlin().exec.assert_called_once_with(gremlin="g.V().limit(1)")
