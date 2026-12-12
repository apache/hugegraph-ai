# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from unittest.mock import Mock

import pytest

from hugegraph_mcp import config as config_module
from hugegraph_mcp.envelope import ErrorType, envelope_err, envelope_ok
from hugegraph_mcp.tools import graph_rag_query as graph_rag_query_module


@pytest.fixture(autouse=True)
def _allow_ai_graph_readonly(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_AI_GRAPH_READONLY", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_AI_GENERATED_GREMLIN", "true")
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    yield
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)


def _recall_ok(
    graph: str = "hugegraph",
    graphspace: str | None = "DEFAULT",
    server: str = "http://127.0.0.1:8080",
) -> dict:
    return envelope_ok(
        {
            "graph_recall": {
                "query": "Who works on GraphRAG?",
                "keywords": ["GraphRAG"],
                "match_vids": ["person:1"],
            },
            "graph_target": {"graph": graph, "graphspace": graphspace, "server": server},
        }
    )


def _default_payload(**overrides):
    payload = {
        "query": "Who works on GraphRAG?",
        "max_graph_items": 30,
        "topk_return_results": 20,
        "vector_dis_threshold": 0.9,
        "topk_per_keyword": 1,
        "gremlin_tmpl_num": -1,
        "rerank_method": "bleu",
        "near_neighbor_first": False,
        "custom_priority_info": "",
        "get_vertex_only": False,
        "client_config": {
            "url": "http://127.0.0.1:8080",
            "graph": "hugegraph",
            "gs": "DEFAULT",
        },
    }
    payload.update(overrides)
    return payload


def test_graph_rag_query_returns_recall_payload(monkeypatch):
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("Who works on GraphRAG?")

    assert result["ok"] is True
    assert result["data"]["graph_recall"]["match_vids"] == ["person:1"]
    post.assert_called_once_with("/rag/graph", json=_default_payload())


def test_graph_rag_query_forwards_optional_parameters(monkeypatch):
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query(
        "Who works on GraphRAG?",
        max_graph_items=10,
        topk_return_results=5,
        vector_dis_threshold=0.8,
        topk_per_keyword=2,
        gremlin_tmpl_num=0,
        rerank_method="reranker",
        near_neighbor_first=True,
        custom_priority_info="Prefer the GraphRAG team",
        get_vertex_only=True,
        gremlin_prompt="custom prompt",
    )

    assert result["ok"] is True
    post.assert_called_once_with(
        "/rag/graph",
        json=_default_payload(
            max_graph_items=10,
            topk_return_results=5,
            vector_dis_threshold=0.8,
            topk_per_keyword=2,
            gremlin_tmpl_num=0,
            rerank_method="reranker",
            near_neighbor_first=True,
            custom_priority_info="Prefer the GraphRAG team",
            get_vertex_only=True,
            gremlin_prompt="custom prompt",
        ),
    )


@pytest.mark.parametrize("query", ["", "   ", None, 123])
def test_graph_rag_query_rejects_invalid_query(monkeypatch, query):
    post = Mock()
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query(query)

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    post.assert_not_called()


@pytest.mark.parametrize(
    "overrides, field",
    [
        ({"max_graph_items": 0}, "max_graph_items"),
        ({"topk_return_results": 0}, "topk_return_results"),
        ({"topk_per_keyword": 0}, "topk_per_keyword"),
        ({"max_graph_items": True}, "max_graph_items"),
        ({"vector_dis_threshold": -0.1}, "vector_dis_threshold"),
        ({"vector_dis_threshold": float("nan")}, "vector_dis_threshold"),
        ({"vector_dis_threshold": float("inf")}, "vector_dis_threshold"),
        ({"rerank_method": "unknown"}, "rerank_method"),
        ({"near_neighbor_first": "true"}, "near_neighbor_first"),
        ({"get_vertex_only": 1}, "get_vertex_only"),
        ({"custom_priority_info": 123}, "custom_priority_info"),
        ({"gremlin_prompt": 123}, "gremlin_prompt"),
        ({"gremlin_tmpl_num": 501}, "gremlin_tmpl_num"),
    ],
)
def test_graph_rag_query_rejects_invalid_parameters(monkeypatch, overrides, field):
    post = Mock()
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query", **overrides)

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    assert result["error"]["details"]["field"] == field
    post.assert_not_called()


