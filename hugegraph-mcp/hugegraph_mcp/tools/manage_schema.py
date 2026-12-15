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

"""Schema 管理统一入口 — design / validate / dry_run / apply 模式。

core 解锁最窄 schema apply：create_property_key、create_vertex_label、
create_edge_label。index/rebuild、schema remove/drop、schema append/eliminate
仍不在 P0a 范围内。
"""

from copy import deepcopy
from dataclasses import replace
from typing import Any

from pyhugegraph.client import PyHugeClient

from hugegraph_mcp import schema_tools
from hugegraph_mcp.config import get_effective_config
from hugegraph_mcp.confirmable_workflow import (
    confirm_required_error,
    nonce_digest,
    plan_hash_error,
    resolve_legacy_plan_for_confirm,
)
from hugegraph_mcp.envelope import ErrorType, envelope_err, envelope_ok
from hugegraph_mcp.guard import Capability, guard
from hugegraph_mcp.hugegraph_client import build_hugegraph_client
from hugegraph_mcp.plan_hash import (
    PlanContext,
    build_plan_context,
    compute_payload_digest,
    compute_plan_hash,
    verify_plan_hash,
)
from hugegraph_mcp.plan_store import LegacyNonceConflictError, plan_store_from_config
from hugegraph_mcp.tools.live_schema import current_live_schema
from hugegraph_mcp.tools.schema_contract import (
    SUPPORTED_FIELDS,
    apply_fields_for_operation,
    field_specs_for_operation,
    schema_collection_for_operation,
)
from hugegraph_mcp.tools.schema_utils import (
    normalized_schema_summary,
    schema_payload,
    user_data_without_server_metadata,
)
from hugegraph_mcp.tools.schema_write_adapter import compile_schema_write_plan
from hugegraph_mcp.write_limits import (
    collect_write_limit_errors,
    operation_count_from_list,
    write_limit_envelope,
)
from hugegraph_mcp.write_plan import ApplyReceipt, ApplyStatus, PlanStatus

ALLOWED_OPERATION_TYPES = frozenset(
    {
        "create_property_key",
        "create_vertex_label",
        "create_edge_label",
        "create_index_label",
        "append_vertex_label",
        "append_edge_label",
    }
)
P0A_APPLY_OPERATION_TYPES = frozenset(
    {
        "create_property_key",
        "create_vertex_label",
        "create_edge_label",
        "append_vertex_label",
        "append_edge_label",
    }
)

REQUIRED_FIELDS = {
    "create_property_key": ("name", "data_type"),
    "create_vertex_label": ("name",),
    "create_edge_label": ("name", "source_label", "target_label"),
    "create_index_label": ("name", "base_type", "base_label"),
    "append_vertex_label": ("name",),
    "append_edge_label": ("name",),
}

IDENTIFIER_FIELDS = {
    "create_property_key": ("name",),
    "create_vertex_label": ("name",),
    "create_edge_label": ("name", "source_label", "target_label"),
    "create_index_label": ("name", "base_label"),
    "append_vertex_label": ("name",),
    "append_edge_label": ("name",),
}

UNSUPPORTED_EDGE_LABEL_FIELDS = frozenset({"parent_label", "parentLabel", "edgelabel_type", "edgeLabelType"})

PROPERTY_KEY_DATA_TYPES = frozenset(
    {
        "TEXT",
        "INT",
        "INTEGER",
        "LONG",
        "DOUBLE",
        "FLOAT",
        "BOOLEAN",
        "BOOL",
        "DATE",
        "BYTE",
        "BLOB",
        "OBJECT",
    }
)
PROPERTY_KEY_CARDINALITIES = frozenset({"SINGLE", "SET", "LIST"})
PROPERTY_KEY_AGGREGATE_TYPES = frozenset({"NONE", "OLD", "SUM", "MIN", "MAX", "SET", "LIST"})
VERTEX_LABEL_ID_STRATEGIES = frozenset({"PRIMARY_KEY", "CUSTOMIZE_STRING", "CUSTOMIZE_NUMBER", "AUTOMATIC"})
EDGE_LABEL_FREQUENCIES = frozenset({"SINGLE", "MULTIPLE"})

PROPERTY_KEY_DATA_TYPE_METHODS = {
    "TEXT": "as_text",
    "INT": "as_int",
    "INTEGER": "as_int",
    "LONG": "as_long",
    "DOUBLE": "as_double",
    "FLOAT": "as_float",
    "BOOLEAN": "as_bool",
    "BOOL": "as_bool",
    "DATE": "as_date",
    "BYTE": "as_byte",
    "BLOB": "as_blob",
    "OBJECT": "as_object",
}
PROPERTY_KEY_CARDINALITY_METHODS = {
    "SINGLE": "value_single",
    "SET": "value_set",
    "LIST": "value_list",
}
PROPERTY_KEY_AGGREGATE_METHODS = {
    "OLD": "calc_old",
    "SUM": "calc_sum",
    "MIN": "calc_min",
    "MAX": "calc_max",
}
PROPERTY_KEY_DIRECT_AGGREGATE_TYPES = frozenset({"NONE", "SET", "LIST"})
PROPERTY_KEY_AGGREGATE_CARDINALITIES = {
    "NONE": frozenset({"SINGLE", "SET", "LIST"}),
    "OLD": frozenset({"SINGLE"}),
    "SUM": frozenset({"SINGLE"}),
    "MIN": frozenset({"SINGLE"}),
    "MAX": frozenset({"SINGLE"}),
    "SET": frozenset({"SET"}),
    "LIST": frozenset({"LIST"}),
}
PROPERTY_KEY_DATA_TYPE_CANONICAL = {
    "INTEGER": "INT",
    "BOOL": "BOOLEAN",
}
VERTEX_LABEL_ID_STRATEGY_METHODS = {
    "PRIMARY_KEY": "use_primary_key_id",
    "CUSTOMIZE_STRING": "use_customize_string_id",
    "CUSTOMIZE_NUMBER": "use_customize_number_id",
    "AUTOMATIC": "use_automatic_id",
}
EDGE_LABEL_FREQUENCY_METHODS = {
    "SINGLE": "single_time",
    "MULTIPLE": "multi_times",
}


ValidationError = dict[str, Any]


def _operation_type(operation: dict[str, Any]) -> str:
    return str(operation.get("type", ""))


def _is_delete_operation(op_type: str) -> bool:
    lowered = op_type.lower()
    return "delete" in lowered or "drop" in lowered


def _validation_error(
    operation_index: int,
    operation: Any,
    reason: str,
    suggestion: str,
) -> ValidationError:
    return {
        "operation_index": operation_index,
        "operation": operation,
        "reason": reason,
        "suggestion": suggestion,
    }


def _validate_supported_fields(
    *,
    idx: int,
    operation: dict[str, Any],
    op_type: str,
    errors: list[ValidationError],
) -> None:
    supported = SUPPORTED_FIELDS.get(op_type)
    if supported is None:
        return

    # Parent/child edge fields have a dedicated, backwards-compatible error
    # below; leave them out here so callers retain that actionable message.
    unknown = [
        field
        for field in operation
        if field not in supported and not (op_type == "create_edge_label" and field in UNSUPPORTED_EDGE_LABEL_FIELDS)
    ]
    if not unknown:
        return
    unknown.sort(key=str)
    errors.append(
        _validation_error(
            idx,
            operation,
            f"unsupported field(s) for {op_type}: {', '.join(map(str, unknown))}",
            "Remove unsupported fields; this operation only accepts the documented schema fields.",
        )
    )


def _validate_bool_field(
    *,
    idx: int,
    operation: dict[str, Any],
    field: str,
    errors: list[ValidationError],
) -> None:
    if field in operation and type(operation[field]) is not bool:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a boolean, got {type(operation[field]).__name__}",
                f"Use true or false for {field}.",
            )
        )


def _validate_user_data_field(
    *,
    idx: int,
    operation: dict[str, Any],
    errors: list[ValidationError],
    field: str = "user_data",
) -> None:
    if field in operation and not isinstance(operation[field], dict):
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be an object",
                f"Use a JSON object for {field}.",
            )
        )


