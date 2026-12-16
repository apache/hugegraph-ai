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

from hugegraph_llm.flows import update_vid_embeddings as module
from hugegraph_llm.flows.update_vid_embeddings import UpdateVidEmbeddingsFlow
from hugegraph_llm.state.ai_state import WkFlowInput


def test_prepare_snapshots_one_graph_target(monkeypatch):
    monkeypatch.setattr(module.huge_settings, "graph_url", "http://snapshot:8080")
    monkeypatch.setattr(module.huge_settings, "graph_name", "graph_a")
    monkeypatch.setattr(module.huge_settings, "graph_user", "user_a")
    monkeypatch.setattr(module.huge_settings, "graph_pwd", "pwd_a")
    monkeypatch.setattr(module.huge_settings, "graph_space", "space_a")

    prepared_input = WkFlowInput()
    UpdateVidEmbeddingsFlow().prepare(prepared_input)

    assert prepared_input.graph_client_config == {
        "url": "http://snapshot:8080",
        "graph": "graph_a",
        "user": "user_a",
        "pwd": "pwd_a",
        "graphspace": "space_a",
    }


def test_fetch_node_uses_captured_target_after_config_change(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from hugegraph_llm.nodes.hugegraph_node.fetch_graph_data import FetchGraphDataNode
    from hugegraph_llm.utils import hugegraph_utils

    monkeypatch.setattr(module.huge_settings, "graph_url", "http://snapshot:8080")
    monkeypatch.setattr(module.huge_settings, "graph_name", "graph_a")
    monkeypatch.setattr(module.huge_settings, "graph_user", "user_a")
    monkeypatch.setattr(module.huge_settings, "graph_pwd", "pwd_a")
    monkeypatch.setattr(module.huge_settings, "graph_space", "space_a")
    prepared_input = WkFlowInput()
    UpdateVidEmbeddingsFlow().prepare(prepared_input)

    monkeypatch.setattr(module.huge_settings, "graph_url", "http://changed:8080")
    monkeypatch.setattr(module.huge_settings, "graph_name", "graph_b")
    factory = Mock()
    monkeypatch.setattr(hugegraph_utils, "PyHugeClient", factory)
    node = FetchGraphDataNode()
    node.context = SimpleNamespace()
    node.wk_input = prepared_input

    node.node_init()

    factory.assert_called_once_with(
        url="http://snapshot:8080",
        graph="graph_a",
        user="user_a",
        pwd="pwd_a",
        graphspace="space_a",
    )