def test_graph_rag_query_disables_generated_gremlin_without_opt_in(monkeypatch):
    monkeypatch.delenv("HUGEGRAPH_MCP_AI_GENERATED_GREMLIN", raising=False)
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock()
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query", gremlin_tmpl_num=1)

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.FEATURE_DISABLED.value
    assert result["error"]["details"]["reason"] == "generated_gremlin_hard_budget_missing"
    post.assert_not_called()


def test_graph_rag_query_defaults_to_subgraph_only(monkeypatch):
    monkeypatch.delenv("HUGEGRAPH_MCP_AI_GENERATED_GREMLIN", raising=False)
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is True
    post.assert_called_once_with("/rag/graph", json=_default_payload(query="query"))


def test_graph_rag_query_accepts_non_positive_template_num(monkeypatch):
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query", gremlin_tmpl_num=-1)

    assert result["ok"] is True
    post.assert_called_once_with("/rag/graph", json=_default_payload(query="query", gremlin_tmpl_num=-1))


def test_graph_rag_query_propagates_ai_disabled(monkeypatch):
    disabled = envelope_err(ErrorType.FEATURE_DISABLED, "AI calls are disabled by configuration")
    post = Mock(return_value=disabled)
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result is disabled
    assert result["ok"] is False


def test_graph_rag_query_propagates_ai_error(monkeypatch):
    upstream_error = envelope_err(ErrorType.HUGEGRAPH_AI_UNAVAILABLE, "AI service is unavailable")
    post = Mock(return_value=upstream_error)
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result is upstream_error
    assert result["ok"] is False


def test_graph_rag_query_rejects_malformed_ai_response(monkeypatch):
    post = Mock(return_value=envelope_ok({"not_recall": True}))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.FLOW_EXECUTION_FAILED.value
    assert "invalid GraphRAG response" in result["error"]["message"]


def test_graph_rag_query_bounds_malformed_ai_response_details(monkeypatch):
    post = Mock(return_value=envelope_ok({"payload": "x" * 200000}))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    details = result["error"]["details"]
    assert details == {"reason": "invalid_graph_recall_response", "response_type": "dict"}
    assert "payload" not in str(details)


def test_graph_rag_query_accepts_distance_threshold_above_one(monkeypatch):
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query", vector_dis_threshold=1.5)

    assert result["ok"] is True
    post.assert_called_once_with("/rag/graph", json=_default_payload(query="query", vector_dis_threshold=1.5))


def test_graph_rag_query_caps_size_parameters_to_configured_limit(monkeypatch):
    post = Mock(return_value=_recall_ok())
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query(
        "query",
        max_graph_items=200,
        topk_return_results=200,
        topk_per_keyword=200,
    )

    assert result["ok"] is True
    post.assert_called_once_with(
        "/rag/graph",
        json=_default_payload(
            query="query",
            max_graph_items=100,
            topk_return_results=100,
            topk_per_keyword=100,
        ),
    )
    assert any("capped" in warning for warning in result["warnings"])


