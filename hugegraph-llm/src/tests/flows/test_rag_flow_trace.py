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

"""The /rag trace must travel from the request through the flow state."""

from hugegraph_llm.flows.rag_flow_graph_only import RAGGraphOnlyFlow
from hugegraph_llm.flows.rag_flow_graph_vector import RAGGraphVectorFlow
from hugegraph_llm.state.ai_state import WkFlowInput, WkFlowState

ANSWERS = {
    "raw_answer": "raw",
    "vector_only_answer": "vector",
    "graph_only_answer": "graph",
    "graph_vector_answer": "graph+vector",
}

TRACE = {
    "keywords": ["alice"],
    "match_vids": ["1:alice"],
    "graph_result_flag": 1,
    "gremlin": "g.V().limit(1)",
    "graph_result": [{"id": "1:alice"}],
    "vertex_degree_list": [],
}


class _State:
    def __init__(self, payload):
        self._payload = payload

    def to_json(self):
        return self._payload


class _Pipeline:
    def __init__(self, payload):
        self._payload = payload

    def getGParamWithNoEmpty(self, _name):
        return _State(self._payload)


def _prepare(flow, **kwargs):
    prepared_input = WkFlowInput()
    flow.prepare(prepared_input, query="q", **kwargs)
    return prepared_input


def test_prepare_puts_include_trace_in_the_state_json():
    # The data_json keys are copied into WkFlowState; missing this key was why
    # the trace stayed empty even though post_deal looked correct.
    for flow in (RAGGraphOnlyFlow(), RAGGraphVectorFlow()):
        prepared_input = _prepare(flow, include_trace=True)
        assert prepared_input.include_trace is True
        assert prepared_input.data_json["include_trace"] is True

        state = WkFlowState()
        state.assign_from_json(prepared_input.data_json)
        assert state.to_json()["include_trace"] is True


def test_prepare_defaults_to_no_trace():
    for flow in (RAGGraphOnlyFlow(), RAGGraphVectorFlow()):
        prepared_input = _prepare(flow)
        assert prepared_input.data_json["include_trace"] is False


def test_graph_vector_post_deal_keeps_answer_contract_by_default():
    flow = RAGGraphVectorFlow()
    assert flow.post_deal(_Pipeline(dict(ANSWERS, **TRACE))) == ANSWERS


def test_graph_vector_post_deal_returns_trace_when_requested():
    payload = dict(ANSWERS, **TRACE, include_trace=True)
    assert RAGGraphVectorFlow().post_deal(_Pipeline(payload)) == payload


def test_graph_only_post_deal_returns_trace_when_requested():
    payload = dict(ANSWERS, **TRACE, include_trace=True)
    assert RAGGraphOnlyFlow().post_deal(_Pipeline(payload)) == payload


def test_graph_only_post_deal_keeps_answer_contract_by_default():
    flow = RAGGraphOnlyFlow()
    assert flow.post_deal(_Pipeline(dict(ANSWERS, **TRACE))) == ANSWERS


def test_generated_gremlin_is_kept_and_reset_on_the_workflow_state(monkeypatch):
    # BaseNode.run copies operator_schedule's dict through assign_from_json.
    # A missing state field drops gremlin before the trace can see it.
    from unittest.mock import Mock

    from hugegraph_llm.nodes.hugegraph_node import graph_query_node as gqn

    client = Mock()
    client.gremlin.return_value.exec.return_value = {"data": [{"id": 1}]}
    monkeypatch.setattr(gqn, "PyHugeClient", Mock(return_value=client))
    synthesize = Mock()
    synthesize.run.return_value = {"result": "g.V().limit(1)", "raw_result": "g.V()"}
    operator_list = Mock()
    operator_list.gremlin_generate_synthesize.return_value = synthesize
    monkeypatch.setattr(gqn, "OperatorList", Mock(return_value=operator_list))

    state = WkFlowState()
    state.setup()
    state.query = "who"
    state.simple_schema = "schema"
    state.match_vids = []
    wk_input = WkFlowInput()
    wk_input.gremlin_tmpl_num = 1
    wk_input.gremlin_prompt = "prompt"

    node = gqn.GraphQueryNode()
    node.wk_input = wk_input
    node.context = state
    status = node.run()

    assert not status.isErr()
    assert state.gremlin == "g.V().limit(1)"
    state.setup()
    assert state.gremlin is None


