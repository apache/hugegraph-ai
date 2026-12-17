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

"""Nodes must hand one locked LLM snapshot to the client factory."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.contract

_WK_INPUTS = {
    "schema_build": SimpleNamespace(texts=None, query_examples=None, few_shot_schema=None, data_json=None),
    "text2gremlin": SimpleNamespace(gremlin_prompt=None, data_json=None),
    "prompt_generate": SimpleNamespace(
        source_text="source", scenario="scenario", example_name="example", data_json=None
    ),
    "extract_info": SimpleNamespace(
        example_prompt="example", extract_type="triples", review_options=None, data_json=None
    ),
    "merge_rerank": SimpleNamespace(
        graph_ratio=None,
        rerank_method=None,
        near_neighbor_first=None,
        custom_related_information=None,
        topk_return_results=None,
        data_json=None,
    ),
}

_CASES = [
    ("nodes.llm_node.schema_build", "SchemaBuildNode", "get_chat_llm", "SchemaBuilder"),
    ("nodes.llm_node.text2gremlin", "Text2GremlinNode", "get_text2gql_llm", "GremlinGenerateSynthesize"),
    ("nodes.llm_node.prompt_generate", "PromptGenerateNode", "get_chat_llm", "PromptGenerate"),
    ("nodes.llm_node.extract_info", "ExtractNode", "get_chat_llm", "InfoExtract"),
    ("nodes.common_node.merge_rerank_node", "MergeRerankNode", "get_embedding", "MergeDedupRerank"),
]


@pytest.mark.parametrize(("module_path", "node_name", "factory_name", "operator_name"), _CASES)
def test_node_builds_llm_client_from_one_snapshot(monkeypatch, module_path, node_name, factory_name, operator_name):
    """Passing the live llm_settings can split api_key from api_base on reload."""
    from importlib import import_module

    module = import_module(f"hugegraph_llm.{module_path}")
    snapshot = object()
    snapshot_fn = Mock(return_value=snapshot)
    factory = Mock(return_value=object())
    monkeypatch.setattr(module, "snapshot_llm_settings", snapshot_fn)
    monkeypatch.setattr(module, factory_name, factory)
    monkeypatch.setattr(module, operator_name, Mock())

    node = getattr(module, node_name)()
    node.wk_input = _WK_INPUTS[module_path.rsplit(".", 1)[-1].replace("merge_rerank_node", "merge_rerank")]
    node.context = Mock()
    node.context.to_json.return_value = {}

    assert node.node_init().isErr() is False
    snapshot_fn.assert_called_once_with()
    factory.assert_called_once_with(snapshot)
