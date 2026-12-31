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

"""FastMCP 服务器入口 — MCP 工具注册和轻量 mode 路由。

每个 @_register_tool 装饰的函数就是一个对外暴露的 MCP 工具。
server.py 只负责参数校验和 mode 分发，具体业务逻辑委托给 tools/ 下的模块。
"""

import asyncio
import contextvars
import logging
import os
import sys
import threading
import time
from importlib.metadata import version as distribution_version
from typing import Any

from fastmcp import Context, FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from hugegraph_mcp.auth_middleware import (
    ActorContextMiddleware,
    BearerTokenVerifier,
    StaticSecretBearerVerifier,
)
from hugegraph_mcp.authorization import (
    ReadonlyViolationError,
    authorize_actor_for_config,
    authorize_actor_identity_for_config,
)
from hugegraph_mcp.backend_capabilities import BackendFeature, profile_for
from hugegraph_mcp.config import (
    PUBLIC_PROBE_METHODS,
    PUBLIC_PROBE_PATHS,
    MCPConfig,
    get_effective_config,
    parse_bool,
    reset_request_config,
    set_request_config,
    validate_http_path,
)
from hugegraph_mcp.confirmation_policy import requires_interactive_confirmation
from hugegraph_mcp.elicitation import confirm_plan_via_elicitation
from hugegraph_mcp.envelope import ErrorType, envelope_err
from hugegraph_mcp.events import OutboxSource, ResourceEvent
from hugegraph_mcp.graph_routes import GraphRouteError, GraphRouteRegistry
from hugegraph_mcp.gremlin_tools import execute_gremlin_read, execute_gremlin_write
from hugegraph_mcp.guard import Capability
from hugegraph_mcp.prompts import register_prompts
from hugegraph_mcp.reconciler import reconcile_write
from hugegraph_mcp.resource_uri import build_graph_resource_uri
from hugegraph_mcp.resources import register_resources
from hugegraph_mcp.runtime import (
    create_runtime_lifespan,
    get_current_actor,
    get_current_runtime,
    reset_current_runtime,
    set_current_runtime,
)
from hugegraph_mcp.stores.base import ActorAuthorizationError
from hugegraph_mcp.tool_registry import ToolRegistry, ToolSpec
from hugegraph_mcp.tools.extract_graph_data import extract_graph_data
from hugegraph_mcp.tools.generate_gremlin import generate_gremlin
from hugegraph_mcp.tools.graph_discovery import list_graphs
from hugegraph_mcp.tools.inspect_graph import inspect_graph
from hugegraph_mcp.tools.inspect_schema import inspect_schema
from hugegraph_mcp.tools.manage_graph_data import manage_graph_data
from hugegraph_mcp.tools.manage_schema import manage_schema
from hugegraph_mcp.tools.mutate_graph_properties import mutate_graph_properties
from hugegraph_mcp.tools.prepare_write import prepare_write
from hugegraph_mcp.tools.query_graph_data import query_graph_data
from hugegraph_mcp.tools.refresh_vid_embeddings import refresh_vid_embeddings
from hugegraph_mcp.tools.retrieve_context import retrieve_context
from hugegraph_mcp.tools.search_vid_embeddings import search_vid_embeddings
from hugegraph_mcp.tools.task_tools import cancel_task, get_task_status, list_tasks
from hugegraph_mcp.tools.traverse_graph import traverse_graph
from hugegraph_mcp.tools.validate_schema import validate_schema_structure
from hugegraph_mcp.toolsets import resolve_core_profile, resolve_toolset, tool_contract_version
from hugegraph_mcp.write_contract import resolve_optional_legacy_locator
from hugegraph_mcp.write_executor import (
    cancel_write_plan,
    confirm_write,
    get_write_status,
    list_write_plans,
)

_INITIAL_CONFIG = MCPConfig.from_env()
READONLY = _INITIAL_CONFIG.is_readonly()
logger = logging.getLogger(__name__)
ACTIVE_TOOLSET = resolve_toolset(os.getenv("HUGEGRAPH_MCP_TOOLSET"))
ACTIVE_CORE_PROFILE = resolve_core_profile(os.getenv("HUGEGRAPH_MCP_CORE_PROFILE"))
MCP_TOOL_CONTRACT_VERSION = tool_contract_version(ACTIVE_TOOLSET, ACTIVE_CORE_PROFILE)
_BACKGROUND_TASKS: set[Any] = set()
_ELICITATION_APPROVED_PLAN_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "hugegraph_mcp_elicitation_approved_plan_id",
    default=None,
)

mcp = FastMCP(
    "HugeGraph MCP",
    version=distribution_version("hugegraph-mcp"),
    lifespan=create_runtime_lifespan(),
)
_ALWAYS_TOOL_FUNCS: list[Any] = []
_CORE_TOOL_FUNCS: list[Any] = []
TOOL_REGISTRY = ToolRegistry()

_COMPAT_LEGACY = frozenset({"legacy", "core:compat"})
_COMPAT_ONLY = frozenset({"core:compat"})
_ALL_CORE = frozenset({"legacy", "core:compat", "core:lean"})
_CORE_BOTH = frozenset({"core:compat", "core:lean"})
_LEAN_ONLY = frozenset({"core:lean"})

_TOOL_SPECS: dict[str, ToolSpec] = {
    "inspect_graph_tool": ToolSpec("inspect_graph_tool", _ALL_CORE),
    "get_write_status_tool": ToolSpec("get_write_status_tool", _CORE_BOTH),
    "confirm_write_tool": ToolSpec("confirm_write_tool", _CORE_BOTH, requires_write=True, side_effect="write"),
    "reconcile_write_tool": ToolSpec("reconcile_write_tool", _CORE_BOTH),
    "list_write_plans_tool": ToolSpec("list_write_plans_tool", _CORE_BOTH),
    "cancel_write_plan_tool": ToolSpec("cancel_write_plan_tool", _CORE_BOTH, requires_write=True, side_effect="write"),
    "inspect_schema_tool": ToolSpec("inspect_schema_tool", _CORE_BOTH),
    "query_graph_data_tool": ToolSpec("query_graph_data_tool", _CORE_BOTH),
    "traverse_graph_tool": ToolSpec("traverse_graph_tool", _CORE_BOTH),
    "get_task_status_tool": ToolSpec("get_task_status_tool", _CORE_BOTH, requires_admin=True),
    "list_tasks_tool": ToolSpec("list_tasks_tool", _CORE_BOTH, requires_admin=True),
    "cancel_task_tool": ToolSpec(
        "cancel_task_tool", _CORE_BOTH, requires_admin=True, requires_write=True, side_effect="admin"
    ),
    "list_graphs_tool": ToolSpec("list_graphs_tool", _CORE_BOTH, requires_admin=True),
    "generate_gremlin_tool": ToolSpec("generate_gremlin_tool", _COMPAT_LEGACY, requires_ai=True),
    "execute_gremlin_read_tool": ToolSpec("execute_gremlin_read_tool", _COMPAT_LEGACY, placeholder=True),
    "extract_graph_data_tool": ToolSpec("extract_graph_data_tool", _ALL_CORE, requires_ai=True),
    "design_schema_tool": ToolSpec("design_schema_tool", _COMPAT_LEGACY, requires_ai=True),
    "apply_schema_tool": ToolSpec("apply_schema_tool", _COMPAT_LEGACY, side_effect="write"),
    "mutate_graph_properties_tool": ToolSpec("mutate_graph_properties_tool", _COMPAT_ONLY, side_effect="write"),
    "import_graph_data_tool": ToolSpec("import_graph_data_tool", _COMPAT_LEGACY, side_effect="write"),
    "delete_graph_data_tool": ToolSpec("delete_graph_data_tool", _COMPAT_LEGACY, side_effect="write"),
    "refresh_vid_embeddings_tool": ToolSpec(
        "refresh_vid_embeddings_tool",
        _CORE_BOTH | _COMPAT_LEGACY,
        requires_ai=True,
        requires_admin=True,
        requires_write=True,
        side_effect="admin",
    ),
    "execute_gremlin_write_tool": ToolSpec(
        "execute_gremlin_write_tool", _COMPAT_LEGACY, placeholder=True, side_effect="write"
    ),
    "search_vid_embeddings_tool": ToolSpec("search_vid_embeddings_tool", _CORE_BOTH, requires_ai=True),
    "prepare_write_tool": ToolSpec("prepare_write_tool", _LEAN_ONLY, side_effect="preview"),
    "validate_schema_tool": ToolSpec("validate_schema_tool", _LEAN_ONLY),
    "retrieve_context_tool": ToolSpec("retrieve_context_tool", _LEAN_ONLY, requires_ai=True),
}


