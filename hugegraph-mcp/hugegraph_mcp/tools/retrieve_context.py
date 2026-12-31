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

"""Controlled graph/vector/hybrid evidence retrieval via HugeGraph-AI."""

from __future__ import annotations

import json
from typing import Any

from hugegraph_mcp.config import MCPConfig, get_effective_config
from hugegraph_mcp.cursor_store import (
    CursorError,
    compute_query_hash,
    get_default_cursor_store,
)
from hugegraph_mcp.envelope import ErrorType, envelope_err, envelope_ok
from hugegraph_mcp.hugegraph_ai_client import post
from hugegraph_mcp.pagination import ItemTooLargeError, pack_page
from hugegraph_mcp.read_budget import ReadBudgetExceededError, read_budget_from_config
from hugegraph_mcp.runtime import get_current_actor
from hugegraph_mcp.stores.base import default_stdio_actor
from hugegraph_mcp.target_context import resolve_target_from_config
from hugegraph_mcp.tools.refresh_vid_embeddings import _unwrap_ai_payload

VALID_MODES = frozenset({"graph", "vector", "hybrid"})
_MAX_QUERY_LENGTH = 500
_MAX_TOP_K = 50
_MAX_SEED_IDS = 100
_MAX_SEED_ID_LENGTH = 256
_JAVA_LONG_MIN = -(2**63)
_JAVA_LONG_MAX = 2**63 - 1


def _validate_seed_ids(seed_ids: list[Any]) -> str | None:
    if len(seed_ids) > _MAX_SEED_IDS:
        return f"seed_ids exceeds maximum count of {_MAX_SEED_IDS}."
    for idx, item in enumerate(seed_ids):
        if isinstance(item, bool):
            return f"seed_ids[{idx}] must be a string or integer vertex ID, not bool."
        if isinstance(item, int):
            if not (_JAVA_LONG_MIN <= item <= _JAVA_LONG_MAX):
                return f"seed_ids[{idx}] integer is outside 64-bit signed range."
            continue
        if isinstance(item, str):
            if not item.strip():
                return f"seed_ids[{idx}] must not be empty."
            if len(item) > _MAX_SEED_ID_LENGTH:
                return f"seed_ids[{idx}] exceeds maximum length of {_MAX_SEED_ID_LENGTH} characters."
            continue
        return f"seed_ids[{idx}] must be a string or integer vertex ID, got {type(item).__name__}."
    return None