def test_graph_rag_query_rejects_oversized_recall(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_RESULT_ITEMS", "2")
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock(
        return_value=envelope_ok(
            {
                "graph_recall": {
                    "query": "query",
                    "graph_result": ["a", "b", "c"],
                },
                "graph_target": {
                    "graph": "hugegraph",
                    "graphspace": "DEFAULT",
                    "server": "http://127.0.0.1:8080",
                },
            }
        )
    )
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    assert "max_result_items" in result["error"]["details"]["exceeded"]


def test_graph_rag_query_allows_recall_larger_than_max_graph_items(monkeypatch):
    # max_graph_items limits each matched vertex's neighbour query; it must not
    # cap the aggregate recall that topk_return_results already bounds.
    post = Mock(
        return_value=envelope_ok(
            {
                "graph_recall": {
                    "query": "query",
                    "graph_result": [f"path-{index}" for index in range(15)],
                },
                "graph_target": {
                    "graph": "hugegraph",
                    "graphspace": "DEFAULT",
                    "server": "http://127.0.0.1:8080",
                },
            }
        )
    )
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query(
        "query",
        max_graph_items=10,
        topk_return_results=20,
    )

    assert result["ok"] is True
    assert len(result["data"]["graph_recall"]["graph_result"]) == 15


def test_graph_rag_query_binds_request_to_configured_graph(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_GRAPH", "target_graph")
    monkeypatch.setenv("HUGEGRAPH_GRAPHSPACE", "target_space")
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock(return_value=_recall_ok("target_graph", "target_space"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is True
    post.assert_called_once_with(
        "/rag/graph",
        json=_default_payload(
            query="query",
            client_config={
                "url": "http://127.0.0.1:8080",
                "graph": "target_graph",
                "gs": "target_space",
            },
        ),
    )


def test_graph_rag_query_uses_expected_ai_server_alias(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_AI_GRAPH_URL", "http://server:8080")
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock(return_value=_recall_ok(server="http://server:8080"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is True
    post.assert_called_once_with(
        "/rag/graph",
        json=_default_payload(
            query="query",
            client_config={
                "url": "http://server:8080",
                "graph": "hugegraph",
                "gs": "DEFAULT",
            },
        ),
    )


def test_graph_rag_query_rejects_server_outside_expected_ai_alias(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_AI_GRAPH_URL", "http://server:8080")
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock(return_value=_recall_ok(server="http://other-server:8080"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    assert result["error"]["details"]["expected"]["server"] == "http://server:8080"


def test_graph_rag_query_rejects_missing_ai_target_attestation(monkeypatch):
    post = Mock(
        return_value=envelope_ok(
            {
                "graph_recall": {
                    "query": "query",
                    "match_vids": ["person:1"],
                }
            }
        )
    )
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.FLOW_EXECUTION_FAILED.value
    assert result["error"]["details"]["reason"] == "graph_target_missing"


def test_graph_rag_query_rejects_mismatched_ai_target(monkeypatch):
    post = Mock(return_value=_recall_ok("other_graph", "DEFAULT"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    assert result["error"]["details"]["actual"]["graph"] == "other_graph"


def test_graph_rag_query_rejects_mismatched_ai_server(monkeypatch):
    post = Mock(return_value=_recall_ok(server="http://other-server:8080"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value
    assert result["error"]["details"]["actual"]["server"] == "http://other-server:8080"


def test_graph_rag_query_bounds_mismatched_target_details(monkeypatch):
    post = Mock(return_value=_recall_ok("x" * 5000, "DEFAULT"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    actual_graph = result["error"]["details"]["actual"]["graph"]
    assert actual_graph.endswith("...")
    assert len(actual_graph) <= 131


def test_graph_rag_query_bounds_mismatched_server_details(monkeypatch):
    post = Mock(return_value=_recall_ok(server="http://" + "a" * 5000))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    actual_server = result["error"]["details"]["actual"]["server"]
    assert actual_server.endswith("...")
    assert len(actual_server) <= 131


def test_graph_rag_query_requires_exact_ai_server_spelling(monkeypatch):
    post = Mock(return_value=_recall_ok(server="http://localhost:8080"))
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.VALIDATION_ERROR.value


def test_graph_rag_query_rejects_missing_ai_server_attestation(monkeypatch):
    post = Mock(
        return_value=envelope_ok(
            {
                "graph_recall": {"query": "query", "match_vids": ["person:1"]},
                "graph_target": {"graph": "hugegraph", "graphspace": "DEFAULT"},
            }
        )
    )
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.FLOW_EXECUTION_FAILED.value
    assert result["error"]["details"]["reason"] == "graph_target_server_missing"


def test_graph_rag_query_requires_ai_graph_readonly_assertion(monkeypatch):
    monkeypatch.delenv("HUGEGRAPH_MCP_AI_GRAPH_READONLY", raising=False)
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    post = Mock()
    monkeypatch.setattr(graph_rag_query_module, "post", post)

    result = graph_rag_query_module.graph_rag_query("query")

    assert result["ok"] is False
    assert result["error"]["type"] == ErrorType.FEATURE_DISABLED.value
    assert result["error"]["details"]["reason"] == "ai_graph_readonly_assertion_missing"
    post.assert_not_called()