def _register_health_routes(server: FastMCP) -> None:
    @server.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_request: Request) -> JSONResponse:
        """Liveness probe: process alive and event loop responsive."""
        return JSONResponse({"status": "ok"}, status_code=200)

    @server.custom_route("/readyz", methods=["GET"], include_in_schema=False)
    async def readyz(_request: Request) -> JSONResponse:
        """Readiness probe: checks PlanStore and EventBus health."""
        rt = get_current_runtime()
        if rt is None:
            return JSONResponse({"status": "not_ready", "checks": {"runtime": "uninitialized"}}, status_code=503)
        ok, checks = await rt.check_ready()
        return JSONResponse(
            {"status": "ready" if ok else "not_ready", "checks": checks},
            status_code=200 if ok else 503,
        )


def _attach_runtime_middleware(server: FastMCP) -> None:
    from fastmcp.server.middleware import Middleware as FastMCPMiddleware

    class _RuntimeBindingMiddleware(FastMCPMiddleware):
        async def on_message(self, context, call_next):
            rt = getattr(server, "_hugegraph_runtime", None)
            if rt is None:
                return await call_next(context)
            token = set_current_runtime(rt)
            try:
                return await call_next(context)
            finally:
                reset_current_runtime(token)

    server.add_middleware(_RuntimeBindingMiddleware())


def _make_interactive_confirm_write_tool(cfg: MCPConfig | None = None):
    import mcp.types as mcp_types

    async def _interactive_confirm_write_tool(
        plan_id: str,
        ctx: Context,
    ) -> dict[str, Any] | mcp_types.InputRequiredResult:
        """Confirm exactly one immutable server-persisted plan with interactive stdio elicitation."""
        blocked = _write_actor_gate("confirm_write_tool")
        if blocked is not None:
            return blocked
        effective_cfg = cfg if cfg is not None else _effective_config()
        if not requires_interactive_confirmation(effective_cfg, side_effect="write"):
            return await asyncio.to_thread(confirm_write_tool, plan_id)
        approved, err_or_input_req, _approval = await confirm_plan_via_elicitation(ctx, plan_id, cfg=effective_cfg)
        if not approved:
            assert err_or_input_req is not None
            return err_or_input_req
        approval_token = _ELICITATION_APPROVED_PLAN_ID.set(plan_id)
        try:
            return await asyncio.to_thread(confirm_write_tool, plan_id)
        finally:
            _ELICITATION_APPROVED_PLAN_ID.reset(approval_token)

    _interactive_confirm_write_tool.__name__ = "confirm_write_tool"
    return _interactive_confirm_write_tool


_attach_runtime_middleware(mcp)
register_resources(mcp)
_register_health_routes(mcp)


def _should_register_on_default_mcp(spec: ToolSpec) -> bool:
    selected = TOOL_REGISTRY.select(
        ACTIVE_TOOLSET,
        core_profile=ACTIVE_CORE_PROFILE,
        readonly=_INITIAL_CONFIG.readonly,
        allow_ai=_INITIAL_CONFIG.allow_ai,
        admin_mode=_INITIAL_CONFIG.admin_mode,
    )
    return any(item_spec.name == spec.name for item_spec, _ in selected)


def _register_tool(func):
    if func not in _ALWAYS_TOOL_FUNCS:
        _ALWAYS_TOOL_FUNCS.append(func)
    spec = _TOOL_SPECS[func.__name__]
    TOOL_REGISTRY.register(spec, func)
    if _should_register_on_default_mcp(spec):
        return mcp.tool()(func)
    return func


def _register_core_tool(func):
    if func not in _CORE_TOOL_FUNCS:
        _CORE_TOOL_FUNCS.append(func)
    spec = _TOOL_SPECS[func.__name__]
    TOOL_REGISTRY.register(spec, func)
    if _should_register_on_default_mcp(spec):
        if func.__name__ == "confirm_write_tool" and requires_interactive_confirmation(
            _INITIAL_CONFIG, side_effect="write"
        ):
            mcp.tool()(_make_interactive_confirm_write_tool(None))
            return func
        return mcp.tool()(func)
    return func


def _register_lean_tool(func):
    spec = _TOOL_SPECS[func.__name__]
    TOOL_REGISTRY.register(spec, func)
    if _should_register_on_default_mcp(spec):
        return mcp.tool()(func)
    return func


def _align_public_tool_envelope(
    result: dict[str, Any],
    *,
    tool_name: str,
    duration_ms: float,
) -> dict[str, Any]:
    """Add public wrapper metadata without changing the inner tool payload."""
    aligned = dict(result)
    meta = dict(aligned.get("meta") or {})
    meta.setdefault("duration_ms", duration_ms)
    aligned["meta"] = meta

    if aligned.get("ok") is False and isinstance(aligned.get("error"), dict):
        error = dict(aligned["error"])
        error["source"] = tool_name
        aligned["error"] = error

    return aligned


def _is_write_tool_call(tool_name: str, kwargs: dict[str, Any]) -> bool:
    spec = _TOOL_SPECS.get(tool_name)
    if spec is not None and spec.requires_write:
        return True
    if tool_name == "apply_schema_tool":
        return bool(kwargs.get("confirm")) or kwargs.get("mode") == "apply"
    if tool_name in {
        "mutate_graph_properties_tool",
        "import_graph_data_tool",
        "delete_graph_data_tool",
    }:
        return bool(kwargs.get("confirm")) or kwargs.get("dry_run") is False
    return False


