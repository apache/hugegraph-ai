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

"""GraphRAG recall — query HugeGraph-AI /rag/graph through MCP.

The tool is read-only with respect to HugeGraph: it asks HugeGraph-AI to recall
graph context for a natural-language query and returns the recall payload in the
standard MCP envelope. AI access stays behind HUGEGRAPH_MCP_ALLOW_AI, and the
generated-Gremlin execution path stays behind the explicit
HUGEGRAPH_MCP_AI_GRAPH_READONLY assertion.
"""

import math
from typing import Any
from urllib.parse import urlsplit

from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.envelope import ErrorType, envelope_err
from hugegraph_mcp.gremlin_tools import _gremlin_output_guard_error
from hugegraph_mcp.hugegraph_ai_client import post

_RERANK_METHODS = frozenset({"bleu", "reranker"})
MAX_LIMIT = 500


def graph_rag_query(
    query: str,
    *,
    max_graph_items: int = 30,
    topk_return_results: int = 20,
    vector_dis_threshold: float = 0.9,
    topk_per_keyword: int = 1,
    gremlin_tmpl_num: int = -1,
    rerank_method: str = "bleu",
    near_neighbor_first: bool = False,
    custom_priority_info: str = "",
    get_vertex_only: bool = False,
    gremlin_prompt: str | None = None,
) -> dict[str, Any]:
    """Recall graph context for a query through HugeGraph-AI GraphRAG.

    Returns the upstream ``graph_recall`` payload unchanged inside the standard
    envelope. The tool never writes to HugeGraph. Parameter validation happens
    before the AI call so malformed requests do not reach the service.
    """

    validation_error = _validate_parameters(
        query=query,
        max_graph_items=max_graph_items,
        topk_return_results=topk_return_results,
        vector_dis_threshold=vector_dis_threshold,
        topk_per_keyword=topk_per_keyword,
        gremlin_tmpl_num=gremlin_tmpl_num,
        rerank_method=rerank_method,
        near_neighbor_first=near_neighbor_first,
        custom_priority_info=custom_priority_info,
        get_vertex_only=get_vertex_only,
        gremlin_prompt=gremlin_prompt,
    )
    if validation_error is not None:
        return validation_error

    cfg = MCPConfig.from_env()
    if not cfg.ai_graph_readonly:
        return _readonly_boundary_error()
    if gremlin_tmpl_num >= 0 and not cfg.ai_generated_gremlin:
        # Generated Gremlin is executed and materialized by HugeGraph-AI
        # before this tool can apply its output guard.
        return _generated_gremlin_disabled_error()

    bounded_max_graph_items, max_graph_warning = _bounded_limit(
        "max_graph_items",
        max_graph_items,
        cfg,
    )
    bounded_topk_return_results, topk_warning = _bounded_limit(
        "topk_return_results",
        topk_return_results,
        cfg,
    )
    bounded_topk_per_keyword, keyword_warning = _bounded_limit(
        "topk_per_keyword",
        topk_per_keyword,
        cfg,
    )
    warnings = [warning for warning in (max_graph_warning, topk_warning, keyword_warning) if warning]
    # When MCP and HugeGraph-AI reach the same server under different names
    # (for example a Docker service name), this is the AI-side spelling that
    # both the request assertion and the response attestation must match.
    expected_ai_server = cfg.ai_graph_expected_url or cfg.url

    payload: dict[str, Any] = {
        "query": query,
        "max_graph_items": bounded_max_graph_items,
        "topk_return_results": bounded_topk_return_results,
        "vector_dis_threshold": vector_dis_threshold,
        "topk_per_keyword": bounded_topk_per_keyword,
        "gremlin_tmpl_num": gremlin_tmpl_num,
        "rerank_method": rerank_method,
        "near_neighbor_first": near_neighbor_first,
        "custom_priority_info": custom_priority_info,
        "get_vertex_only": get_vertex_only,
        # HugeGraph-AI validates these against its own configured target and
        # fails closed on a mismatch, so a recall cannot silently read a
        # different graph, graphspace or server than the MCP target.
        "client_config": {
            "url": expected_ai_server,
            "graph": cfg.graph,
            "gs": cfg.graphspace,
        },
    }
    if gremlin_prompt is not None:
        payload["gremlin_prompt"] = gremlin_prompt

    ai_result = post("/rag/graph", json=payload)
    if not ai_result.get("ok"):
        return ai_result

    data = ai_result.get("data")
    if not isinstance(data, dict) or "graph_recall" not in data:
        # Do not echo the upstream payload: a malformed response can be larger
        # than HUGEGRAPH_MCP_MAX_RESULT_BYTES and would bypass the output guard.
        return envelope_err(
            ErrorType.FLOW_EXECUTION_FAILED,
            "HugeGraph-AI returned an invalid GraphRAG response.",
            details={
                "reason": "invalid_graph_recall_response",
                "response_type": type(data).__name__,
            },
        )

    target_error = _graph_target_error(data, cfg)
    if target_error is not None:
        return target_error

    recall = data.get("graph_recall")
    result_count = _recall_result_count(recall)
    guard_error = _gremlin_output_guard_error(
        data,
        result_count,
        0.0,
        result_name="GraphRAG recall",
        source="graph_rag_query_tool",
    )
    if guard_error is not None:
        return guard_error

    if warnings:
        ai_result = dict(ai_result)
        ai_result["warnings"] = [*ai_result.get("warnings", []), *warnings]
    return ai_result


