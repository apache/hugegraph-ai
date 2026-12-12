#  Licensed to the Apache Software Foundation (ASF) under one or more
#  contributor license agreements.  See the NOTICE file distributed with
#  this work for additional information regarding copyright ownership.
#  The ASF licenses this file to You under the Apache License, Version 2.0
#  (the "License"); you may not use this file except in compliance with
#  the License.  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from typing import Optional

from pyhugegraph.client import PyHugeClient

from hugegraph_llm.nodes.base_node import BaseNode
from hugegraph_llm.operators.hugegraph_op.fetch_graph_data import FetchGraphData
from hugegraph_llm.state.ai_state import WkFlowInput, WkFlowState
from hugegraph_llm.utils.hugegraph_utils import _normalize_graph_url, snapshot_graph_connection


class FetchGraphDataNode(BaseNode):
    fetch_graph_data_op: FetchGraphData
    context: Optional[WkFlowState] = None
    wk_input: Optional[WkFlowInput] = None
    fetch_all_vids: bool = False

    def __init__(self, fetch_all_vids: bool = False):
        super().__init__()
        self.fetch_all_vids = fetch_all_vids

    def node_init(self):
        conn = getattr(self.wk_input, "graph_client_config", None)
        if conn is None:
            conn = snapshot_graph_connection()
            if self.wk_input is not None:
                self.wk_input.graph_client_config = dict(conn)
        client = PyHugeClient(
            url=_normalize_graph_url(conn["url"]),
            graph=conn["graph"],
            user=conn["user"],
            pwd=conn["pwd"],
            graphspace=conn["graphspace"],
        )
        self.fetch_graph_data_op = FetchGraphData(client)
        return super().node_init()

    def operator_schedule(self, data_json):
        if self.fetch_all_vids:
            return self.fetch_graph_data_op.run(data_json, fetch_all_vids=True)
        return self.fetch_graph_data_op.run(data_json)