def _call_public_tool(tool_name: str, func, *args, **kwargs) -> dict[str, Any]:
    start = time.perf_counter()
    base_cfg = get_effective_config()
    token = None
    is_write = _is_write_tool_call(tool_name, kwargs)
    actor = get_current_actor()
    route = None
    try:
        authorize_actor_identity_for_config(actor, base_cfg, write=is_write)
        if base_cfg.graph_routes_json:
            route = GraphRouteRegistry.from_config(base_cfg).resolve(None)
        authorize_actor_for_config(actor, base_cfg, write=is_write, route=route)
        if route is not None:
            route_cfg = route.to_config(base_cfg)
            token = set_request_config(route_cfg)
    except GraphRouteError as exc:
        return envelope_err(
            ErrorType.VALIDATION_ERROR,
            f"Invalid graph route configuration: {exc!s}",
            source=tool_name,
            details={"tool": tool_name},
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )
    except ActorAuthorizationError as exc:
        is_readonly_violation = isinstance(exc, ReadonlyViolationError)
        error_type = ErrorType.READONLY_VIOLATION if is_readonly_violation else ErrorType.AUTHORIZATION_FAILED
        return envelope_err(
            error_type,
            str(exc),
            source=tool_name,
            details={"tool": tool_name, "subject": actor.subject, "tenant": actor.tenant},
            readonly=bool(base_cfg.readonly or (route is not None and route.readonly))
            if is_readonly_violation
            else None,
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )
    try:
        result = func(*args, **kwargs)
        return _align_public_tool_envelope(
            result,
            tool_name=tool_name,
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )
    except Exception as exc:
        return envelope_err(
            ErrorType.FLOW_EXECUTION_FAILED,
            f"{tool_name} failed: {exc!s}",
            source=tool_name,
            details={"tool": tool_name},
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )
    finally:
        if token is not None:
            reset_request_config(token)


def _call_legacy_write_tool(
    tool_name: str,
    func,
    *args,
    plan_hash: str | None,
    nonce: str | None,
    expires_at: float | None,
    **kwargs,
) -> dict[str, Any]:
    """Validate the deprecated locator before delegating to a write workflow."""

    start = time.perf_counter()
    persists_or_mutates = (
        bool(kwargs.get("confirm"))
        or kwargs.get("mode") == "apply"
        or kwargs.get("dry_run") is False
        or (tool_name == "apply_schema_tool" and kwargs.get("mode") == "dry_run")
        or tool_name == "delete_graph_data_tool"
    )
    if persists_or_mutates:
        blocked = _write_actor_gate(tool_name)
        if blocked is not None:
            return blocked

    is_legacy_confirm = kwargs.get("mode") == "apply" or (
        bool(kwargs.get("confirm")) and not kwargs.get("dry_run", True)
    )
    if is_legacy_confirm and requires_interactive_confirmation(_effective_config(), side_effect="write"):
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            (f"{tool_name} legacy confirmation is disabled when HUGEGRAPH_MCP_CONFIRMATION_MODE=elicitation."),
            suggestion=(
                "Run dry_run to obtain a plan_id, then confirm via confirm_write_tool(plan_id=...) "
                "so interactive elicitation runs, or set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual."
            ),
            retryable=False,
            source=tool_name,
            details={"reason_code": "ELICITATION_REQUIRED", "tool": tool_name},
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )

    resolution, error = resolve_optional_legacy_locator(
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
    )
    if error is not None:
        return _align_public_tool_envelope(
            error,
            tool_name=tool_name,
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )

    is_confirmed_write = bool(kwargs.get("confirm")) and (
        kwargs.get("mode") == "apply" or not kwargs.get("dry_run", True)
    )
    rt = get_current_runtime() if is_confirmed_write else None
    if rt is not None:
        rt.begin_write()
    try:
        result = _call_public_tool(
            tool_name,
            func,
            *args,
            plan_hash=plan_hash,
            nonce=nonce,
            expires_at=expires_at,
            **kwargs,
        )
    finally:
        if rt is not None:
            rt.end_write()
    if is_confirmed_write:
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        error_details = result.get("error", {}).get("details") if isinstance(result.get("error"), dict) else {}
        if not isinstance(error_details, dict):
            error_details = {}
        status = str(data.get("status") or error_details.get("status") or "")
        if result.get("ok") is True or status in {"PARTIAL", "UNKNOWN"}:
            event_kind = "invalidated" if status in {"PARTIAL", "UNKNOWN"} else "updated"
            _invalidate_and_publish_resource("schema", event_kind=event_kind, already_persisted_in_outbox=True)
            _invalidate_and_publish_resource("summary", event_kind=event_kind, already_persisted_in_outbox=True)
    if resolution is not None:
        result["warnings"] = [
            *(result.get("warnings") or []),
            *resolution.warnings,
        ]
    return result


def _effective_config() -> MCPConfig:
    return get_effective_config()


def _write_actor_gate(tool_name: str) -> dict | None:
    actor = get_current_actor()
    if actor.is_anonymous or "mcp:write" not in actor.scopes:
        return envelope_err(
            ErrorType.READONLY_VIOLATION,
            f"{tool_name} requires an authenticated actor with 'mcp:write' scope.",
            source=tool_name,
            details={"subject": actor.subject, "is_anonymous": actor.is_anonymous},
        )
    return None


def _is_admin_mode_enabled() -> bool:
    return _effective_config().admin_mode


def _admin_gate(tool_name: str, *, requires_write: bool = False) -> dict | None:
    """Return FEATURE_DISABLED envelope if admin mode is not enabled, else None."""
    if not _is_admin_mode_enabled():
        enable_env = {"admin_mode": "HUGEGRAPH_MCP_ADMIN_MODE"}
        required_env = {"HUGEGRAPH_MCP_ADMIN_MODE": "true"}
        suggestion = f"Set HUGEGRAPH_MCP_ADMIN_MODE=true to enable {tool_name}."
        if requires_write:
            enable_env["readonly"] = "HUGEGRAPH_MCP_READONLY"
            required_env["HUGEGRAPH_MCP_READONLY"] = "false"
            suggestion = f"Set HUGEGRAPH_MCP_ADMIN_MODE=true and HUGEGRAPH_MCP_READONLY=false to enable {tool_name}."
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            f"{tool_name} is an admin/debug tool and is disabled by default.",
            suggestion=suggestion,
            source=tool_name,
            details={
                "tool": tool_name,
                "toolset": ACTIVE_TOOLSET,
                "enable_env": enable_env,
                "required_env": required_env,
            },
        )

    if requires_write and _effective_config().is_readonly():
        return envelope_err(
            ErrorType.READONLY_VIOLATION,
            f"{tool_name} requires HUGEGRAPH_MCP_READONLY=false.",
            suggestion=(
                "Set HUGEGRAPH_MCP_ADMIN_MODE=true and HUGEGRAPH_MCP_READONLY=false "
                "before retrying this admin write tool."
            ),
            source=tool_name,
            details={
                "tool": tool_name,
                "required_env": {
                    "HUGEGRAPH_MCP_ADMIN_MODE": "true",
                    "HUGEGRAPH_MCP_READONLY": "false",
                },
            },
            readonly=True,
        )

    actor = get_current_actor()
    if actor.issuer != "local-stdio":
        if actor.is_anonymous or "mcp:admin" not in actor.scopes:
            return envelope_err(
                ErrorType.AUTHORIZATION_FAILED,
                f"{tool_name} requires an authenticated actor with 'mcp:admin' scope.",
                source=tool_name,
                details={
                    "tool": tool_name,
                    "subject": actor.subject,
                    "is_anonymous": actor.is_anonymous,
                    "required_scope": "mcp:admin",
                },
            )
        if requires_write and "mcp:write" not in actor.scopes:
            return envelope_err(
                ErrorType.AUTHORIZATION_FAILED,
                f"{tool_name} requires 'mcp:write' scope.",
                source=tool_name,
                details={
                    "tool": tool_name,
                    "subject": actor.subject,
                    "required_scope": "mcp:write",
                },
            )
    return None