def _validate_parameters(
    *,
    query: Any,
    max_graph_items: Any,
    topk_return_results: Any,
    vector_dis_threshold: Any,
    topk_per_keyword: Any,
    gremlin_tmpl_num: Any,
    rerank_method: Any,
    near_neighbor_first: Any,
    custom_priority_info: Any,
    get_vertex_only: Any,
    gremlin_prompt: Any,
) -> dict[str, Any] | None:
    if not isinstance(query, str) or not query.strip():
        return _validation_error("query must be a non-empty string.", "query")

    integer_fields = (
        ("max_graph_items", max_graph_items, 1),
        ("topk_return_results", topk_return_results, 1),
        ("topk_per_keyword", topk_per_keyword, 1),
    )
    for name, value, minimum in integer_fields:
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            return _validation_error(f"{name} must be an integer >= {minimum}.", name)
        if value > MAX_LIMIT:
            return _validation_error(f"{name} exceeds maximum {MAX_LIMIT}.", name)

    # HugeGraph-AI treats gremlin_tmpl_num <= 0 as "no template".
    if isinstance(gremlin_tmpl_num, bool) or not isinstance(gremlin_tmpl_num, int):
        return _validation_error("gremlin_tmpl_num must be an integer.", "gremlin_tmpl_num")
    if gremlin_tmpl_num > MAX_LIMIT:
        return _validation_error(
            f"gremlin_tmpl_num exceeds maximum {MAX_LIMIT}.",
            "gremlin_tmpl_num",
        )

    if (
        isinstance(vector_dis_threshold, bool)
        or not isinstance(vector_dis_threshold, (int, float))
        or not math.isfinite(float(vector_dis_threshold))
        or vector_dis_threshold < 0
    ):
        return _validation_error(
            "vector_dis_threshold must be a finite number >= 0.",
            "vector_dis_threshold",
        )

    if not isinstance(rerank_method, str) or rerank_method not in _RERANK_METHODS:
        return _validation_error(
            "rerank_method must be one of: bleu, reranker.",
            "rerank_method",
        )

    boolean_fields = (
        ("near_neighbor_first", near_neighbor_first),
        ("get_vertex_only", get_vertex_only),
    )
    for name, value in boolean_fields:
        if not isinstance(value, bool):
            return _validation_error(f"{name} must be a boolean.", name)

    if not isinstance(custom_priority_info, str):
        return _validation_error("custom_priority_info must be a string.", "custom_priority_info")

    if gremlin_prompt is not None and not isinstance(gremlin_prompt, str):
        return _validation_error("gremlin_prompt must be a string or null.", "gremlin_prompt")

    return None


def _bounded_limit(name: str, value: int, cfg: MCPConfig) -> tuple[int, str | None]:
    if value > cfg.max_result_items:
        return (
            cfg.max_result_items,
            f"{name} was capped from {value} to {cfg.max_result_items} by HUGEGRAPH_MCP_MAX_RESULT_ITEMS.",
        )
    return value, None


def _recall_result_count(recall: Any) -> int:
    if not isinstance(recall, dict):
        return 0
    counts = []
    for key in ("graph_result", "match_vids", "vertex_degree_list"):
        value = recall.get(key)
        if isinstance(value, list):
            counts.append(len(value))
    return max(counts, default=0)


def _normalize_graph_space(value: Any) -> str:
    if value is None:
        return "DEFAULT"
    value = str(value).strip()
    return "DEFAULT" if value in {"", "DEFAULT"} else value


_MAX_TARGET_DETAIL_CHARS = 128