def _validate_index_labels_field(
    *,
    idx: int,
    operation: dict[str, Any],
    errors: list[ValidationError],
) -> None:
    if "index_labels" not in operation:
        return
    values = operation["index_labels"]
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        errors.append(
            _validation_error(
                idx,
                operation,
                "index_labels must be a list of non-empty strings",
                "Use an array of index label names for index_labels.",
            )
        )
        return

    duplicate_names = _duplicate_names(values)
    if duplicate_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                "index_labels contains duplicate name(s): " + ", ".join(duplicate_names),
                "Remove duplicate index label names from index_labels.",
            )
        )


def _schema_items(live_schema: dict[str, Any], key: str) -> set[str]:
    schema = schema_payload(live_schema) or {}
    aliases = {
        "propertykeys": ("propertykeys", "property_keys", "propertyKeys"),
        "vertexlabels": ("vertexlabels", "vertex_labels", "vertexLabels"),
        "edgelabels": ("edgelabels", "edge_labels", "edgeLabels"),
        "indexlabels": ("indexlabels", "index_labels", "indexLabels"),
    }
    items = _field_value(schema, *aliases.get(key, (key,)))
    if not isinstance(items, list):
        return set()
    names: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _field_value(item, "name", "property_name", "propertyName")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _collect_planned_creates(
    operations: list[dict[str, Any]],
) -> tuple[dict[str, set[str]], list[ValidationError]]:
    planned = {
        "property_keys": set(),
        "vertex_labels": set(),
        "edge_labels": set(),
        "index_labels": set(),
    }
    errors: list[ValidationError] = []
    create_type_to_key = {
        "create_property_key": "property_keys",
        "create_vertex_label": "vertex_labels",
        "create_edge_label": "edge_labels",
        "create_index_label": "index_labels",
    }
    create_type_to_label = {
        "create_property_key": "property_key",
        "create_vertex_label": "vertex_label",
        "create_edge_label": "edge_label",
        "create_index_label": "index_label",
    }

    for idx, operation in enumerate(operations):
        if not isinstance(operation, dict):
            continue

        op_type = _operation_type(operation)
        planned_key = create_type_to_key.get(op_type)
        if planned_key is None:
            continue

        name = operation.get("name")
        # Non-string names are reported by identifier validation; they may be unhashable.
        if not isinstance(name, str) or not name:
            continue

        if name in planned[planned_key]:
            errors.append(
                _validation_error(
                    idx,
                    operation,
                    f"duplicate {op_type} name {name} within the same batch",
                    (f"Define each {create_type_to_label[op_type]} only once per schema operation batch."),
                )
            )
            continue

        planned[planned_key].add(name)

    return planned, errors


def _validate_property_references(
    *,
    idx: int,
    operation: dict[str, Any],
    field: str,
    property_keys: set[str],
    errors: list[ValidationError],
) -> None:
    values = operation.get(field, [])
    if values in (None, ""):
        return
    if not isinstance(values, list):
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a list",
                f"Use an array of existing property key names for {field}.",
            )
        )
        return

    invalid_names = _invalid_schema_names(values)
    if invalid_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must contain non-empty string names",
                f"Use only non-empty schema property key names for {field}.",
            )
        )
        return

    duplicate_names = _duplicate_names(values)
    if duplicate_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} contains duplicate name(s): {', '.join(duplicate_names)}",
                f"Remove duplicate property key names from {field}.",
            )
        )
        return

    missing_properties = [name for name in values if name not in property_keys]
    if missing_properties:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} references undefined property key(s): {', '.join(missing_properties)}",
                "Create these property keys first and rerun validation after they exist in the live schema.",
            )
        )


def _validate_property_subset_references(
    *,
    idx: int,
    operation: dict[str, Any],
    field: str,
    property_keys: set[str],
    errors: list[ValidationError],
) -> None:
    values = operation.get(field)
    if values is None:
        return
    if not isinstance(values, list):
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a list",
                f"Use an array of existing property key names for {field}.",
            )
        )
        return

    if not values:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a non-empty list",
                f"Use one or more existing property key names for {field}.",
            )
        )
        return

    invalid_names = _invalid_schema_names(values)
    if invalid_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must contain non-empty string names",
                f"Use only non-empty schema property key names for {field}.",
            )
        )
        return

    duplicate_names = _duplicate_names(values)
    if duplicate_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} contains duplicate name(s): {', '.join(duplicate_names)}",
                f"Remove duplicate property key names from {field}.",
            )
        )
        return

    missing_properties = [name for name in values if name not in property_keys]
    if missing_properties:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} references undefined property key(s): {', '.join(missing_properties)}",
                "Create these property keys first and rerun validation after they exist in the live schema.",
            )
        )

    properties = operation.get("properties") or []
    if not isinstance(properties, list):
        return

    missing_from_label = [name for name in values if name not in properties]
    if missing_from_label:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be included in properties: {', '.join(missing_from_label)}",
                f"Add each {field} entry to properties before using it in {field}.",
            )
        )


def _validate_enum_field(
    *,
    idx: int,
    operation: dict[str, Any],
    field: str,
    allowed_values: frozenset[str],
    errors: list[ValidationError],
    required: bool,
    default: str | None = None,
) -> str | None:
    raw_value = operation.get(field)
    if raw_value in (None, ""):
        if default is not None:
            return default
        if not required:
            return None

    if not isinstance(raw_value, str):
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a string, got {type(raw_value).__name__}",
                f"Use one of: {', '.join(sorted(allowed_values))} for {field}.",
            )
        )
        return None

    normalized = raw_value.upper()
    if normalized not in allowed_values:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"unsupported {field}: {raw_value!r}",
                f"Use one of: {', '.join(sorted(allowed_values))} for {field}.",
            )
        )
        return None

    return _canonical_enum_value(field, normalized)


def _validate_property_key_aggregate_cardinality(
    *,
    idx: int,
    operation: dict[str, Any],
    cardinality: str | None,
    aggregate_type: str | None,
    errors: list[ValidationError],
) -> None:
    if aggregate_type is None:
        return
    allowed_cardinalities = PROPERTY_KEY_AGGREGATE_CARDINALITIES.get(aggregate_type)
    if allowed_cardinalities is None or cardinality in allowed_cardinalities:
        return
    errors.append(
        _validation_error(
            idx,
            operation,
            (f"aggregate_type {aggregate_type!r} is not allowed with cardinality {cardinality!r}"),
            (f"Use cardinality in {sorted(allowed_cardinalities)} for aggregate_type {aggregate_type!r}."),
        )
    )


def _validate_identifier_field(
    *,
    idx: int,
    operation: dict[str, Any],
    field: str,
    errors: list[ValidationError],
) -> bool:
    value = operation.get(field)
    if not isinstance(value, str) or not value.strip():
        errors.append(
            _validation_error(
                idx,
                operation,
                f"{field} must be a non-empty string, got {value!r}",
                f"Provide {field} as a non-empty string identifier.",
            )
        )
        return False
    return True