_RAW_GREMLIN_HARD_BUDGET_FEATURES = (
    BackendFeature.READONLY_PRINCIPAL,
    BackendFeature.GREMLIN_EVALUATION_TIMEOUT,
    BackendFeature.REST_GREMLIN_WAIT_TIMEOUT,
    BackendFeature.GREMLIN_RESULT_ITEM_LIMIT,
    BackendFeature.HTTP_STREAMING_RESPONSE_LIMIT,
)


def _raw_gremlin_hard_budget_gate(tool_name: str) -> dict | None:
    """Fail closed until the complete raw-query safety contract is verified.

    The only evidence-backed deployment profile currently supported by this
    package lacks both a general server result cap and a streaming client byte
    cap. Post-materialization output guards cannot substitute for either.
    """
    profile = profile_for("1.7.0", "rocksdb")
    evidence = {
        feature.value: {
            "status": profile.status_for(feature).value,
            "reason": profile.evidence_for(feature).reason,
        }
        for feature in _RAW_GREMLIN_HARD_BUDGET_FEATURES
    }
    return envelope_err(
        ErrorType.FEATURE_DISABLED,
        f"{tool_name} is disabled because the raw Gremlin hard-budget contract is incomplete.",
        suggestion="Use structured MCP query tools; generating Gremlin with execute=false remains available.",
        source=tool_name,
        details={
            "tool": tool_name,
            "required_capabilities": evidence,
            "integration_contract_verified": False,
            "post_materialization_limits_are_hard_budgets": False,
        },
        duration_ms=0.0,
    )


# ========== Tool 1: inspect graph status and schema ==========


@_register_tool
def inspect_graph_tool(
    include_raw_schema: bool = False,
    include_counts: bool = False,
) -> dict:
    """检视 HugeGraph 服务器状态、schema 摘要和 AI 状态。

    Capability: READ.
    推荐作为连接后第一个调用的工具。默认不执行全图 count；
    include_counts=true 时才返回 vertex_count/edge_count 数值，
    否则这两个字段保留为 null。
    """
    result = _call_public_tool(
        "inspect_graph_tool",
        inspect_graph,
        include_raw_schema=include_raw_schema,
        include_counts=include_counts,
        toolset=ACTIVE_TOOLSET,
    )
    from hugegraph_mcp.config import get_effective_config

    cfg = get_effective_config()
    contract_version = tool_contract_version(ACTIVE_TOOLSET, cfg.core_profile)
    if result.get("ok") and isinstance(result.get("data"), dict):
        result["data"]["mcp_tool_contract_version"] = contract_version
        result["data"]["toolset"] = ACTIVE_TOOLSET
    meta = dict(result.get("meta") or {})
    meta["mcp_tool_contract_version"] = contract_version
    meta["toolset"] = ACTIVE_TOOLSET
    result["meta"] = meta
    return result


@_register_core_tool
def get_write_status_tool(plan_id: str) -> dict:
    """Return the durable plan, operation, and receipt outcome by plan_id."""
    return _call_public_tool(
        "get_write_status_tool",
        get_write_status,
        plan_id=plan_id,
    )


@_register_lean_tool
def prepare_write_tool(
    kind: str,
    mode: str | None = None,
    operations: list[dict[str, Any]] | None = None,
    graph_data: dict[str, Any] | None = None,
    change_plan: dict[str, Any] | None = None,
    target: str | None = None,
    operation: str | None = None,
    id: Any = None,
    properties: dict[str, Any] | None = None,
) -> dict:
    """Typed write-preparation entry point for the lean core profile.

    Supported kinds: schema, import, delete, properties.
    """
    gate_error = _write_actor_gate("prepare_write_tool")
    if gate_error is not None:
        return gate_error
    return _call_public_tool(
        "prepare_write_tool",
        prepare_write,
        kind=kind,
        mode=mode,
        operations=operations,
        graph_data=graph_data,
        change_plan=change_plan,
        target=target,
        operation=operation,
        id=id,
        properties=properties,
    )


@_register_core_tool
def confirm_write_tool(plan_id: str) -> dict:
    """Confirm exactly one immutable server-persisted plan by plan_id only."""
    blocked = _write_actor_gate("confirm_write_tool")
    if blocked is not None:
        return blocked
    if (
        requires_interactive_confirmation(_effective_config(), side_effect="write")
        and _ELICITATION_APPROVED_PLAN_ID.get() != plan_id
    ):
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            "confirm_write_tool requires interactive MCP elicitation when HUGEGRAPH_MCP_CONFIRMATION_MODE=elicitation.",
            suggestion=(
                "Invoke confirm_write_tool through an elicitation-capable MCP stdio client "
                "or set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual."
            ),
            retryable=False,
            source="confirm_write_tool",
            details={"reason_code": "ELICITATION_REQUIRED", "tool": "confirm_write_tool"},
        )
    rt = get_current_runtime()
    if rt is not None:
        rt.begin_write()
    try:
        result = _call_public_tool(
            "confirm_write_tool",
            confirm_write,
            plan_id=plan_id,
        )
    finally:
        if rt is not None:
            rt.end_write()

    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    error_details = result.get("error", {}).get("details") if isinstance(result.get("error"), dict) else {}
    if not isinstance(error_details, dict):
        error_details = {}
    status = str(data.get("status") or error_details.get("status") or "")
    if result.get("ok") is True or status in {"PARTIAL", "UNKNOWN"}:
        event_kind = "invalidated" if status in {"PARTIAL", "UNKNOWN"} else "updated"
        _invalidate_and_publish_resource("schema", event_kind=event_kind, already_persisted_in_outbox=True)
        _invalidate_and_publish_resource("summary", event_kind=event_kind, already_persisted_in_outbox=True)
    return result


@_register_core_tool
def reconcile_write_tool(plan_id: str) -> dict:
    """Reconcile an UNKNOWN or PARTIAL plan by plan_id using read-only checks."""
    result = _call_public_tool(
        "reconcile_write_tool",
        reconcile_write,
        plan_id=plan_id,
    )
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    status = str(data.get("status") or "")
    if result.get("ok") is True and status in {"APPLIED", "ALREADY_APPLIED", "PARTIAL", "UNKNOWN"}:
        event_kind = "invalidated" if status in {"PARTIAL", "UNKNOWN"} else "updated"
        _invalidate_and_publish_resource("schema", event_kind=event_kind, already_persisted_in_outbox=True)
        _invalidate_and_publish_resource("summary", event_kind=event_kind, already_persisted_in_outbox=True)
    return result


@_register_core_tool
def list_write_plans_tool(status: str | None = None, limit: int = 20) -> dict:
    """List actor-owned write plans ordered by most recent first."""
    return _call_public_tool(
        "list_write_plans_tool",
        list_write_plans,
        status=status,
        limit=limit,
    )


@_register_core_tool
def cancel_write_plan_tool(plan_id: str) -> dict:
    """Cancel an unexecuted ISSUED write plan by transitioning it to EXPIRED."""
    blocked = _write_actor_gate("cancel_write_plan_tool")
    if blocked is not None:
        return blocked
    return _call_public_tool(
        "cancel_write_plan_tool",
        cancel_write_plan,
        plan_id=plan_id,
    )


