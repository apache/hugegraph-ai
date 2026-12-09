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

from unittest.mock import Mock

from hugegraph_llm.nodes.llm_node.schema_build import SchemaBuildNode
from hugegraph_llm.state.ai_state import WkFlowInput, WkFlowState


def _make_node(monkeypatch, *, texts=None, query_examples=None, few_shot_schema=None):
    monkeypatch.setattr("hugegraph_llm.nodes.llm_node.schema_build.get_chat_llm", lambda _settings: Mock())
    node = SchemaBuildNode()
    node.wk_input = WkFlowInput()
    node.wk_input.texts = texts
    node.wk_input.query_examples = query_examples
    node.wk_input.few_shot_schema = few_shot_schema
    node.context = WkFlowState()
    return node


def test_schema_build_node_accepts_pre_parsed_inputs(monkeypatch):
    examples = [{"description": "find Alice", "gremlin": "g.V().has('name', 'Alice')"}]
    schema = {"vertexlabels": [{"name": "person", "properties": ["name"]}]}
    node = _make_node(
        monkeypatch,
        texts=["Alice works at BobCorp."],
        query_examples=examples,
        few_shot_schema=schema,
    )

    status = node.node_init()

    assert status.isOK()
    assert node.context.raw_texts == ["Alice works at BobCorp."]
    assert node.context.query_examples == examples
    assert node.context.few_shot_schema == schema


def test_schema_build_node_parses_json_strings_and_empty_list_fallback(monkeypatch):
    node = _make_node(
        monkeypatch,
        texts="Alice works at BobCorp.",
        query_examples='[{"description": "find", "gremlin": "g.V()"}, {"invalid": true}]',
        few_shot_schema="[]",
    )

    status = node.node_init()

    assert status.isOK()
    assert node.context.raw_texts == ["Alice works at BobCorp."]
    assert node.context.query_examples == [{"description": "find", "gremlin": "g.V()"}]
    assert node.context.few_shot_schema == {}


def test_schema_build_node_rejects_invalid_types_and_malformed_json(monkeypatch):
    bad_examples_json = _make_node(monkeypatch, texts=["hi"], query_examples="{not-json")
    assert bad_examples_json.node_init().isErr()

    non_list_examples = _make_node(monkeypatch, texts=["hi"], query_examples="123")
    assert non_list_examples.node_init().isErr()

    bad_schema_json = _make_node(monkeypatch, texts=["hi"], few_shot_schema="{not-json")
    assert bad_schema_json.node_init().isErr()

    non_dict_schema = _make_node(monkeypatch, texts=["hi"], few_shot_schema="123")
    assert non_dict_schema.node_init().isErr()