def _bounded_target_value(value: Any) -> Any:
    """Keep malformed upstream target values out of an oversized error."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    if len(text) > _MAX_TARGET_DETAIL_CHARS:
        return text[:_MAX_TARGET_DETAIL_CHARS] + "..."
    return text


def _normalize_graph_url(url: Any) -> str:
    raw_url = str(url).strip()
    if "://" not in raw_url:
        raw_url = f"http://{raw_url}"
    parsed = urlsplit(raw_url)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("not an absolute HTTP(S) URL")
    port = parsed.port
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("missing hostname")
    authority = f"[{hostname}]" if ":" in hostname else hostname
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    if port is not None and port != default_port:
        authority += f":{port}"
    return f"{parsed.scheme.lower()}://{authority}{parsed.path.rstrip('/')}"


def _graph_target_error(data: dict[str, Any], cfg: MCPConfig) -> dict[str, Any] | None:
    """Require HugeGraph-AI to attest the target it actually queried."""

    target = data.get("graph_target")
    if not isinstance(target, dict):
        return envelope_err(
            ErrorType.FLOW_EXECUTION_FAILED,
            "HugeGraph-AI did not attest the GraphRAG target.",
            suggestion=(
                "Upgrade HugeGraph-AI so /rag/graph returns graph_target, or use a "
                "deployment that validates the graph and graphspace server-side."
            ),
            details={"reason": "graph_target_missing"},
        )
    target_graph = target.get("graph")
    target_graphspace = target.get("graphspace")
    target_server = target.get("server")
    if target_graph != cfg.graph or _normalize_graph_space(target_graphspace) != _normalize_graph_space(cfg.graphspace):
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            "GraphRAG recall target does not match the MCP target.",
            details={
                "expected": {
                    "graph": _bounded_target_value(cfg.graph),
                    "graphspace": _bounded_target_value(cfg.graphspace),
                },
                "actual": {
                    "graph": _bounded_target_value(target_graph),
                    "graphspace": _bounded_target_value(target_graphspace),
                },
            },
        )
    if not isinstance(target_server, str) or not target_server.strip():
        return envelope_err(
            ErrorType.FLOW_EXECUTION_FAILED,
            "HugeGraph-AI did not attest the GraphRAG server.",
            suggestion=(
                "Upgrade HugeGraph-AI so /rag/graph returns the queried server in "
                "graph_target, or use a deployment that validates all target fields server-side."
            ),
            details={"reason": "graph_target_server_missing"},
        )
    expected_ai_server = cfg.ai_graph_expected_url or cfg.url
    try:
        server_matches = _normalize_graph_url(target_server) == _normalize_graph_url(expected_ai_server)
    except ValueError:
        server_matches = False
    if not server_matches:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            "GraphRAG recall server does not match the expected HugeGraph-AI target.",
            details={
                "expected": {"server": _bounded_target_value(expected_ai_server)},
                "actual": {"server": _bounded_target_value(target_server)},
            },
        )
    return None


def _generated_gremlin_disabled_error() -> dict[str, Any]:
    return envelope_err(
        ErrorType.FEATURE_DISABLED,
        "GraphRAG generated Gremlin execution is disabled.",
        suggestion=(
            "Configure HugeGraph-AI and the HugeGraph server with an execution timeout and "
            "result/byte budget, then set HUGEGRAPH_MCP_AI_GENERATED_GREMLIN=true. "
            "Use gremlin_tmpl_num=-1 to rely on the subgraph fallback instead."
        ),
        details={
            "required_env": {"HUGEGRAPH_MCP_AI_GENERATED_GREMLIN": "true"},
            "reason": "generated_gremlin_hard_budget_missing",
        },
    )


def _readonly_boundary_error() -> dict[str, Any]:
    return envelope_err(
        ErrorType.FEATURE_DISABLED,
        "GraphRAG execution requires an AI-side read-only graph principal.",
        suggestion=(
            "Configure HugeGraph-AI with a HugeGraph principal that has read-only permissions, "
            "then set HUGEGRAPH_MCP_AI_GRAPH_READONLY=true. Do not enable this assertion for a "
            "writable principal."
        ),
        details={
            "required_env": {"HUGEGRAPH_MCP_AI_GRAPH_READONLY": "true"},
            "reason": "ai_graph_readonly_assertion_missing",
        },
    )


def _validation_error(message: str, field: str) -> dict[str, Any]:
    return envelope_err(
        ErrorType.VALIDATION_ERROR,
        message,
        details={"field": field},
    )