@_register_core_tool
def inspect_schema_tool(
    include_raw_schema: bool = False,
    include_relations: bool = True,
    include_index_labels: bool = True,
    filter_kind: str | None = None,
    filter_name: str | None = None,
) -> dict:
    """Inspect HugeGraph schema objects and relations.

    Capability: READ.
    filter_kind values: property_key, vertex_label, edge_label, index_label.
    filter_name requires filter_kind and selects one schema object by name.
    include_raw_schema returns the raw HugeGraph schema; include_relations and
    include_index_labels control relation/index sections.
    """
    return _call_public_tool(
        "inspect_schema_tool",
        inspect_schema,
        include_raw_schema=include_raw_schema,
        include_relations=include_relations,
        include_index_labels=include_index_labels,
        filter_kind=filter_kind,
        filter_name=filter_name,
    )


@_register_core_tool
def query_graph_data_tool(
    target: str,
    operation: str,
    id: Any = None,
    ids: list[Any] | None = None,
    label: str | None = None,
    properties: dict[str, Any] | None = None,
    limit: int | None = None,
    page: str | None = None,
    cursor: str | None = None,
    fields: list[str] | None = None,
    vertex_id: Any = None,
    direction: str | None = None,
) -> dict:
    """Query HugeGraph vertices or edges by typed GraphManager operations.

    Capability: READ.
    target values: vertex, edge.
    operation values and required fields:
    - get_by_id: requires id.
    - get_by_ids: requires non-empty ids.
    - page: vertex requires label; edge may use label and/or vertex_id+direction.
    - condition: exact-match properties only; no Gremlin full-scan fallback.
    limit defaults to 100, rejects values above 500, and respects configured result
    limits. Use cursor and fields for bounded pagination and projection.
    """
    return _call_public_tool(
        "query_graph_data_tool",
        query_graph_data,
        target=target,
        operation=operation,
        id=id,
        ids=ids,
        label=label,
        properties=properties,
        limit=limit,
        page=page,
        cursor=cursor,
        fields=fields,
        vertex_id=vertex_id,
        direction=direction,
    )


@_register_core_tool
def traverse_graph_tool(
    operation: str,
    source_id: str | int,
    target_id: str | int | None = None,
    direction: str = "BOTH",
    label: str | None = None,
    max_depth: int = 2,
    max_degree: int = 16,
    capacity: int = 1000,
    limit: int | None = None,
    cursor: str | None = None,
    page_size: int | None = None,
) -> dict:
    """Execute a bounded graph traversal or path analysis query.

    Capability: READ.
    operation values: neighbors, k_out, shortest_path, paths.
    Hard budgets: max_depth <= 3, max_degree <= 64, capacity <= 5000, limit <= 100.
    """
    return _call_public_tool(
        "traverse_graph_tool",
        traverse_graph,
        operation=operation,
        source_id=source_id,
        target_id=target_id,
        direction=direction,
        label=label,
        max_depth=max_depth,
        max_degree=max_degree,
        capacity=capacity,
        limit=limit,
        cursor=cursor,
        page_size=page_size,
    )


@_register_core_tool
def get_task_status_tool(task_id: int) -> dict:
    """Query a HugeGraph async task status without loading large task_result payloads.

    Capability: ADMIN_READ (requires HUGEGRAPH_MCP_ADMIN_MODE=true and mcp:admin in HTTP mode).
    """
    gate = _admin_gate("get_task_status_tool", requires_write=False)
    if gate is not None:
        return gate
    return _call_public_tool(
        "get_task_status_tool",
        get_task_status,
        task_id=task_id,
    )


@_register_core_tool
def list_tasks_tool(
    status: str | None = None,
    limit: int = 20,
    page: str | None = None,
) -> dict:
    """List HugeGraph async tasks with bounded limit and sanitized fields.

    Capability: ADMIN_READ (requires HUGEGRAPH_MCP_ADMIN_MODE=true and mcp:admin in HTTP mode).
    """
    gate = _admin_gate("list_tasks_tool", requires_write=False)
    if gate is not None:
        return gate
    return _call_public_tool(
        "list_tasks_tool",
        list_tasks,
        status=status,
        limit=limit,
        page=page,
    )


@_register_core_tool
def cancel_task_tool(task_id: int) -> dict:
    """Request cancellation of a HugeGraph async task by task_id.

    Capability: ADMIN_WRITE (requires HUGEGRAPH_MCP_ADMIN_MODE=true, non-readonly,
    and mcp:admin + mcp:write in HTTP mode).
    """
    gate = _admin_gate("cancel_task_tool", requires_write=True)
    if gate is not None:
        return gate
    if requires_interactive_confirmation(_effective_config(), side_effect="admin"):
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            (
                "cancel_task_tool is disabled when HUGEGRAPH_MCP_CONFIRMATION_MODE=elicitation "
                "because direct admin writes cannot prompt interactively."
            ),
            suggestion="Set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual to run direct admin write tools.",
            retryable=False,
            source="cancel_task_tool",
            details={"reason_code": "ELICITATION_REQUIRED", "tool": "cancel_task_tool"},
        )
    return _call_public_tool(
        "cancel_task_tool",
        cancel_task,
        task_id=task_id,
    )


@_register_core_tool
def list_graphs_tool(prefix: str | None = None, limit: int = 50) -> dict:
    """List HugeGraph graphs in the configured graphspace.

    Capability: ADMIN_READ (requires HUGEGRAPH_MCP_ADMIN_MODE=true and mcp:admin in HTTP mode).
    """
    gate = _admin_gate("list_graphs_tool", requires_write=False)
    if gate is not None:
        return gate
    return _call_public_tool(
        "list_graphs_tool",
        list_graphs,
        prefix=prefix,
        limit=limit,
    )


# ========== Tools shared by core and legacy ==========


@_register_tool
def generate_gremlin_tool(
    query: str,
    execute: bool = False,
    output_types: list[str] | None = None,
    limit_policy: str = "reject_unbounded",
) -> dict:
    """Generate Gremlin without executing it. Capability: GENERATE.

    Every public raw Gremlin execution path is disabled until the hard resource
    budget contract is verified, so execute=true currently returns
    FEATURE_DISABLED. limit_policy remains as a compatibility parameter.
    """
    if execute:
        blocked = _raw_gremlin_hard_budget_gate("generate_gremlin_tool(execute=true)")
        if blocked:
            return blocked
        blocked = _admin_gate("generate_gremlin_tool(execute=true)")
        if blocked:
            return blocked
    return _call_public_tool(
        "generate_gremlin_tool",
        generate_gremlin,
        query=query,
        execute=execute,
        output_types=output_types,
        limit_policy=limit_policy,
    )


@_register_tool
def execute_gremlin_read_tool(gremlin_query: str, limit_policy: str = "reject_unbounded") -> dict:
    """Registered compatibility tool; raw read execution is currently disabled.

    Public raw Gremlin remains FEATURE_DISABLED until the deployment proves the
    complete server timeout/result cap, streaming byte cap, and readonly-principal
    contract. Use query_graph_data_tool for executable bounded reads.
    """
    blocked = _raw_gremlin_hard_budget_gate("execute_gremlin_read_tool")
    if blocked:
        return blocked
    blocked = _admin_gate("execute_gremlin_read_tool")
    if blocked:
        return blocked
    return _call_public_tool(
        "execute_gremlin_read_tool",
        execute_gremlin_read,
        gremlin_query,
        limit_policy=limit_policy,
    )