def _validate_vertex_primary_keys(
    *,
    idx: int,
    operation: dict[str, Any],
    id_strategy: str | None,
    property_keys: set[str],
    errors: list[ValidationError],
) -> None:
    if id_strategy is None:
        return
    if id_strategy != "PRIMARY_KEY":
        return

    primary_keys = operation.get("primary_keys")
    if not primary_keys:
        errors.append(
            _validation_error(
                idx,
                operation,
                "primary_keys is required when id_strategy is PRIMARY_KEY",
                "Add non-empty primary_keys or set id_strategy to AUTOMATIC/CUSTOMIZE_STRING/CUSTOMIZE_NUMBER.",
            )
        )
        return

    if not isinstance(primary_keys, list):
        errors.append(
            _validation_error(
                idx,
                operation,
                "primary_keys must be a list",
                "Use an array of property key names for primary_keys.",
            )
        )
        return

    invalid_names = _invalid_schema_names(primary_keys)
    if invalid_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                "primary_keys must contain non-empty string names",
                "Use only non-empty property key names for primary_keys.",
            )
        )
        return

    duplicate_names = _duplicate_names(primary_keys)
    if duplicate_names:
        errors.append(
            _validation_error(
                idx,
                operation,
                f"primary_keys contains duplicate name(s): {', '.join(duplicate_names)}",
                "Remove duplicate names from primary_keys.",
            )
        )
        return

    properties = operation.get("properties") or []
    if not isinstance(properties, list):
        return

    missing_from_properties = [name for name in primary_keys if name not in properties]
    if missing_from_properties:
        errors.append(
            _validation_error(
                idx,
                operation,
                "primary_keys must be included in properties: " + ", ".join(missing_from_properties),
                "Add each primary key to properties before using it as a primary key.",
            )
        )

    missing_property_keys = [name for name in primary_keys if name not in property_keys]
    if missing_property_keys:
        errors.append(
            _validation_error(
                idx,
                operation,
                "primary_keys references undefined property key(s): " + ", ".join(missing_property_keys),
                "Create these property keys first and rerun validation after they exist in the live schema.",
            )
        )


def _invalid_schema_names(values: list[Any]) -> list[Any]:
    return [value for value in values if not isinstance(value, str) or not value]


def _duplicate_names(values: list[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: list[str] = []
    for value in values:
        if value in seen and value not in duplicates:
            duplicates.append(value)
        seen.add(value)
    return duplicates


def _validation_warnings(operations: list[dict[str, Any]]) -> list[str]:
    warnings: list[str] = []
    for idx, operation in enumerate(operations):
        if not isinstance(operation, dict):
            continue
        id_strategy = str(operation.get("id_strategy", "PRIMARY_KEY")).upper()
        if (
            operation.get("type") == "create_vertex_label"
            and id_strategy != "PRIMARY_KEY"
            and not operation.get("primary_keys")
        ):
            warnings.append(f"operation {idx} (create_vertex_label) has no primary_keys definition")
    return warnings


def validate_schema_operations(
    operations: list[dict[str, Any]], live_schema: dict[str, Any] | None = None
) -> dict[str, Any]:
    """校验 schema 操作与 live schema 的兼容性。

    检查操作类型白名单、必填字段、property key 存在性、
    边端点 label 存在性、索引 base_label 存在性、重复定义检测。
    """
    errors: list[ValidationError] = []

    if not isinstance(operations, list):
        return {
            "valid": False,
            "errors": [
                _validation_error(
                    -1,
                    operations,
                    "operations must be a list",
                    "Pass schema operations as a JSON array.",
                )
            ],
            "warnings": [],
        }

    live_schema = current_live_schema(live_schema)
    live_property_keys = _schema_items(live_schema, "propertykeys")
    live_vertex_labels = _schema_items(live_schema, "vertexlabels")
    live_edge_labels = _schema_items(live_schema, "edgelabels")
    live_index_labels = _schema_items(live_schema, "indexlabels")
    planned_creates, duplicate_errors = _collect_planned_creates(operations)
    errors.extend(duplicate_errors)

    # Validation mirrors apply order: an operation may reference live schema and
    # earlier creates in the same batch, but not later creates that would fail at
    # apply time and potentially leave a partial schema behind.
    available_property_keys = set(live_property_keys)
    available_vertex_labels = set(live_vertex_labels)
    available_edge_labels = set(live_edge_labels)

    for idx, operation in enumerate(operations):
        if not isinstance(operation, dict):
            errors.append(
                _validation_error(
                    idx,
                    operation,
                    "operation must be an object",
                    "Replace this item with a schema operation object.",
                )
            )
            continue

        op_type = _operation_type(operation)
        if _is_delete_operation(op_type):
            errors.append(
                _validation_error(
                    idx,
                    operation,
                    f"unsupported delete/drop type: {op_type}",
                    "Use create-only schema operations; destructive schema changes are not supported.",
                )
            )
            continue

        if op_type not in ALLOWED_OPERATION_TYPES:
            errors.append(
                _validation_error(
                    idx,
                    operation,
                    f"unsupported type: {op_type}",
                    "Use one of: create_property_key, create_vertex_label, create_edge_label, create_index_label.",
                )
            )
            continue

        _validate_supported_fields(
            idx=idx,
            operation=operation,
            op_type=op_type,
            errors=errors,
        )
        # Value-shape checks are derived from the same field contract used by
        # apply and post-read matching.  In particular, ``user_data`` must not
        # be accepted as an arbitrary scalar on property keys or labels.
        for field, spec in field_specs_for_operation(op_type).items():
            if spec.kind == "boolean":
                _validate_bool_field(
                    idx=idx,
                    operation=operation,
                    field=field,
                    errors=errors,
                )
            elif spec.kind == "mapping":
                _validate_user_data_field(
                    idx=idx,
                    operation=operation,
                    errors=errors,
                    field=field,
                )
        if op_type == "create_vertex_label":
            _validate_index_labels_field(idx=idx, operation=operation, errors=errors)

        for field in REQUIRED_FIELDS[op_type]:
            if field not in operation or operation[field] in (None, ""):
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"missing required field: {field}",
                        f"Add {field} to the {op_type} operation.",
                    )
                )
        if any(field not in operation or operation[field] in (None, "") for field in REQUIRED_FIELDS[op_type]):
            continue

        identifier_ok = all(
            _validate_identifier_field(idx=idx, operation=operation, field=field, errors=errors)
            for field in IDENTIFIER_FIELDS.get(op_type, ())
        )
        if not identifier_ok:
            continue

        name = operation.get("name")
        if op_type == "create_property_key":
            if name in live_property_keys:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"property key already exists: {name}",
                        "Use a new property key name or remove this create_property_key operation.",
                    )
                )
            _validate_enum_field(
                idx=idx,
                operation=operation,
                field="data_type",
                allowed_values=PROPERTY_KEY_DATA_TYPES,
                errors=errors,
                required=True,
                default="TEXT",
            )
            cardinality = _validate_enum_field(
                idx=idx,
                operation=operation,
                field="cardinality",
                allowed_values=PROPERTY_KEY_CARDINALITIES,
                errors=errors,
                required=False,
                default="SINGLE",
            )
            aggregate_type = None
            if operation.get("aggregate_type") not in (None, ""):
                aggregate_type = _validate_enum_field(
                    idx=idx,
                    operation=operation,
                    field="aggregate_type",
                    allowed_values=PROPERTY_KEY_AGGREGATE_TYPES,
                    errors=errors,
                    required=False,
                )
            _validate_property_key_aggregate_cardinality(
                idx=idx,
                operation=operation,
                cardinality=cardinality,
                aggregate_type=aggregate_type,
                errors=errors,
            )
        elif op_type == "create_vertex_label":
            if name in live_vertex_labels:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"vertex label already exists: {name}",
                        "Use a new vertex label name or remove this create_vertex_label operation.",
                    )
                )
            id_strategy = _validate_enum_field(
                idx=idx,
                operation=operation,
                field="id_strategy",
                allowed_values=VERTEX_LABEL_ID_STRATEGIES,
                errors=errors,
                required=False,
                default="PRIMARY_KEY",
            )
            _validate_property_references(
                idx=idx,
                operation=operation,
                field="properties",
                property_keys=available_property_keys,
                errors=errors,
            )
            _validate_vertex_primary_keys(
                idx=idx,
                operation=operation,
                id_strategy=id_strategy,
                property_keys=available_property_keys,
                errors=errors,
            )
            _validate_property_subset_references(
                idx=idx,
                operation=operation,
                field="nullable_keys",
                property_keys=available_property_keys,
                errors=errors,
            )
        elif op_type in {"append_vertex_label", "append_edge_label"}:
            target_labels = live_vertex_labels if op_type == "append_vertex_label" else live_edge_labels
            kind_label = "vertex label" if op_type == "append_vertex_label" else "edge label"
            if name not in target_labels:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"{kind_label} does not exist: {name}",
                        f"Create {kind_label} {name!r} before appending to it.",
                    )
                )
            has_append_payload = any(
                bool(operation.get(field)) for field in ("properties", "nullable_keys", "user_data")
            )
            if not has_append_payload:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"{op_type} requires at least one of properties, nullable_keys, or user_data",
                        "Provide properties, nullable_keys, or user_data to append.",
                    )
                )
            _validate_property_references(
                idx=idx,
                operation=operation,
                field="properties",
                property_keys=available_property_keys,
                errors=errors,
            )
            _validate_property_references(
                idx=idx,
                operation=operation,
                field="nullable_keys",
                property_keys=available_property_keys,
                errors=errors,
            )
            schema_root = live_schema.get("schema") if isinstance(live_schema, dict) else None
            if not isinstance(schema_root, dict):
                schema_root = live_schema if isinstance(live_schema, dict) else {}
            collection_name = "vertexlabels" if op_type == "append_vertex_label" else "edgelabels"
            existing_obj = _find_schema_item(schema_root, collection_name, name) or {}
            existing_props = set(_normalize_name_list(_field_value(existing_obj, "properties") or []) or [])
            requested_props = _normalize_name_list(operation.get("properties") or []) or []
            requested_nullable = set(_normalize_name_list(operation.get("nullable_keys") or []) or [])
            declared_props = set(requested_props) | existing_props
            for key in requested_nullable:
                if key not in declared_props:
                    errors.append(
                        _validation_error(
                            idx,
                            operation,
                            f"nullable_keys references property {key} not on {kind_label} {name}",
                            "Include the property in properties or ensure it already exists on the label.",
                        )
                    )
            for key in requested_props:
                if key not in existing_props and key not in requested_nullable:
                    errors.append(
                        _validation_error(
                            idx,
                            operation,
                            f"appended property {key} on {kind_label} {name} must be included in nullable_keys",
                            "Add newly appended properties to nullable_keys when appending to an existing label.",
                        )
                    )
        elif op_type == "create_edge_label":
            if name in live_edge_labels:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"edge label already exists: {name}",
                        "Use a new edge label name or remove this create_edge_label operation.",
                    )
                )
            unsupported_fields = sorted(field for field in UNSUPPORTED_EDGE_LABEL_FIELDS if field in operation)
            if unsupported_fields:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        (f"unsupported parent/sub edge label field(s): {', '.join(unsupported_fields)}"),
                        ("Parent/sub edge labels are not supported by manage_schema; remove these fields."),
                    )
                )
            for field in ("source_label", "target_label"):
                label = operation[field]
                if label not in available_vertex_labels:
                    errors.append(
                        _validation_error(
                            idx,
                            operation,
                            f"{field} references undefined vertex label: {label}",
                            (
                                "Create the referenced vertex label first and rerun validation "
                                "after it exists in the live schema."
                            ),
                        )
                    )
            if operation.get("frequency") not in (None, ""):
                _validate_enum_field(
                    idx=idx,
                    operation=operation,
                    field="frequency",
                    allowed_values=EDGE_LABEL_FREQUENCIES,
                    errors=errors,
                    required=False,
                )
            _validate_property_references(
                idx=idx,
                operation=operation,
                field="properties",
                property_keys=available_property_keys,
                errors=errors,
            )
            _validate_property_subset_references(
                idx=idx,
                operation=operation,
                field="nullable_keys",
                property_keys=available_property_keys,
                errors=errors,
            )
            _validate_property_subset_references(
                idx=idx,
                operation=operation,
                field="sort_keys",
                property_keys=available_property_keys,
                errors=errors,
            )
        elif op_type == "create_index_label":
            if name in live_index_labels:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"index label already exists: {name}",
                        "Use a new index label name or remove this create_index_label operation.",
                    )
                )
            base_type = str(operation.get("base_type", "")).upper()
            base_label = operation["base_label"]
            if base_type == "VERTEX":
                if base_label not in available_vertex_labels:
                    errors.append(
                        _validation_error(
                            idx,
                            operation,
                            f"base_label references undefined vertex label: {base_label}",
                            (
                                "Create the referenced vertex label first and rerun validation "
                                "after it exists in the live schema."
                            ),
                        )
                    )
            elif base_type == "EDGE":
                if base_label not in available_edge_labels:
                    errors.append(
                        _validation_error(
                            idx,
                            operation,
                            f"base_label references undefined edge label: {base_label}",
                            (
                                "Create the referenced edge label first and rerun validation "
                                "after it exists in the live schema."
                            ),
                        )
                    )
            else:
                errors.append(
                    _validation_error(
                        idx,
                        operation,
                        f"unsupported base_type for index label: {base_type}",
                        "Use base_type='VERTEX' or base_type='EDGE'.",
                    )
                )
            _validate_property_references(
                idx=idx,
                operation=operation,
                field="fields",
                property_keys=available_property_keys,
                errors=errors,
            )

        if op_type == "create_property_key" and name in planned_creates["property_keys"]:
            available_property_keys.add(name)
        elif op_type == "create_vertex_label" and name in planned_creates["vertex_labels"]:
            available_vertex_labels.add(name)
        elif op_type == "create_edge_label" and name in planned_creates["edge_labels"]:
            available_edge_labels.add(name)

    return {
        "valid": not bool(errors),
        "errors": errors,
        "warnings": _validation_warnings(operations),
    }


