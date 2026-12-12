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

from hugegraph_llm.nodes.hugegraph_node import graph_query_node as module


def test_generation_failure_still_runs_subgraph_fallback():
    node = SimpleNamespace(
        _num_gremlin_generate_example=1,
        init_client=lambda context: None,
        _gremlin_generate_query=Mock(side_effect=RuntimeError("generation failed")),
        _subgraph_query=Mock(return_value={"graph_result": ["fallback"]}),
    )

    result = module.GraphQueryNode.operator_schedule(node, {"query": "find"})

    node._subgraph_query.assert_called_once()
    assert result["graph_result"] == ["fallback"]


def test_node_init_uses_request_scoped_graph_connection(monkeypatch):
    node = module.GraphQueryNode("connection-test")
    node.context = SimpleNamespace()
    node.wk_input = SimpleNamespace(
        graph_client_config={
            "url": "http://snapshot:8080",
            "graph": "graph_a",
            "user": "user_a",
            "pwd": "pwd_a",
            "graphspace": "space_a",
        },
        max_deep=None,
        max_graph_items=None,
        prop_to_match=None,
        gremlin_tmpl_num=None,
        gremlin_prompt=None,
        max_v_prop_len=None,
        max_e_prop_len=None,
        data_json=None,
    )
    factory = Mock()
    monkeypatch.setattr(module, "PyHugeClient", factory)

    node.node_init()

    factory.assert_called_once_with(
        url="http://snapshot:8080",
        graph="graph_a",
        user="user_a",
        pwd="pwd_a",
        graphspace="space_a",
        timeout=(0.5, module.huge_settings.graph_gremlin_execute_timeout),
    )