@_register_lean_tool
def retrieve_context_tool(
    query: str = "",
    mode: str = "hybrid",
    top_k: int = 10,
    seed_ids: list[Any] | None = None,
    cursor: str | None = None,
    page_size: int | None = None,
) -> dict:
    """Retrieve bounded graph, vector, or hybrid evidence via HugeGraph-AI."""
    return _call_public_tool(
        "retrieve_context_tool",
        retrieve_context,
        query=query,
        mode=mode,
        top_k=top_k,
        seed_ids=seed_ids,
        cursor=cursor,
        page_size=page_size,
    )


@_register_lean_tool
def validate_schema_tool(
    schema: dict[str, Any] | None = None,
    artifact_id: str | None = None,
) -> dict:
    """Validate a HugeGraph schema structure offline using hugegraph-llm-sdk."""
    return _call_public_tool(
        "validate_schema_tool",
        validate_schema_structure,
        schema=schema,
        artifact_id=artifact_id,
    )


@_register_tool
def extract_graph_data_tool(
    text: str,
    graph_schema: dict | None = None,
    example_prompt: str | None = None,
    review_options: dict[str, Any] | None = None,
    output: str = "inline",
) -> dict:
    """共享工具：自然语言文本 → 候选 graph_data（不写入）。

    返回提取的顶点和边数据，供后续导入使用。
    graph_schema 可传入 HugeGraph schema；为空时从当前 HugeGraph 读取 live schema，
    并在 schema_ref 中返回图目标和 schema fingerprint。
    """
    extra_kwargs: dict[str, Any] = {}
    if review_options is not None:
        extra_kwargs["review_options"] = review_options
    if output != "inline":
        extra_kwargs["output"] = output
    return _call_public_tool(
        "extract_graph_data_tool",
        extract_graph_data,
        text=text,
        schema=graph_schema,
        example_prompt=example_prompt,
        **extra_kwargs,
    )


@_register_tool
def design_schema_tool(operations: list[dict] | None = None) -> dict:
    """共享工具：schema 设计指导。

    提供 schema 设计建议和最佳实践。
    """
    return _call_public_tool(
        "design_schema_tool",
        manage_schema,
        mode="design",
        operations=operations,
    )


@_register_tool
def apply_schema_tool(
    mode: str,
    operations: list[dict] | None = None,
    confirm: bool = False,
    plan_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
) -> dict:
    """Schema design/validate/dry_run/apply entry point.

    Capability: SCHEMA_WRITE for mode=apply; READ-like validation for other modes.
    mode values:
    - design: schema design guidance; operations optional.
    - validate: validate operations against live schema.
    - dry_run: validate one confirmable schema operation and issue a persisted plan.
    - apply: deprecated compatibility confirmation for one confirmable schema operation.
      New clients confirm the returned plan_id with confirm_write_tool.
      Supports create_property_key, create_vertex_label, create_edge_label,
      append_vertex_label, and append_edge_label.
      Rejects create_index_label, schema eliminate, and remove/drop.
    """
    start = time.perf_counter()
    if mode == "apply" and ACTIVE_TOOLSET == "legacy":
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            "Schema apply is disabled in the legacy toolset. Use validate or dry_run mode.",
            suggestion="Use mode='validate' or mode='dry_run' to preview schema changes.",
            source="apply_schema_tool",
            details={"mode": mode, "tool": "apply_schema_tool"},
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )
    return _call_legacy_write_tool(
        "apply_schema_tool",
        manage_schema,
        mode=mode,
        operations=operations,
        confirm=confirm,
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
    )


@_register_core_tool
def mutate_graph_properties_tool(
    target: str,
    operation: str,
    id: Any,
    properties: dict[str, Any],
    dry_run: bool = True,
    confirm: bool = False,
    plan_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
) -> dict:
    """Append or eliminate properties on one vertex or edge.

    Capability: DATA_WRITE.
    target values: vertex, edge.
    operation values: append, eliminate. Dry-run returns a before/after preview
    with confirmable=false. Confirmed mutation returns FEATURE_DISABLED because
    HugeGraph 1.7.0 lacks a backend-enforced atomic compare-and-set update.
    """
    return _call_legacy_write_tool(
        "mutate_graph_properties_tool",
        mutate_graph_properties,
        target=target,
        operation=operation,
        id=id,
        properties=properties,
        dry_run=dry_run,
        confirm=confirm,
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
    )


# ========== Graph data import entry point ==========


@_register_tool
def import_graph_data_tool(
    mode: str,
    text: str | None = None,
    graph_schema: dict | None = None,
    example_prompt: str | None = None,
    graph_data: dict | None = None,
    dry_run: bool = True,
    confirm: bool = False,
    plan_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
) -> dict:
    """Extract or plan structured graph data import.

    mode="extract" returns candidate graph_data without writing.
    mode="ingest" only previews validated graph data: confirmable=false,
    preview_only=true, and no plan_id. Confirmation returns FEATURE_DISABLED
    without writing. mode="table" also returns FEATURE_DISABLED.
    """
    start = time.perf_counter()

    if mode == "extract":
        if not text:
            return envelope_err(
                ErrorType.VALIDATION_ERROR,
                "text is required for mode='extract'",
                source="import_graph_data_tool",
                duration_ms=(time.perf_counter() - start) * 1000.0,
            )
        return _call_public_tool(
            "import_graph_data_tool",
            extract_graph_data,
            text=text,
            schema=graph_schema,
            example_prompt=example_prompt,
        )

    if mode == "ingest":
        if graph_data is None:
            return envelope_err(
                ErrorType.VALIDATION_ERROR,
                "graph_data is required for mode='ingest'",
                source="import_graph_data_tool",
                duration_ms=(time.perf_counter() - start) * 1000.0,
            )
        return _call_legacy_write_tool(
            "import_graph_data_tool",
            manage_graph_data,
            mode="import",
            graph_data=graph_data,
            dry_run=dry_run,
            confirm=confirm,
            plan_hash=plan_hash,
            nonce=nonce,
            expires_at=expires_at,
            plan_tool_name="import_graph_data_tool",
        )

    if mode == "table":
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            "Table import is not supported by the current MCP contract.",
            suggestion=(
                "Use import_graph_data_tool(mode='extract') for text extraction, "
                "then import_graph_data_tool(mode='ingest') for validated graph_data."
            ),
            source="import_graph_data_tool",
            details={"mode": mode, "tool": "import_graph_data_tool"},
            duration_ms=(time.perf_counter() - start) * 1000.0,
        )

    return envelope_err(
        ErrorType.VALIDATION_ERROR,
        f"Unknown mode: {mode!r}. Use 'extract' or 'ingest'.",
        source="import_graph_data_tool",
        details={"mode": mode},
        duration_ms=(time.perf_counter() - start) * 1000.0,
    )


# ========== Controlled graph data deletion entry point ==========


@_register_tool
def delete_graph_data_tool(
    change_plan: dict,
    dry_run: bool = True,
    confirm: bool = False,
    plan_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
) -> dict:
    """Preview exact delete_vertex or delete_edge operations.

    An exact edge delete can be confirmed by plan_id after dry-run. Isolated
    vertex deletion is preview-only and confirmation returns FEATURE_DISABLED
    because the backend lacks an atomic no-incident-edge condition. Bulk
    conditional and cascade deletion are unsupported.
    """
    return _call_legacy_write_tool(
        "delete_graph_data_tool",
        manage_graph_data,
        mode="delete",
        change_plan=change_plan,
        dry_run=dry_run,
        confirm=confirm,
        plan_hash=plan_hash,
        nonce=nonce,
        expires_at=expires_at,
        plan_tool_name="delete_graph_data_tool",
    )