def test_schedule_runs_the_real_graph_only_flow_with_stubbed_nodes(monkeypatch):
    # Review asked for one path that builds the real flow and still returns
    # both the answer and the trace. Node work is stubbed. node_init calls the
    # base implementation so the state is copied, but subclass init that dials
    # 127.0.0.1:8080 is not. Scheduling is not stubbed.
    from hugegraph_llm.flows import FlowName
    from hugegraph_llm.flows.scheduler import Scheduler
    from hugegraph_llm.nodes.common_node.merge_rerank_node import MergeRerankNode
    from hugegraph_llm.nodes.hugegraph_node.graph_query_node import GraphQueryNode
    from hugegraph_llm.nodes.hugegraph_node.schema import SchemaNode
    from hugegraph_llm.nodes.index_node.semantic_id_query_node import SemanticIdQueryNode
    from hugegraph_llm.nodes.llm_node.answer_synthesize_node import AnswerSynthesizeNode
    from hugegraph_llm.nodes.llm_node.keyword_extract_node import KeywordExtractNode

    calls = {"synthesize": 0}

    def keep_workflow_state(self):
        # Subclass node_init opens a HugeGraph client. BaseNode.node_init only
        # copies prepared_input.data_json into the workflow state, which is
        # where include_trace is set. A no-op skips that copy, so post_deal
        # drops the trace and the gremlin assertion cannot pass.
        from hugegraph_llm.nodes.base_node import BaseNode

        return BaseNode.node_init(self)

    def trace_only(self, data_json):
        # Retrieval nodes deliberately do not return answers, so the answer
        # assertion below can only pass if AnswerSynthesizeNode actually ran.
        return dict(TRACE)

    def synthesize(self, data_json):
        calls["synthesize"] += 1
        return dict(TRACE, **ANSWERS)

    retrieval_nodes = (
        KeywordExtractNode,
        SemanticIdQueryNode,
        SchemaNode,
        GraphQueryNode,
        MergeRerankNode,
    )
    for node_cls in (*retrieval_nodes, AnswerSynthesizeNode):
        monkeypatch.setattr(node_cls, "node_init", keep_workflow_state)
    for node_cls in retrieval_nodes:
        monkeypatch.setattr(node_cls, "operator_schedule", trace_only)
    monkeypatch.setattr(AnswerSynthesizeNode, "operator_schedule", synthesize)

    res = Scheduler().schedule_flow(
        FlowName.RAG_GRAPH_ONLY,
        query="who is alice",
        graph_only_answer=True,
        include_trace=True,
    )
    assert calls["synthesize"] == 1
    assert res["graph_only_answer"] == "graph"
    assert res["gremlin"] == "g.V().limit(1)"
    assert res["keywords"] == ["alice"]
    assert res["include_trace"] is True


def test_rag_answer_returns_trace_as_the_fifth_element(monkeypatch):
    # The /rag endpoint path: TRACE_FIELDS filtering and the 5-tuple return
    # are the parts that used to silently disagree with the graph response.
    from hugegraph_llm.demo.rag_demo import rag_block

    class _RecordingScheduler:
        def __init__(self):
            self.kwargs = None

        def schedule_flow(self, _flow_key, **kwargs):
            self.kwargs = kwargs
            # rag_answer copies returned fields and does not blank answers the
            # request flags turned off. Return only the enabled answer.
            return {
                "graph_only_answer": "graph",
                **TRACE,
                "include_trace": kwargs["include_trace"],
            }

    scheduler = _RecordingScheduler()
    monkeypatch.setattr(
        rag_block.SchedulerSingleton,
        "get_instance",
        classmethod(lambda _cls: scheduler),
    )

    result = rag_block.rag_answer(
        text="who is alice",
        raw_answer=False,
        vector_only_answer=False,
        graph_only_answer=True,
        graph_vector_answer=False,
        graph_ratio=0.5,
        rerank_method="bleu",
        near_neighbor_first=False,
        custom_related_information="",
        answer_prompt="",
        keywords_extract_prompt="",
        include_trace=True,
    )

    assert scheduler.kwargs["include_trace"] is True
    assert len(result) == 5
    assert result[:4] == ("", "", "graph", "")
    assert result[4] == {key: TRACE[key] for key in rag_block.TRACE_FIELDS}


def test_rag_answer_keeps_the_four_tuple_by_default(monkeypatch):
    from hugegraph_llm.demo.rag_demo import rag_block

    class _RecordingScheduler:
        def schedule_flow(self, _flow_key, **kwargs):
            assert kwargs["include_trace"] is False
            return {"graph_only_answer": "graph", **TRACE}

    monkeypatch.setattr(
        rag_block.SchedulerSingleton,
        "get_instance",
        classmethod(lambda _cls: _RecordingScheduler()),
    )

    result = rag_block.rag_answer(
        text="who is alice",
        raw_answer=False,
        vector_only_answer=False,
        graph_only_answer=True,
        graph_vector_answer=False,
        graph_ratio=0.5,
        rerank_method="bleu",
        near_neighbor_first=False,
        custom_related_information="",
        answer_prompt="",
        keywords_extract_prompt="",
    )

    assert result == ("", "", "graph", "")


def test_graph_only_recall_only_mode_still_returns_the_state():
    # Existing behaviour used by the text2gremlin recall path must survive.
    payload = dict(ANSWERS, **TRACE, is_graph_rag_recall=True)
    assert RAGGraphOnlyFlow().post_deal(_Pipeline(payload)) == payload