def _schema_summary(live_schema: dict[str, Any] | None) -> dict[str, Any] | None:
    return normalized_schema_summary(live_schema, include_user_data=True)


def _schema_hash(live_schema: dict[str, Any] | None) -> str | None:
    summary = _schema_summary(live_schema)
    return compute_payload_digest(summary) if summary else None


def _schema_payload_digest(operations: list[dict[str, Any]]) -> str:
    return compute_payload_digest({"operations": deepcopy(operations)})


def _build_schema_plan_context(
    *,
    operations: list[dict[str, Any]],
    live_schema: dict[str, Any] | None,
    nonce: str | None,
) -> PlanContext:
    live_schema = current_live_schema(live_schema)
    context, _ = build_plan_context(
        tool_name="apply_schema_tool",
        mode="apply",
        payload_digest=_schema_payload_digest(operations),
        schema_hash=_schema_hash(live_schema),
        nonce=nonce,
    )
    return context


def calculate_plan_hash(operations: list[dict[str, Any]], live_schema: dict[str, Any] | None = None) -> str:
    """Compatibility wrapper backed by the unified target-bound PlanContext."""

    return compute_plan_hash(
        _build_schema_plan_context(
            operations=operations,
            live_schema=live_schema,
            nonce="compat",
        )
    )


def _plan_context_payload(plan_context: PlanContext) -> dict[str, Any]:
    return {
        "nonce": plan_context.nonce,
        "expires_at": plan_context.expires_at,
        "graph_url": plan_context.graph_url,
        "graph_name": plan_context.graph_name,
        "graphspace": plan_context.graphspace,
        "principal": plan_context.principal,
        "readonly": plan_context.readonly,
    }


def _risk_warnings(operations: list[dict[str, Any]], live_schema: dict[str, Any] | None = None) -> list[str]:
    warnings: list[str] = []
    live_schema = current_live_schema(live_schema)
    property_keys = _schema_items(live_schema, "propertykeys")
    vertex_labels = _schema_items(live_schema, "vertexlabels")
    edge_labels = _schema_items(live_schema, "edgelabels")
    index_labels = _schema_items(live_schema, "indexlabels")
    planned_creates, _ = _collect_planned_creates(operations)

    created_vertex_labels = planned_creates["vertex_labels"]
    created_edge_labels = planned_creates["edge_labels"]
    indexed_labels = {
        op.get("base_label") for op in operations if op.get("type") == "create_index_label" and op.get("base_label")
    }

    for operation in operations:
        op_type = operation.get("type")
        name = operation.get("name")
        if op_type == "create_property_key" and name in property_keys:
            warnings.append(f"property key already exists: {name}")
        elif op_type == "create_vertex_label" and name in vertex_labels:
            warnings.append(f"vertex label already exists: {name}")
        elif op_type == "create_edge_label" and name in edge_labels:
            warnings.append(f"edge label already exists: {name}")
        elif op_type == "create_index_label" and name in index_labels:
            warnings.append(f"index label already exists: {name}")

    for label in created_vertex_labels | created_edge_labels:
        if label not in indexed_labels:
            warnings.append(f"no index operation included for label: {label}")

    return warnings