# ========== Advanced debugging tools ==========


_RESOURCE_VERSION_LOCK = threading.Lock()
_LAST_RESOURCE_VERSION = 0


def _next_resource_version() -> int:
    global _LAST_RESOURCE_VERSION
    with _RESOURCE_VERSION_LOCK:
        candidate = max(int(time.time() * 1000), _LAST_RESOURCE_VERSION + 1)
        _LAST_RESOURCE_VERSION = candidate
        return candidate


def _dispatch_outbox_invalidation(rt: Any, event: ResourceEvent | None) -> None:
    """Persist a non-plan event into the shared outbox (if provided) and wake the local relay."""

    async def _persist_and_nudge() -> None:
        if event is not None:
            publish_fn = getattr(rt.plan_store, "publish_outbox_events", None)
            if callable(publish_fn):
                try:
                    await publish_fn([event])
                except Exception:
                    logger.warning(
                        "Failed to publish resource event %s to shared outbox",
                        event.uri,
                        exc_info=True,
                    )
                    return
            else:
                logger.warning(
                    "OutboxSource %s does not support publish_outbox_events; skipping outbox publish for %s",
                    type(rt.plan_store).__name__,
                    event.uri,
                )
        if rt.outbox_relay is not None:
            rt.outbox_relay.trigger_poll()

    if event is None:
        if rt.outbox_relay is not None:
            rt.outbox_relay.trigger_poll()
        return

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if running_loop is not None:
        if rt._loop is not None and rt._loop is not running_loop and not rt._loop.is_closed() and rt._loop.is_running():
            asyncio.run_coroutine_threadsafe(_persist_and_nudge(), rt._loop)
        else:
            task = running_loop.create_task(_persist_and_nudge())
            _BACKGROUND_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_TASKS.discard)
        return

    if rt._loop is not None and not rt._loop.is_closed() and rt._loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(_persist_and_nudge(), rt._loop)
        try:
            fut.result(timeout=5.0)
        except Exception:
            logger.warning(
                "Timed out or failed persisting outbox event %s on runtime loop",
                event.uri,
                exc_info=True,
            )
        return

    async def _persist_ephemeral() -> None:
        from hugegraph_mcp.stores.postgres import PostgresPlanStore

        if isinstance(rt.plan_store, PostgresPlanStore) and rt.plan_store._pool is None:
            temp_store = PostgresPlanStore(rt.plan_store._dsn, deployment_id=rt.plan_store._deployment_id)
            try:
                await temp_store.prepare()
                await temp_store.publish_outbox_events([event])
            finally:
                await temp_store.close()
            return
        publish_fn = getattr(rt.plan_store, "publish_outbox_events", None)
        if callable(publish_fn):
            await publish_fn([event])

    try:
        if sys.platform == "win32":
            asyncio.run(_persist_ephemeral(), loop_factory=asyncio.SelectorEventLoop)
        else:
            asyncio.run(_persist_ephemeral())
    except Exception:
        logger.warning("Failed to publish outbox event %s in synchronous fallback", event.uri, exc_info=True)
    if rt.outbox_relay is not None:
        rt.outbox_relay.trigger_poll()


def _invalidate_and_publish_resource(
    kind: str,
    *,
    event_kind: str = "updated",
    already_persisted_in_outbox: bool = False,
) -> None:
    """Invalidate cached graph resources and publish a change event if runtime is active.

    When the active runtime uses an OutboxSource (e.g., PostgreSQL), all events flow
    through the shared event_outbox so every instance uses the single monotonic
    event_outbox.seq version space and never poisons SubscriptionManager.seen_versions
    with epoch-millisecond timestamps.
    """
    rt = get_current_runtime()
    if rt is None:
        return
    cfg = rt.config
    graphspace = cfg.graphspace or "DEFAULT"
    rt.resource_cache.invalidate_graph(cfg.deployment_id, graphspace, cfg.graph)
    if kind not in {"schema", "summary", "embeddings_vid"}:
        return

    uri = build_graph_resource_uri(cfg.deployment_id, graphspace, cfg.graph, kind)  # type: ignore[arg-type]

    if isinstance(rt.plan_store, OutboxSource):
        event: ResourceEvent | None = None
        if not already_persisted_in_outbox:
            event = ResourceEvent.create(
                deployment=cfg.deployment_id,
                graphspace=graphspace,
                graph=cfg.graph,
                uri=uri,
                kind=event_kind,  # type: ignore[arg-type]
                resource_version=_next_resource_version(),
            )
        _dispatch_outbox_invalidation(rt, event)
        return

    event = ResourceEvent.create(
        deployment=cfg.deployment_id,
        graphspace=graphspace,
        graph=cfg.graph,
        uri=uri,
        kind=event_kind,  # type: ignore[arg-type]
        resource_version=_next_resource_version(),
    )
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(rt.event_bus.publish(event))
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)
    except RuntimeError:
        if rt._loop is not None and not rt._loop.is_closed() and rt._loop.is_running():
            asyncio.run_coroutine_threadsafe(rt.event_bus.publish(event), rt._loop)


@_register_tool
def refresh_vid_embeddings_tool(confirm: bool = False) -> dict:
    """手动刷新 VID 嵌入 — 需 admin mode 且 readonly=false。"""
    blocked = _admin_gate("refresh_vid_embeddings_tool", requires_write=True)
    if blocked:
        return blocked
    if confirm and requires_interactive_confirmation(_effective_config(), side_effect="admin"):
        return envelope_err(
            ErrorType.FEATURE_DISABLED,
            (
                "refresh_vid_embeddings_tool(confirm=True) is disabled when "
                "HUGEGRAPH_MCP_CONFIRMATION_MODE=elicitation because direct admin writes "
                "cannot prompt interactively."
            ),
            suggestion="Preview with confirm=False or set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual.",
            retryable=False,
            source="refresh_vid_embeddings_tool",
            details={"reason_code": "ELICITATION_REQUIRED", "tool": "refresh_vid_embeddings_tool"},
        )
    result = _call_public_tool(
        "refresh_vid_embeddings_tool",
        refresh_vid_embeddings,
        confirm=confirm,
    )
    if result.get("ok") is True and confirm:
        _invalidate_and_publish_resource("embeddings_vid", already_persisted_in_outbox=False)
    return result


@_register_tool
def execute_gremlin_write_tool(gremlin_query: str) -> dict:
    """Disabled direct Gremlin write pending a verified hard-budget contract.

    Admin mode and readonly=false remain necessary but are not sufficient.
    """
    blocked = _raw_gremlin_hard_budget_gate("execute_gremlin_write_tool")
    if blocked:
        return blocked
    blocked = _admin_gate("execute_gremlin_write_tool", requires_write=True)
    if blocked:
        return blocked
    return _call_public_tool(
        "execute_gremlin_write_tool",
        execute_gremlin_write,
        gremlin_query,
        capability=Capability.DEBUG_WRITE,
    )


