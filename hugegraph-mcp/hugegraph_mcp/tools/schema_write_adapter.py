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

"""Canonical plan compiler, executor adapter, and reader for schema creates."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from copy import deepcopy
from typing import Any
from uuid import uuid4

from hugegraph_mcp.guard import Capability, guard
from hugegraph_mcp.plan_hash import PlanContext
from hugegraph_mcp.tools.schema_contract import field_specs_for_operation, schema_collection_for_operation
from hugegraph_mcp.tools.schema_utils import (
    normalized_schema_summary,
    property_names,
    schema_payload,
    user_data_without_server_metadata,
)
from hugegraph_mcp.write_plan import (
    ApplyReceipt,
    ApplyStatus,
    GraphTarget,
    OperationPlan,
    PlanStatus,
    WritePlan,
)

CREATE_SCHEMA = "CREATE_SCHEMA"
APPEND_SCHEMA = "APPEND_SCHEMA"


def _normalized_append_label_state(operation: dict[str, Any], live_schema: Any) -> dict[str, Any]:
    """Extract normalized mutable state of an existing vertex/edge label for append CAS."""
    from hugegraph_mcp.tools import manage_schema as schema_module

    schema_kind = str(operation["type"])
    name = str(operation["name"])
    payload = schema_payload(live_schema)
    if payload is None:
        payload = live_schema if isinstance(live_schema, dict) else {}
    collection = schema_collection_for_operation(schema_kind)
    name_spec = field_specs_for_operation(schema_kind).get("name")
    observed = (
        schema_module._find_schema_item(
            payload,
            collection,
            name,
            name_aliases=name_spec.aliases if name_spec else ("name",),
        )
        if collection is not None
        else None
    )
    if not isinstance(observed, dict):
        return {"exists": False}
    raw_nullable = observed.get("nullable_keys")
    if raw_nullable is None:
        raw_nullable = observed.get("nullableKeys")
    raw_ud = observed.get("user_data")
    if raw_ud is None:
        raw_ud = observed.get("userData")
    if raw_ud is None:
        raw_ud = observed.get("userdata")
    return {
        "exists": True,
        "schema_kind": schema_kind,
        "name": name,
        "properties": sorted(property_names(observed.get("properties"))),
        "nullable_keys": sorted(property_names(raw_nullable)),
        "user_data": dict(user_data_without_server_metadata(raw_ud) or {}),
    }


def _expected_desired_for_append(operation: dict[str, Any], live_schema: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    expected = _normalized_append_label_state(operation, live_schema)
    if not expected.get("exists"):
        schema_kind = str(operation["type"])
        name = str(operation["name"])
        return (
            {"exists": True, "schema_kind": schema_kind, "name": name},
            {"exists": True, "schema_kind": schema_kind, "name": name, "operation": operation},
        )
    merged_props = sorted(set(expected["properties"]) | set(property_names(operation.get("properties"))))
    merged_nullable = sorted(set(expected["nullable_keys"]) | set(property_names(operation.get("nullable_keys"))))
    merged_ud = dict(expected["user_data"])
    if isinstance(operation.get("user_data"), dict):
        merged_ud.update(deepcopy(operation["user_data"]))
    desired = {
        "exists": True,
        "schema_kind": expected["schema_kind"],
        "name": expected["name"],
        "properties": merged_props,
        "nullable_keys": merged_nullable,
        "user_data": merged_ud,
        "operation": operation,
    }
    return expected, desired


def _append_state_equals(current: Mapping[str, Any], target_state: Mapping[str, Any]) -> bool:
    from hugegraph_mcp.tools.manage_schema import _json_values_equal

    if not current.get("exists") or not target_state.get("exists"):
        return bool(current.get("exists")) == bool(target_state.get("exists"))
    for key in ("properties", "nullable_keys", "user_data"):
        if key in target_state and not _json_values_equal(current.get(key), target_state.get(key)):
            return False
    return True


def compile_schema_write_plan(
    operation: dict[str, Any],
    *,
    plan_context: PlanContext,
    live_schema: dict[str, Any],
) -> WritePlan:
    """Compile exactly one validated schema create or append into an immutable plan."""

    canonical_operation = deepcopy(operation)
    plan_id = f"wp_{uuid4().hex}"
    operation_id = f"{plan_id}:op:0000"
    schema_kind = str(canonical_operation["type"])
    name = str(canonical_operation["name"])
    target = {
        "schema_kind": schema_kind,
        "name": name,
        "operation": canonical_operation,
    }
    is_append = schema_kind in {"append_vertex_label", "append_edge_label"}
    plan_kind = APPEND_SCHEMA if is_append else CREATE_SCHEMA
    if is_append:
        expected_state, desired = _expected_desired_for_append(canonical_operation, live_schema)
    else:
        expected_state = {"exists": False}
        desired = {
            "exists": True,
            "schema_kind": schema_kind,
            "name": name,
            "operation": canonical_operation,
        }
    created_at = int(time.time())
    return WritePlan(
        plan_id=plan_id,
        tool_name="apply_schema_tool",
        graph_target=GraphTarget(
            graph_url=plan_context.graph_url,
            graph_name=plan_context.graph_name,
            graphspace=plan_context.graphspace,
        ),
        principal=plan_context.principal,
        operations=(
            OperationPlan(
                operation_id=operation_id,
                kind=plan_kind,
                target=target,
                expected_state=expected_state,
                desired_state=desired,
                idempotency_key=_digest(target),
            ),
        ),
        payload_digest=_digest({"operations": [canonical_operation]}),
        schema_fingerprint=_digest(normalized_schema_summary(live_schema, include_user_data=True)),
        status=PlanStatus.ISSUED,
        created_at=created_at,
        expires_at=max(created_at + 1, int(plan_context.expires_at)),
    )


def schema_create_adapter(plan: WritePlan, operation: OperationPlan, attempt: int) -> ApplyReceipt:
    """Execute a persisted schema create or append through the shared safe boundary."""

    mismatch = _target_mismatch(plan, operation, attempt)
    if mismatch is not None:
        return mismatch
    if guard(Capability.SCHEMA_WRITE) is not None:
        return _receipt(
            plan,
            operation,
            attempt,
            ApplyStatus.REJECTED,
            {"write_allowed": False},
            reason_code="READONLY_VIOLATION",
        )

    # Delayed import prevents a module cycle: manage_schema imports the plan
    # compiler, while the default executor registry imports this adapter.
    from hugegraph_mcp.tools import manage_schema as schema_module

    op_dict = operation.to_dict()
    raw_operation = op_dict["target"]["operation"]
    expected_state = op_dict["expected_state"]
    desired_state = op_dict["desired_state"]
    live_schema = schema_module.current_live_schema()
    if operation.kind == APPEND_SCHEMA:
        current_state = _normalized_append_label_state(raw_operation, live_schema)
        if not current_state.get("exists"):
            return _receipt(
                plan,
                operation,
                attempt,
                ApplyStatus.CONFLICT,
                current_state,
                reason_code="SCHEMA_CONFLICT",
            )
        if "properties" in desired_state and _append_state_equals(current_state, desired_state):
            return _receipt(
                plan,
                operation,
                attempt,
                ApplyStatus.ALREADY_APPLIED,
                current_state,
                reason_code=_reason_code(ApplyStatus.ALREADY_APPLIED),
            )
        if "properties" in expected_state and not _append_state_equals(current_state, expected_state):
            return _receipt(
                plan,
                operation,
                attempt,
                ApplyStatus.CONFLICT,
                current_state,
                reason_code="SCHEMA_CONFLICT",
            )
    result = schema_module.apply_schema_operations(
        [raw_operation],
        live_schema=live_schema,
    )
    try:
        status = ApplyStatus(result["status"])
    except (KeyError, TypeError, ValueError) as exc:
        return _receipt(
            plan,
            operation,
            attempt,
            ApplyStatus.UNKNOWN,
            None,
            reason_code="NON_CANONICAL_RECEIPT",
            reason=f"schema executor returned a non-canonical receipt: {exc}",
            reconciliation_required=True,
        )
    return _receipt(
        plan,
        operation,
        attempt,
        status,
        result.get("observed_state"),
        reason_code=_reason_code(status),
        reason=result.get("reason") if isinstance(result.get("reason"), str) else None,
        reconciliation_required=status is ApplyStatus.UNKNOWN,
        committed=status is ApplyStatus.APPLIED,
    )


def schema_reconcile_reader(_plan: WritePlan, operation: OperationPlan) -> Mapping[str, Any]:
    """Read one schema object by kind and name without mutating it."""

    from hugegraph_mcp.tools import manage_schema as schema_module

    op_dict = operation.to_dict()
    raw_operation = op_dict["target"]["operation"]
    expected_state = op_dict["expected_state"]
    desired_state = op_dict["desired_state"]
    live_schema = schema_module.current_live_schema()
    if operation.kind == APPEND_SCHEMA:
        current_state = _normalized_append_label_state(raw_operation, live_schema)
        if not current_state.get("exists"):
            return {"exists": False}
        if "properties" in desired_state and _append_state_equals(current_state, desired_state):
            return dict(operation.desired_state)
        if "properties" in expected_state and _append_state_equals(current_state, expected_state):
            return dict(operation.expected_state)
        return current_state
    state, observed = schema_module._schema_object_state(
        raw_operation,
        live_schema,
    )
    if state == "identical":
        return dict(operation.desired_state)
    if state == "missing":
        return {"exists": False}
    if state == "pending":
        return dict(operation.expected_state)
    return {
        "exists": True,
        "schema_kind": operation.target["schema_kind"],
        "name": operation.target["name"],
        "conflicting_object": observed or {},
    }


def register_schema_write_adapters(registry: Any) -> None:
    registry.register(CREATE_SCHEMA, schema_create_adapter)
    registry.register(APPEND_SCHEMA, schema_create_adapter)


def register_schema_reconcile_readers(registry: Any) -> None:
    registry.register(CREATE_SCHEMA, schema_reconcile_reader)
    registry.register(APPEND_SCHEMA, schema_reconcile_reader)


def _target_mismatch(
    plan: WritePlan,
    operation: OperationPlan,
    attempt: int,
) -> ApplyReceipt | None:
    from hugegraph_mcp.target_context import resolve_target_from_config, target_mismatch_details

    mismatch = target_mismatch_details(resolve_target_from_config(), plan)
    if mismatch is None:
        return None
    return _receipt(
        plan,
        operation,
        attempt,
        ApplyStatus.REJECTED,
        {"target_matches": False, **mismatch},
        reason_code="TARGET_CHANGED",
    )


def _receipt(
    plan: WritePlan,
    operation: OperationPlan,
    attempt: int,
    status: ApplyStatus,
    observed_state: Mapping[str, Any] | None,
    *,
    reason_code: str,
    reason: str | None = None,
    reconciliation_required: bool = False,
    committed: bool = False,
) -> ApplyReceipt:
    return ApplyReceipt(
        plan_id=plan.plan_id,
        operation_id=operation.operation_id,
        status=status,
        observed_state=observed_state,
        reason_code=reason_code,
        reason=reason,
        attempt=attempt,
        reconciliation_required=reconciliation_required,
        committed_at=int(time.time()) if committed else None,
    )


def _reason_code(status: ApplyStatus) -> str:
    return {
        ApplyStatus.APPLIED: "SCHEMA_CREATED",
        ApplyStatus.ALREADY_APPLIED: "SCHEMA_ALREADY_APPLIED",
        ApplyStatus.CONFLICT: "SCHEMA_OBJECT_CONFLICT",
        ApplyStatus.UNKNOWN: "SCHEMA_CREATE_OUTCOME_UNKNOWN",
    }.get(status, status.value)


def _digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