def _validate_apply_scope(operations: list[dict[str, Any]]) -> list[ValidationError]:
    errors: list[ValidationError] = []
    for idx, operation in enumerate(operations):
        if not isinstance(operation, dict):
            continue
        op_type = _operation_type(operation)
        if op_type not in P0A_APPLY_OPERATION_TYPES:
            errors.append(
                _validation_error(
                    idx,
                    operation,
                    f"schema apply operation is outside P0a scope: {op_type}",
                    (
                        "P0a apply supports only create_property_key, "
                        "create_vertex_label, and create_edge_label. "
                        "Index/rebuild and destructive schema changes are out of scope."
                    ),
                )
            )
    return errors


def _mutation_summary(operations: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for operation in operations:
        op_type = operation.get("type", "unknown")
        counts[op_type] = counts.get(op_type, 0) + 1

    if not counts:
        return "No schema operations planned."

    parts = [f"{op_type}={count}" for op_type, count in sorted(counts.items())]
    return "Schema operations planned: " + ", ".join(parts)


def _safe_fetch_live_schema() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        return current_live_schema(), None
    except Exception as exc:
        return None, envelope_err(
            ErrorType.CONNECTION_FAILED,
            "Cannot read live schema from HugeGraph Server for schema validation.",
            suggestion=("Ensure HugeGraph Server is running and credentials/graphspace are correct, then retry."),
            retryable=True,
            details={"stage": "schema_fetch", "error": str(exc)},
        )


def dry_run_schema_operations(
    operations: list[dict[str, Any]],
    live_schema: dict[str, Any] | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    limit_errors = collect_write_limit_errors(
        operation_count_from_list(operations),
        operations,
    )
    if limit_errors:
        return {
            "valid": False,
            "errors": limit_errors,
            "warnings": [],
        }
    live_schema = current_live_schema(live_schema)
    validation = validate_schema_operations(operations, live_schema)
    if not validation["valid"]:
        return validation
    if len(operations) != 1:
        return {
            "valid": False,
            "errors": [
                _validation_error(
                    -1,
                    operations,
                    "a confirmable schema plan must contain exactly one create operation",
                    "Create and confirm one schema object per plan.",
                )
            ],
            "warnings": validation.get("warnings", []),
        }
    apply_scope_errors = _validate_apply_scope(operations)
    if apply_scope_errors:
        return {
            "valid": False,
            "errors": apply_scope_errors,
            "warnings": validation.get("warnings", []),
        }

    plan_context = _build_schema_plan_context(
        operations=operations,
        live_schema=live_schema,
        nonce=nonce,
    )

    return {
        "valid": True,
        "plan_hash": compute_plan_hash(plan_context),
        "plan_context": _plan_context_payload(plan_context),
        "confirmable": True,
        "mutation_summary": _mutation_summary(operations),
        "warnings": validation.get("warnings", []) + _risk_warnings(operations, live_schema),
    }


def _design_from_operations(operations: list[dict[str, Any]]) -> dict[str, Any]:
    params = operations[0] if operations else {}
    return schema_tools.design_schema(
        thought=params.get("thought", ""),
        thought_number=params.get("thought_number", 1),
        total_thoughts=params.get("total_thoughts", 4),
        next_thought_needed=params.get("next_thought_needed", True),
        is_revision=params.get("is_revision", False),
        revision_of=params.get("revision_of"),
    )


def _schema_manager():
    cfg = get_effective_config()
    return build_hugegraph_client(
        cfg,
        client_cls=PyHugeClient,
        request_timeout_seconds=cfg.write_timeout_seconds,
    ).schema()


def apply_schema_operations(
    operations: list[dict[str, Any]],
    *,
    live_schema: dict[str, Any],
    stop_on_first_error: bool = True,
) -> dict[str, Any]:
    """Apply exactly one schema create and report ambiguous outcomes explicitly."""

    if len(operations) != 1:
        raise ValueError("A schema apply plan must contain exactly one operation")

    operation = operations[0]
    op_type = _operation_type(operation)
    existing_state, existing_object = _schema_object_state(operation, live_schema)
    if op_type in {"append_vertex_label", "append_edge_label"} and existing_state == "missing":
        return ApplyReceipt(
            status=ApplyStatus.CONFLICT,
            operation=operation,
            observed_state=existing_object,
            reason="target schema label does not exist",
            reconciliation_required=False,
        ).to_dict()
    if existing_state == "identical":
        return ApplyReceipt(
            status=ApplyStatus.ALREADY_APPLIED,
            operation=operation,
            observed_state=existing_object,
            reconciliation_required=False,
        ).to_dict()
    if existing_state == "conflict":
        return ApplyReceipt(
            status=ApplyStatus.CONFLICT,
            operation=operation,
            observed_state=existing_object,
            reason="a different schema object already exists with the confirmed name",
            reconciliation_required=False,
        ).to_dict()

    failure_stage = "schema create"
    try:
        # Client/manager construction belongs to the write attempt: once a
        # confirmation has been consumed, any failure through verification
        # must yield a durable, reconcilable outcome instead of escaping and
        # leaving the plan indefinitely EXECUTING.
        manager = _schema_manager()
        _apply_one_operation(manager, operation)
        failure_stage = "post-read schema"
        observed_schema = current_live_schema()
    except Exception as exc:
        return ApplyReceipt(
            status=ApplyStatus.UNKNOWN,
            operation=operation,
            reason=f"{failure_stage} failed: {exc}",
            reconciliation_required=True,
        ).to_dict()

    observed_state, observed_object = _schema_object_state(operation, observed_schema)
    if observed_state == "conflict":
        return ApplyReceipt(
            status=ApplyStatus.CONFLICT,
            operation=operation,
            observed_state=observed_object,
            reason="post-read found a different schema object with the confirmed name",
            reconciliation_required=False,
        ).to_dict()
    if observed_state != "identical":
        return ApplyReceipt(
            status=ApplyStatus.UNKNOWN,
            operation=operation,
            observed_state=normalized_schema_summary(observed_schema, include_user_data=True),
            reason="post-read schema did not match the confirmed object",
            reconciliation_required=True,
        ).to_dict()

    receipt = ApplyReceipt(
        status=ApplyStatus.APPLIED,
        operation=operation,
        observed_state=observed_object,
        reconciliation_required=False,
    ).to_dict()
    # Preserve the existing public success fields for one compatibility cycle;
    # their status is sourced exclusively from the canonical receipt.
    receipt.update(
        {
            "valid": True,
            "applied_operations": operations,
            "operation_results": [
                {
                    "operation_index": 0,
                    "operation": operation,
                    "status": receipt["status"],
                }
            ],
            "mutation_summary": _mutation_summary(operations),
            "schema_summary": normalized_schema_summary(observed_schema, include_user_data=True),
        }
    )
    return receipt


def _apply_one_operation(manager, operation: dict[str, Any]) -> None:
    op_type = _operation_type(operation)
    field_specs = field_specs_for_operation(op_type)
    apply_fields = apply_fields_for_operation(op_type)
    if not field_specs or any(field not in apply_fields for field in operation):
        raise ValueError(f"Unsupported or non-forwardable schema field(s) for {op_type}")
    if op_type == "create_property_key":
        builder = manager.property_key(operation["name"])
        _apply_property_key_options(builder, operation)
        builder.create()
        return
    if op_type == "create_vertex_label":
        builder = manager.vertex_label(operation["name"])
        _apply_vertex_label_options(builder, operation)
        builder.create()
        return
    if op_type == "create_edge_label":
        builder = manager.edge_label(operation["name"])
        _apply_edge_label_options(builder, operation)
        builder.create()
        return
    if op_type == "append_vertex_label":
        builder = manager.vertex_label(operation["name"])
        _apply_append_label_options(builder, op_type, operation)
        builder.append()
        return
    if op_type == "append_edge_label":
        builder = manager.edge_label(operation["name"])
        _apply_append_label_options(builder, op_type, operation)
        builder.append()
        return
    raise ValueError(f"Unsupported P0a schema apply operation: {op_type}")


def _apply_append_label_options(builder, op_type: str, operation: dict[str, Any]) -> None:
    properties = _normalize_name_list(operation.get("properties")) or []
    if properties:
        builder.properties(*properties)
    nullable_keys = _normalize_name_list(operation.get("nullable_keys")) or []
    if nullable_keys:
        builder.nullable_keys(*nullable_keys)
    _forward_parameter_fields(builder, op_type, operation)


def _apply_property_key_options(builder, operation: dict[str, Any]) -> None:
    data_type = str(operation.get("data_type") or "TEXT").upper()
    method_name = PROPERTY_KEY_DATA_TYPE_METHODS.get(data_type)
    if method_name is None:
        raise ValueError(f"Unsupported property key data_type: {data_type}")
    getattr(builder, method_name)()

    cardinality = str(operation.get("cardinality") or "SINGLE").upper()
    method_name = PROPERTY_KEY_CARDINALITY_METHODS.get(cardinality)
    if method_name is None:
        raise ValueError(f"Unsupported property key cardinality: {cardinality}")
    getattr(builder, method_name)()

    aggregate_type = operation.get("aggregate_type")
    if aggregate_type:
        normalized = str(aggregate_type).upper()
        if normalized in PROPERTY_KEY_DIRECT_AGGREGATE_TYPES:
            _set_builder_parameter(
                builder,
                "create_property_key",
                "aggregate_type",
                normalized,
            )
        else:
            method_name = PROPERTY_KEY_AGGREGATE_METHODS.get(normalized)
            if method_name is None:
                raise ValueError(f"Unsupported property key aggregate_type: {aggregate_type}")
            getattr(builder, method_name)()

    _forward_parameter_fields(
        builder,
        "create_property_key",
        operation,
        exclude=frozenset({"aggregate_type"}),
    )


def _set_builder_parameter(
    builder: Any,
    op_type: str,
    field: str,
    value: Any,
) -> None:
    """Forward a table-approved field without silently dropping it."""

    if field not in SUPPORTED_FIELDS.get(op_type, frozenset()):
        raise ValueError(f"Unsupported {op_type} field: {field}")
    setter = getattr(builder, "add_parameter", None)
    if not callable(setter):
        raise TypeError(f"Schema builder cannot forward supported {op_type} field: {field}")
    setter(field, value)


def _forward_parameter_fields(
    builder: Any,
    op_type: str,
    operation: dict[str, Any],
    *,
    exclude: frozenset[str] = frozenset(),
) -> None:
    """Forward every table-declared parameter field present in an operation."""

    for field, spec in field_specs_for_operation(op_type).items():
        if field in operation and field not in exclude and spec.apply_mode == "parameter":
            _set_builder_parameter(builder, op_type, field, operation[field])


def _apply_vertex_label_options(builder, operation: dict[str, Any]) -> None:
    id_strategy = str(operation.get("id_strategy") or "PRIMARY_KEY").upper()
    method_name = VERTEX_LABEL_ID_STRATEGY_METHODS.get(id_strategy)
    if method_name is None:
        raise ValueError(f"Unsupported vertex label id_strategy: {id_strategy}")
    getattr(builder, method_name)()

    if operation.get("properties") is not None:
        builder.properties(*operation["properties"])
    if operation.get("primary_keys") is not None:
        builder.primary_keys(*operation["primary_keys"])
    if operation.get("nullable_keys") is not None:
        builder.nullable_keys(*operation["nullable_keys"])
    if "enable_label_index" in operation:
        method = getattr(builder, "enable_label_index", None)
        if not callable(method):
            raise ValueError("Schema builder cannot forward supported create_vertex_label field: enable_label_index")
        method(operation["enable_label_index"])
    _forward_parameter_fields(builder, "create_vertex_label", operation)


def _apply_edge_label_options(builder, operation: dict[str, Any]) -> None:
    builder.link(operation["source_label"], operation["target_label"])
    if operation.get("properties") is not None:
        builder.properties(*operation["properties"])
    if operation.get("nullable_keys") is not None:
        builder.nullable_keys(*operation["nullable_keys"])
    if operation.get("sort_keys") is not None:
        builder.sort_keys(*operation["sort_keys"])

    frequency = operation.get("frequency")
    if frequency:
        normalized = str(frequency).upper()
        method_name = EDGE_LABEL_FREQUENCY_METHODS.get(normalized)
        if method_name is None:
            raise ValueError(f"Unsupported edge label frequency: {frequency}")
        getattr(builder, method_name)()
    if "enable_label_index" in operation:
        method = getattr(builder, "enable_label_index", None)
        if not callable(method):
            raise ValueError("Schema builder cannot forward supported create_edge_label field: enable_label_index")
        method(operation["enable_label_index"])
    _forward_parameter_fields(builder, "create_edge_label", operation)


def _operation_observed(
    operation: dict[str, Any],
    live_schema: dict[str, Any] | None,
) -> bool:
    state, _ = _schema_object_state(operation, live_schema)
    return state == "identical"


def _schema_object_state(
    operation: dict[str, Any],
    live_schema: dict[str, Any] | None,
) -> tuple[str, dict[str, Any] | None]:
    """Classify a schema object's name-bound state for create/reconcile."""

    schema = (live_schema or {}).get("schema") if isinstance(live_schema, dict) else None
    if not isinstance(schema, dict):
        schema = live_schema if isinstance(live_schema, dict) else {}
    collection = schema_collection_for_operation(_operation_type(operation))
    if collection is None:
        return "missing", None

    name_spec = field_specs_for_operation(_operation_type(operation)).get("name")
    observed = _find_schema_item(
        schema,
        collection,
        operation.get("name"),
        name_aliases=name_spec.aliases if name_spec else ("name",),
    )
    if observed is None:
        return "missing", None
    op_type = _operation_type(operation)
    if op_type in {"append_vertex_label", "append_edge_label"}:
        if _append_fields_match(operation, observed):
            return "identical", observed
        return "pending", observed
    if _operation_fields_match(operation, observed):
        return "identical", observed
    return "conflict", observed


def _append_fields_match(operation: dict[str, Any], observed: dict[str, Any]) -> bool:
    op_type = _operation_type(operation)
    if op_type not in SUPPORTED_FIELDS or any(field not in SUPPORTED_FIELDS[op_type] for field in operation):
        return False
    req_props = set(_normalize_name_list(operation.get("properties")) or [])
    obs_props = set(_normalize_name_list(_field_value(observed, "properties") or []) or [])
    if not req_props.issubset(obs_props):
        return False
    req_nullable = set(_normalize_name_list(operation.get("nullable_keys")) or [])
    obs_nullable = set(_normalize_name_list(_field_value(observed, "nullable_keys", "nullableKeys") or []) or [])
    if not req_nullable.issubset(obs_nullable):
        return False
    req_user_data = operation.get("user_data")
    if isinstance(req_user_data, dict) and req_user_data:
        obs_user_data = _field_value(observed, "user_data", "userData", "userdata")
        if not isinstance(obs_user_data, dict):
            return False
        for key, value in req_user_data.items():
            if key not in obs_user_data or not _json_values_equal(obs_user_data[key], value):
                return False
    return True


def _json_values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_values_equal(a, b) for a, b in zip(left, right, strict=False))
    return left == right


def _find_schema_item(
    schema: dict[str, Any],
    collection: str,
    name: Any,
    *,
    name_aliases: tuple[str, ...] = ("name",),
) -> dict[str, Any] | None:
    if not isinstance(name, str):
        return None
    collection_aliases = {
        "propertykeys": ("propertykeys", "property_keys", "propertyKeys"),
        "vertexlabels": ("vertexlabels", "vertex_labels", "vertexLabels"),
        "edgelabels": ("edgelabels", "edge_labels", "edgeLabels"),
        "indexlabels": ("indexlabels", "index_labels", "indexLabels"),
    }
    items = _field_value(schema, *collection_aliases.get(collection, (collection,)))
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and _field_value(item, *name_aliases) == name:
            return item
    return None


def _field_value(item: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in item:
            return item[name]
    return None


def _canonical_enum_value(field: str, value: str) -> str:
    if field == "data_type":
        return PROPERTY_KEY_DATA_TYPE_CANONICAL.get(value, value)
    return value


def _normalize_enum_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.upper()


def _normalize_name_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    names: list[str] = []
    for item in value:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        else:
            return None
    return names


def _list_field_matches(
    observed: dict[str, Any],
    operation: dict[str, Any],
    field: str,
    aliases: tuple[str, ...] | None = None,
) -> bool:
    if field not in operation:
        return True
    observed_values = _normalize_name_list(
        _field_value(observed, *(aliases or (field, _camel_case_schema_field(field))))
    )
    if observed_values is None:
        return False
    expected_raw = operation[field]
    expected_values = [] if expected_raw is None else _normalize_name_list(expected_raw)
    if expected_values is None:
        return False
    if field in {"properties", "nullable_keys"}:
        return len(observed_values) == len(expected_values) and set(observed_values) == set(expected_values)
    return observed_values == expected_values


def _enum_field_matches(
    observed: dict[str, Any],
    operation: dict[str, Any],
    field: str,
    *,
    default: str | None = None,
    aliases: tuple[str, ...] | None = None,
) -> bool:
    expected = operation.get(field, default)
    if expected is None:
        return True
    observed_value = _normalize_enum_value(
        _field_value(observed, *(aliases or (field, _camel_case_schema_field(field))))
    )
    if observed_value is None:
        return False
    return _canonical_enum_value(field, observed_value) == _canonical_enum_value(field, str(expected).upper())


def _string_field_matches(
    observed: dict[str, Any],
    operation: dict[str, Any],
    field: str,
    aliases: tuple[str, ...] | None = None,
) -> bool:
    if field not in operation:
        return True
    return _field_value(observed, *(aliases or (field, _camel_case_schema_field(field)))) == operation[field]


def _mapping_field_matches(
    observed: dict[str, Any],
    operation: dict[str, Any],
    field: str,
    aliases: tuple[str, ...] | None = None,
) -> bool:
    if field not in operation:
        return True
    expected = operation[field]
    actual = _field_value(observed, *(aliases or (field, _camel_case_schema_field(field), "userdata")))
    # HugeGraph may omit an empty optional user_data object in its response.
    if actual is None and expected == {}:
        return True
    if not isinstance(actual, dict) or not isinstance(expected, dict):
        return False
    # HugeGraph adds reserved ``~...`` metadata (for example
    # ``~create_time``).  Compare only caller-controlled user data so a
    # successful create is not reported as a partial apply.
    return user_data_without_server_metadata(actual) == expected


def _scalar_field_matches(
    observed: dict[str, Any],
    operation: dict[str, Any],
    field: str,
    aliases: tuple[str, ...] | None = None,
) -> bool:
    if field not in operation:
        return True
    return _field_value(observed, *(aliases or (field, _camel_case_schema_field(field)))) == operation[field]


def _camel_case_schema_field(field: str) -> str:
    parts = field.split("_")
    return parts[0] + "".join(part.title() for part in parts[1:])


def _supported_field_matches(
    op_type: str,
    field: str,
    operation: dict[str, Any],
    observed: dict[str, Any],
) -> bool:
    spec = field_specs_for_operation(op_type).get(field)
    if spec is None:
        return False

    aliases = spec.aliases
    if spec.kind == "enum":
        default = None
        default = spec.default
        return _enum_field_matches(observed, operation, field, default=default, aliases=aliases)
    if spec.kind == "list":
        return _list_field_matches(observed, operation, field, aliases)
    if spec.kind == "mapping":
        return _mapping_field_matches(observed, operation, field, aliases)
    if spec.kind == "boolean":
        return _scalar_field_matches(observed, operation, field, aliases)
    if spec.kind == "scalar":
        return _string_field_matches(observed, operation, field, aliases)
    # ``type``/``name`` are handled by operation lookup.
    return field in {"type", "name"}


def _operation_fields_match(operation: dict[str, Any], observed: dict[str, Any]) -> bool:
    op_type = _operation_type(operation)
    if op_type not in SUPPORTED_FIELDS:
        return False

    # Keep post-read verification closed even when a caller bypasses the
    # normal validate/dry-run path. An unrecognized field must never disappear
    # from the comparison and turn a partial apply into a reported success.
    if any(field not in SUPPORTED_FIELDS[op_type] for field in operation):
        return False

    fields = {
        field for field in field_specs_for_operation(op_type) if field in operation and field not in {"type", "name"}
    }
    # These options have always had an apply-time default. Keep checking the
    # effective value even when the caller omitted the optional field.
    for field, spec in field_specs_for_operation(op_type).items():
        if field not in {"type", "name"} and field not in operation and spec.default is not None:
            fields.add(field)

    return all(_supported_field_matches(op_type, field, operation, observed) for field in fields)


def manage_schema(
    mode: str,
    operations: list[dict[str, Any]] | None = None,
    confirm: bool = False,
    plan_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
) -> dict[str, Any]:
    """统一 schema 管理入口。

    - design: 获取分步 schema 设计引导
    - validate: 基于 live schema 校验操作合法性
    - dry_run: 校验 + 生成 target-bound plan_hash + 风险警告
    - apply: P0a create_property_key/create_vertex_label/create_edge_label

    Args:
        mode: 操作模式 ("design" / "validate" / "dry_run" / "apply")
        operations: schema 操作列表
        confirm: apply requires True after dry_run
        plan_hash: dry_run returned plan_hash
        nonce: dry_run returned plan_context.nonce
        expires_at: dry_run returned plan_context.expires_at
    """
    operations = operations or []

    if mode in {"dry_run", "apply"}:
        limit_error = write_limit_envelope(
            operation_count_from_list(operations),
            operations,
        )
        if limit_error is not None:
            return limit_error

    if mode == "design":
        return envelope_ok(_design_from_operations(operations))

    if mode == "validate":
        live_schema, error = _safe_fetch_live_schema()
        if error:
            return error
        return envelope_ok(validate_schema_operations(operations, live_schema))

    if mode == "dry_run":
        live_schema, error = _safe_fetch_live_schema()
        if error:
            return error
        result = dry_run_schema_operations(operations, live_schema, nonce=nonce)
        if result.get("valid") and not get_effective_config().is_readonly():
            plan_context = _build_schema_plan_context(
                operations=operations,
                live_schema=live_schema,
                nonce=result["plan_context"]["nonce"],
            )
            plan_context = replace(
                plan_context,
                expires_at=int(result["plan_context"]["expires_at"]),
            )
            try:
                canonical_plan = compile_schema_write_plan(
                    operations[0],
                    plan_context=plan_context,
                    live_schema=live_schema,
                )
                plan_store_from_config().save_plan(
                    canonical_plan,
                    legacy_nonce_digest=nonce_digest(plan_context.nonce),
                    legacy_plan_hash=result["plan_hash"],
                    legacy_expires_at=int(plan_context.expires_at),
                )
            except LegacyNonceConflictError:
                return plan_hash_error(
                    error_type=ErrorType.PLAN_HASH_MISMATCH,
                    details={"reason": "The nonce is already bound to another issued plan."},
                    mismatch_message="The confirmation nonce conflicts with another plan.",
                    suggestion="Run mode='dry_run' again without supplying a nonce.",
                )
            except Exception as exc:
                return envelope_err(
                    ErrorType.SERVER_ERROR,
                    "The schema create plan could not be persisted safely.",
                    retryable=False,
                    details={"reason": type(exc).__name__},
                )
            result["plan_id"] = canonical_plan.plan_id
            result["status"] = canonical_plan.status.value
            result["expires_at"] = canonical_plan.expires_at
        if result.get("valid") and get_effective_config().is_readonly():
            result["confirmable"] = False
            result["readonly_preview_only"] = True
            return envelope_ok(
                result,
                warnings=[
                    *result.get("warnings", []),
                    (
                        "This dry-run was generated while HUGEGRAPH_MCP_READONLY=true. "
                        "Set HUGEGRAPH_MCP_READONLY=false and rerun dry_run before confirming writes."
                    ),
                ],
                next_actions=["Set HUGEGRAPH_MCP_READONLY=false and rerun dry_run before confirm."],
            )
        return envelope_ok(
            result,
            warnings=list(result.get("warnings", []))
            + (
                [
                    (
                        "LEGACY_CONFIRMATION_DEPRECATED: use plan_id with confirm_write_tool; "
                        "plan_hash, nonce, and expires_at will be removed after one release."
                    )
                ]
                if result.get("valid") and result.get("plan_id")
                else []
            ),
            next_actions=["Review schema preview, then call confirm_write_tool with plan_id."]
            if result.get("valid")
            else ["Fix validation errors and rerun apply_schema_tool(mode='dry_run')."],
        )

    if mode == "apply":
        if not confirm:
            live_schema, error = _safe_fetch_live_schema()
            if error:
                return error
            dry_run_result = dry_run_schema_operations(operations, live_schema, nonce=nonce)
            if not dry_run_result.get("valid"):
                return envelope_err(
                    ErrorType.SCHEMA_MISMATCH,
                    "Schema operations are not valid for P0a apply.",
                    details={"errors": dry_run_result.get("errors", [])},
                    warnings=dry_run_result.get("warnings", []),
                    next_actions=["Fix validation errors and rerun apply_schema_tool(mode='dry_run')."],
                )
            violation = guard(Capability.SCHEMA_WRITE)
            if violation is not None:
                return violation
            return confirm_required_error(
                message="Schema apply requires confirm=True after dry_run.",
                suggestion=(
                    "Run mode='dry_run', review the plan, then pass confirm=True with plan_hash, nonce, and expires_at."
                ),
            )

        violation = guard(Capability.SCHEMA_WRITE)
        if violation is not None:
            return violation

        record, store, locator_err = resolve_legacy_plan_for_confirm(
            plan_hash=plan_hash,
            nonce=nonce,
            expires_at=expires_at,
            expected_tool_names={"apply_schema_tool"},
            mismatch_message="Provided plan_hash does not match the current schema apply plan.",
            expired_message="Schema apply plan has expired.",
            suggestion="Run mode='dry_run' again and use the returned plan_hash.",
        )
        if locator_err is not None:
            return locator_err
        assert record is not None and store is not None

        plan_id = str(record["plan_id"])
        canonical_plan = store.get_plan(plan_id)
        if canonical_plan is None or not canonical_plan.operations:
            return plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={
                    "plan_id": plan_id,
                    "reason": "No executable canonical schema plan matches this confirmation.",
                },
                mismatch_message="Provided plan_hash does not match the current schema apply plan.",
                suggestion="Run mode='dry_run' again and use the returned plan_hash.",
            )

        live_schema, error = _safe_fetch_live_schema()
        if error:
            return error

        valid, error_type, details = verify_plan_hash(
            submitted_hash=plan_hash or "",
            tool_name="apply_schema_tool",
            mode="apply",
            payload_digest=_schema_payload_digest(operations),
            schema_hash=_schema_hash(live_schema),
            nonce=nonce,
            expires_at=expires_at,
        )
        if not valid:
            return plan_hash_error(
                error_type=error_type,
                details=details or {},
                mismatch_message="Provided plan_hash does not match the current schema apply plan.",
                expired_message="Schema apply plan has expired.",
                suggestion="Run mode='dry_run' again and use the returned plan_hash.",
            )

        from hugegraph_mcp.write_executor import confirm_write

        exec_result = confirm_write(plan_id, reject_if_already_claimed=True)
        return _map_schema_executor_result(exec_result, canonical_plan)

    return envelope_err(
        ErrorType.VALIDATION_ERROR,
        f"Unsupported manage_schema mode: {mode}",
        suggestion="Use one of: design, validate, dry_run, apply.",
    )


def _map_schema_executor_result(exec_result: dict[str, Any], canonical_plan: Any) -> dict[str, Any]:
    """Translate canonical WriteExecutor.confirm() output to legacy manage_schema shape."""
    plan_id = canonical_plan.plan_id
    persisted_op = dict(canonical_plan.operations[0].to_dict()["target"]["operation"])

    if exec_result.get("ok") is True:
        data = exec_result.get("data") or {}
        op_records = data.get("operations") or []
        op_receipt = (op_records[0].get("receipt") or {}) if op_records else {}
        status_value = str(data.get("status") or PlanStatus.APPLIED.value)
        payload = {
            "plan_id": plan_id,
            "status": status_value,
            "valid": True,
            "operation": persisted_op,
            "observed_state": op_receipt.get("observed_state"),
            "reconciliation_required": False,
            "applied_operations": [persisted_op],
            "operation_results": [
                {
                    "operation_index": 0,
                    "operation": persisted_op,
                    "status": status_value,
                }
            ],
            "operations": op_records,
            "mutation_summary": _mutation_summary([persisted_op]),
        }
        return envelope_ok(
            payload,
            warnings=[
                (
                    "LEGACY_CONFIRMATION_DEPRECATED: use plan_id with confirm_write_tool; "
                    "plan_hash, nonce, and expires_at will be removed after one release."
                )
            ],
            next_actions=["Call inspect_schema_tool to verify the applied schema."],
        )

    err = exec_result.get("error") or {}
    err_type = str(err.get("type") or ErrorType.WRITE_OUTCOME_UNKNOWN.value)
    exec_details = err.get("details") if isinstance(err.get("details"), dict) else {}
    op_records = exec_details.get("operations") or []
    op_receipt = (op_records[0].get("receipt") or {}) if op_records else {}

    if op_receipt.get("reason_code") == "READONLY_VIOLATION":
        return envelope_err(
            ErrorType.READONLY_VIOLATION,
            "Schema writes are disabled in readonly mode.",
            retryable=False,
            details={**exec_details, "plan_id": plan_id},
        )

    if err_type == ErrorType.WRITE_OUTCOME_UNKNOWN.value:
        details = {
            **exec_details,
            "plan_id": plan_id,
            "status": PlanStatus.UNKNOWN.value,
            "operation": persisted_op,
            "observed_state": op_receipt.get("observed_state"),
            "reason": op_receipt.get("reason") or op_receipt.get("reason_code"),
            "reconciliation_required": True,
        }
        return envelope_err(
            ErrorType.WRITE_OUTCOME_UNKNOWN,
            "The schema create may have committed; reconcile before retrying.",
            suggestion=(
                f"Inspect the schema and call reconcile_write_tool(plan_id={plan_id!r}) before issuing another write."
            ),
            retryable=False,
            details=details,
            next_actions=[f"Call reconcile_write_tool(plan_id={plan_id!r}) and inspect_schema_tool."],
        )

    if err_type == ErrorType.WRITE_CONFLICT.value:
        details = {
            **exec_details,
            "plan_id": plan_id,
            "status": exec_details.get("status") or PlanStatus.CONFLICT.value,
            "operation": persisted_op,
            "observed_state": op_receipt.get("observed_state"),
            "reason": op_receipt.get("reason") or op_receipt.get("reason_code") or err.get("message"),
            "reconciliation_required": False,
        }
        return envelope_err(
            ErrorType.WRITE_CONFLICT,
            "A different schema object exists with the confirmed name.",
            retryable=False,
            details=details,
        )

    return envelope_err(
        err_type,
        str(err.get("message") or "The confirmed schema write plan did not complete."),
        suggestion=err.get("suggestion"),
        retryable=bool(err.get("retryable", False)),
        details={**exec_details, "plan_id": plan_id},
    )