@_register_core_tool
def search_vid_embeddings_tool(query: str, top_k: int = 10) -> dict:
    """Search indexed vertex IDs semantically similar to a query string.

    Requires HUGEGRAPH_MCP_ALLOW_AI=true and a HugeGraph-AI service with
    /v1/vid-embeddings/search. Returns ranked VIDs and index freshness metadata.
    """
    return _call_public_tool(
        "search_vid_embeddings_tool",
        search_vid_embeddings,
        query=query,
        top_k=top_k,
    )


register_prompts(
    mcp,
    tool_names={
        spec.name
        for spec, _ in TOOL_REGISTRY.select(
            ACTIVE_TOOLSET,
            core_profile=ACTIVE_CORE_PROFILE,
            readonly=_INITIAL_CONFIG.readonly,
            allow_ai=_INITIAL_CONFIG.allow_ai,
            admin_mode=_INITIAL_CONFIG.admin_mode,
        )
    },
)


def create_server(config: MCPConfig | None = None, *, toolset: str | None = None) -> FastMCP:
    """Create an isolated FastMCP server instance bound to the given MCPConfig."""
    cfg = config or MCPConfig.from_env()
    active_toolset = (
        resolve_toolset(os.getenv("HUGEGRAPH_MCP_TOOLSET")) if toolset is None else resolve_toolset(toolset)
    )
    server = FastMCP(
        "HugeGraph MCP",
        version=distribution_version("hugegraph-mcp"),
        lifespan=create_runtime_lifespan(cfg),
    )
    _attach_runtime_middleware(server)
    register_resources(server)
    _register_health_routes(server)
    selected = TOOL_REGISTRY.select(
        active_toolset,
        core_profile=cfg.core_profile,
        readonly=cfg.readonly,
        allow_ai=cfg.allow_ai,
        admin_mode=cfg.admin_mode,
    )
    register_prompts(server, tool_names={spec.name for spec, _ in selected})
    for _spec, tool_func in selected:
        if tool_func is confirm_write_tool and requires_interactive_confirmation(cfg, side_effect="write"):
            server.tool()(_make_interactive_confirm_write_tool(cfg))
        else:
            server.tool()(tool_func)
    return server


def _assert_probe_routes_unshadowed(app: Any) -> None:
    """Verify reserved probe paths resolve exclusively to health/readiness handlers."""
    from starlette.routing import Match

    probe_names = {"healthz", "readyz"}
    for probe_path in sorted(PUBLIC_PROBE_PATHS):
        for method in sorted(PUBLIC_PROBE_METHODS):
            scope = {
                "type": "http",
                "method": method,
                "path": probe_path,
                "root_path": "",
                "headers": [],
                "query_string": b"",
            }
            matched_route = None
            for route in getattr(app, "routes", ()):
                match, _ = route.matches(scope)
                if match is Match.FULL:
                    matched_route = route
                    break
            if matched_route is None or getattr(matched_route, "name", None) not in probe_names:
                raise ValueError(
                    f"Reserved probe endpoint {method} {probe_path!r} is shadowed by another route "
                    f"({getattr(matched_route, 'path', None)!r})."
                )
        for method in ("POST", "DELETE", "PUT", "PATCH"):
            scope = {
                "type": "http",
                "method": method,
                "path": probe_path,
                "root_path": "",
                "headers": [],
                "query_string": b"",
            }
            for route in getattr(app, "routes", ()):
                match, _ = route.matches(scope)
                if match is Match.FULL:
                    raise ValueError(
                        f"Reserved probe path {probe_path!r} must not accept {method} requests "
                        f"(matched route {getattr(route, 'path', None)!r})."
                    )


def create_http_app(
    config: MCPConfig | None = None,
    *,
    require_auth: bool = True,
    verifier: BearerTokenVerifier | None = None,
):
    """Build the Starlette ASGI app for Streamable HTTP / SSE with Actor auth middleware."""
    cfg = config or MCPConfig.from_env()
    http_path = validate_http_path(cfg.http_path, field_name="HUGEGRAPH_MCP_HTTP_PATH")
    target_mcp = create_server(cfg) if config is not None else mcp
    transport = "streamable-http" if cfg.transport in {"http", "streamable-http"} else cfg.transport
    if transport == "sse":
        import fastmcp

        message_path = validate_http_path(
            fastmcp.settings.message_path,
            field_name="FASTMCP_MESSAGE_PATH",
            allow_root=False,
        )
        sse_canon = (http_path.rstrip("/") or "/").lower()
        msg_canon = (message_path.rstrip("/") or "/").lower()
        if sse_canon == msg_canon or sse_canon.startswith(f"{msg_canon}/") or msg_canon.startswith(f"{sse_canon}/"):
            raise ValueError(f"HUGEGRAPH_MCP_HTTP_PATH={http_path!r} overlaps with SSE message path {message_path!r}.")
    if verifier is None:
        secret = (os.getenv("HUGEGRAPH_MCP_BEARER_SECRET") or "").strip()
        if secret:
            raw_scopes = os.getenv("HUGEGRAPH_MCP_BEARER_SCOPES")
            if raw_scopes is None:
                scopes = frozenset({"mcp:read"}) if cfg.readonly else frozenset({"mcp:read", "mcp:write"})
            else:
                scopes = frozenset(s.strip() for s in raw_scopes.split(",") if s.strip())
            verifier = StaticSecretBearerVerifier(secret, scopes=scopes)
        elif cfg.oauth_issuer and (cfg.oauth_jwks_url or cfg.oauth_jwks_json):
            from hugegraph_mcp.oauth_verifier import OAuthBearerVerifier

            verifier = OAuthBearerVerifier(
                issuer=cfg.oauth_issuer,
                audience=cfg.oauth_audience,
                jwks_url=cfg.oauth_jwks_url,
                jwks_payload=cfg.oauth_jwks_json,
                required_scopes=tuple(sorted(cfg.oauth_required_scopes)),
            )
    app = target_mcp.http_app(
        path=http_path,
        transport=transport,  # type: ignore[arg-type]
        middleware=[
            Middleware(
                ActorContextMiddleware,
                require_auth=require_auth,
                verifier=verifier,
                runtime_getter=lambda: getattr(target_mcp, "_hugegraph_runtime", None),
                allowed_tenants=cfg.allowed_tenants,
            )
        ],
    )
    _assert_probe_routes_unshadowed(app)
    return app


def main() -> None:
    """CLI 入口 — 支持 stdio 与远程 streamable-http / sse 双模传输。"""
    import sys

    cfg = MCPConfig.from_env()
    transport = cfg.transport
    if transport == "stdio":
        target_mcp = create_server(cfg)
        if sys.platform == "win32" and cfg.plan_store_backend == "postgres":
            import asyncio

            asyncio.run(target_mcp.run_async(), loop_factory=asyncio.SelectorEventLoop)
            return
        target_mcp.run()
        return
    import uvicorn

    require_auth = parse_bool(
        os.getenv("HUGEGRAPH_MCP_REQUIRE_AUTH"),
        "HUGEGRAPH_MCP_REQUIRE_AUTH",
        True,
    )
    app = create_http_app(cfg, require_auth=require_auth)
    if sys.platform == "win32" and cfg.plan_store_backend == "postgres":
        import asyncio

        uv_server = uvicorn.Server(uvicorn.Config(app, host=cfg.http_host, port=cfg.http_port))
        asyncio.run(uv_server.serve(), loop_factory=asyncio.SelectorEventLoop)
        return
    uvicorn.run(app, host=cfg.http_host, port=cfg.http_port)


if __name__ == "__main__":  # pragma: no cover - manual launch
    main()