def _collect_warnings(
    ai_result: dict[str, Any],
    payload: dict[str, Any],
    partial_errors: list[dict[str, Any]],
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()

    def _add(values: Any) -> None:
        if not isinstance(values, list):
            return
        for item in values:
            text = str(item).strip()
            if text and text not in seen:
                seen.add(text)
                merged.append(text)

    _add(ai_result.get("warnings"))
    raw_data = ai_result.get("data")
    if isinstance(raw_data, dict):
        _add(raw_data.get("warnings"))
    _add(payload.get("warnings"))
    if partial_errors and not merged:
        for err in partial_errors:
            if isinstance(err, dict):
                text = f"{err.get('stage', 'unknown')}: {err.get('error_type', 'Error')} (count={err.get('count', 1)})"
                if text not in seen:
                    seen.add(text)
                    merged.append(text)
    return merged


def _encode_snapshot_meta(
    *,
    index_generation: Any,
    refreshed_at: Any,
    coverage_status: Any,
    coverage_reason: Any,
    partial_errors: list[Any],
    warnings: list[str],
) -> str:
    return json.dumps(
        {
            "index_generation": index_generation,
            "refreshed_at": refreshed_at,
            "coverage_status": coverage_status,
            "coverage_reason": coverage_reason,
            "partial_errors": partial_errors,
            "warnings": warnings,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_snapshot_meta(raw: str | None) -> tuple[Any, Any, Any, Any, list[Any], list[str]]:
    if raw is None:
        return None, None, "snapshot", None, [], []
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return (
                    parsed.get("index_generation"),
                    parsed.get("refreshed_at"),
                    parsed.get("coverage_status") or "snapshot",
                    parsed.get("coverage_reason"),
                    list(parsed.get("partial_errors") or []),
                    list(parsed.get("warnings") or []),
                )
        except json.JSONDecodeError:
            pass
    index_generation: Any = int(raw) if raw.isdigit() else raw
    return index_generation, None, "snapshot", None, [], []


def retrieve_context(
    *,
    query: str = "",
    mode: str = "hybrid",
    top_k: int = 10,
    seed_ids: list[Any] | None = None,
    cursor: str | None = None,
    page_size: int | None = None,
    cfg: MCPConfig | None = None,
) -> dict[str, Any]:
    """Retrieve bounded, provenance-tagged evidence for client-side reasoning."""

    if mode not in VALID_MODES:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            f"Unsupported mode: {mode!r}; expected graph, vector, or hybrid.",
            details={"mode": mode},
        )
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1 or top_k > _MAX_TOP_K:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            f"top_k must be an integer between 1 and {_MAX_TOP_K}.",
            details={"top_k": top_k},
        )
    query_text = query.strip() if isinstance(query, str) else ""
    if len(query_text) > _MAX_QUERY_LENGTH:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            f"query exceeds maximum length of {_MAX_QUERY_LENGTH} characters.",
        )
    if seed_ids is not None:
        if not isinstance(seed_ids, list):
            return envelope_err(
                ErrorType.VALIDATION_ERROR,
                "seed_ids must be a list when provided.",
                details={"seed_ids_type": type(seed_ids).__name__},
            )
        seed_err = _validate_seed_ids(seed_ids)
        if seed_err is not None:
            return envelope_err(
                ErrorType.VALIDATION_ERROR,
                seed_err,
                details={"seed_ids_count": len(seed_ids)},
            )
    if page_size is not None and (isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1):
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            "page_size must be a positive integer.",
            details={"page_size": page_size},
        )
    if mode == "graph" and not seed_ids:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            "seed_ids is required for mode='graph'.",
            suggestion="Provide seed_ids or use mode='hybrid'/'vector' with a query.",
        )
    if mode in {"vector", "hybrid"} and not query_text:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            f"query is required for mode={mode!r}.",
        )

    effective_cfg = cfg or get_effective_config()
    actor = get_current_actor() or default_stdio_actor()
    resolved_target = resolve_target_from_config(effective_cfg)
    query_hash = compute_query_hash({"query": query_text, "mode": mode, "top_k": top_k, "seed_ids": seed_ids or []})
    store = get_default_cursor_store()
    max_items_cap = min(effective_cfg.max_result_items, top_k * 3 if mode == "hybrid" else top_k)
    eff_page_size = min(page_size or max_items_cap, max_items_cap)
    budget = read_budget_from_config(effective_cfg, max_items=eff_page_size)

    if cursor is not None:
        try:
            record = store.acquire(
                cursor,
                actor_key=actor.principal_key,
                target=resolved_target.as_tuple(),
                query_hash=query_hash,
                fields=None,
                route_version=resolved_target.route_version,
            )
        except CursorError as exc:
            return envelope_err(
                ErrorType.VALIDATION_ERROR,
                str(exc),
                details={"reason_code": exc.reason_code},
            )
        evidence_items = list(record.buffered_items)
        index_generation, refreshed_at, coverage_status, coverage_reason, partial_errors, warnings = (
            _decode_snapshot_meta(record.backend_next_page)
        )
    else:
        ai_result = post(
            "/v1/retrieve-context",
            cfg=effective_cfg,
            json={
                "query": query_text,
                "mode": mode,
                "top_k": top_k,
                "seed_ids": seed_ids,
                "expected_graph": effective_cfg.graph,
                "expected_graphspace": effective_cfg.graphspace,
            },
        )
        if not ai_result.get("ok"):
            error = ai_result.get("error") or {}
            status_code = (error.get("details") or {}).get("status_code")
            if status_code in {404, 405} and error.get("type") not in {
                "AUTHENTICATION_FAILED",
                "AUTHORIZATION_FAILED",
                "FEATURE_DISABLED",
            }:
                return envelope_err(
                    ErrorType.FEATURE_DISABLED,
                    "AI /v1/retrieve-context endpoint is unavailable.",
                    suggestion="Upgrade HugeGraph-AI to support /v1/retrieve-context.",
                    details={"status_code": status_code},
                )
            return ai_result

        payload = _unwrap_ai_payload(ai_result.get("data"))
        if isinstance(payload, dict) and payload.get("ok") is False:
            return payload
        if not isinstance(payload, dict) or not isinstance(payload.get("evidence"), list):
            return envelope_err(
                ErrorType.SERVER_ERROR,
                "HugeGraph-AI returned an invalid retrieve-context payload.",
            )
        evidence_items = list(payload["evidence"])
        index_generation = payload.get("index_generation")
        refreshed_at = payload.get("refreshed_at")
        coverage_status = payload.get("coverage_status")
        coverage_reason = payload.get("coverage_reason")
        raw_partial = payload.get("partial_errors")
        partial_errors = list(raw_partial) if isinstance(raw_partial, list) else []
        warnings = _collect_warnings(ai_result, payload, partial_errors)

    try:
        budget.ensure_available()
    except ReadBudgetExceededError as exc:
        if cursor is not None:
            store.release(cursor)
        return envelope_err(
            ErrorType.TIMEOUT,
            str(exc),
            retryable=True,
            details={"reason_code": exc.reason_code},
        )

    response_data: dict[str, Any] = {
        "mode": mode,
        "index_generation": index_generation,
        "refreshed_at": refreshed_at,
        "coverage_status": coverage_status,
        "continuation_scope": "snapshot",
    }
    if coverage_reason is not None:
        response_data["coverage_reason"] = coverage_reason
    if partial_errors:
        response_data["partial_errors"] = partial_errors
    response = envelope_ok(response_data, warnings=warnings)
    try:
        overflow = pack_page(
            response,
            evidence_items,
            item_key="evidence",
            max_items=eff_page_size,
            max_bytes=effective_cfg.max_result_bytes,
        )
        if overflow:
            response["data"]["next_cursor"] = store.complete(
                cursor,
                actor_key=actor.principal_key,
                target=resolved_target.as_tuple(),
                query_hash=query_hash,
                fields=None,
                continuation_scope="snapshot",
                buffered_items=overflow,
                backend_next_page=_encode_snapshot_meta(
                    index_generation=index_generation,
                    refreshed_at=refreshed_at,
                    coverage_status=coverage_status,
                    coverage_reason=coverage_reason,
                    partial_errors=partial_errors,
                    warnings=warnings,
                ),
                exhausted_backend=True,
                route_version=resolved_target.route_version,
            )
        elif cursor is not None:
            store.commit(cursor)
        return response
    except (ItemTooLargeError, CursorError) as exc:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            str(exc),
            details={"reason_code": getattr(exc, "reason_code", "SINGLE_ITEM_TOO_LARGE")},
        )
    finally:
        if cursor is not None:
            store.release(cursor)
