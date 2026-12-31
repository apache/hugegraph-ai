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

"""Live JSON views of the server's configured graph."""

import json
from io import StringIO
from typing import Any
from urllib.parse import quote

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError
from fastmcp.resources.security import DEFAULT_RESOURCE_SECURITY

from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.tools.inspect_schema import (
    FILTER_KINDS,
    build_summary,
    definition_name,
    read_schema,
    schema_counts,
    schema_definition,
)
from hugegraph_mcp.tools.schema_utils import edge_schema_endpoint_label, schema_entries

SCHEMA_URI = "hugegraph://current/schema"
SUMMARY_URI = "hugegraph://current/summary"
CATALOG_URI = SCHEMA_URI + "/{kind}/page/{offset}"
DEFINITION_URI = SCHEMA_URI + "/{kind}/name/{name}"
FIRST_PAGE = CATALOG_URI.format(kind="vertex_label", offset=0)
PAGE_SIZE = 20


class _ResourceSizeError(ResourceError):
    """The requested view needs fewer entries."""


def _encode(payload: dict[str, Any], limit: int) -> str:
    # Bound the serialized output while encoding. The backend schema is already in memory.
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    remaining = limit
    with StringIO() as output:
        try:
            for part in encoder.iterencode(payload):
                remaining -= len(part.encode("utf-8"))
                if remaining < 0:
                    raise _ResourceSizeError("Resource exceeds the configured byte limit.")
                output.write(part)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ResourceError("Cannot encode the configured graph schema as JSON.") from exc
        return output.getvalue()


def _load(cfg: MCPConfig) -> dict[str, Any]:
    try:
        raw, _ = read_schema(cfg, include_relations=False)
        if raw is None:
            raise ValueError("Empty schema response")
        return raw
    except Exception as exc:
        raise ResourceError(
            "Cannot read the configured graph schema. Check graph availability and permissions."
        ) from exc


def _identity(cfg: MCPConfig) -> dict[str, Any]:
    return {"graph": cfg.graph, "graphspace": cfg.graphspace}


def _snapshot(*, counts_only: bool) -> str:
    cfg = MCPConfig.from_env()
    raw = _load(cfg)
    counts = schema_counts(raw)
    if counts_only:
        return _encode({**_identity(cfg), "counts": counts}, cfg.max_result_bytes)
    kind = next(
        (kind for kind in ("vertex_label", "edge_label", "property_key", "index_label") if counts[f"{kind}_count"]),
        None,
    )
    fallback = CATALOG_URI.format(kind=kind, offset=0) if kind else SUMMARY_URI
    if sum(counts.values()) > cfg.max_result_items:
        raise ResourceError(f"Schema exceeds the item limit. Start at {fallback}.")
    try:
        schema = build_summary(raw, include_index_labels=True)
        return _encode({**_identity(cfg), "schema": schema}, cfg.max_result_bytes)
    except _ResourceSizeError as exc:
        raise ResourceError(f"Schema exceeds the byte limit. Start at {fallback}.") from exc


def _validate_kind(kind: str) -> None:
    if kind not in FILTER_KINDS:
        raise ResourceError(f"Choose a schema kind from {', '.join(sorted(FILTER_KINDS))}.")


def _catalog(kind: str, offset: str) -> str:
    _validate_kind(kind)
    if not offset.isascii() or not offset.isdecimal() or len(offset) > 10:
        raise ResourceError("Use a non-negative offset starting at 0.")
    start = int(offset)
    cfg = MCPConfig.from_env()
    entries = schema_entries(_load(cfg), kind)
    if start and start >= len(entries):
        raise ResourceError(f"Offset outside the current schema. Restart at {CATALOG_URI.format(kind=kind, offset=0)}.")

    ordered = sorted(entries, key=definition_name)
    items = []
    for entry in ordered[start : start + min(PAGE_SIZE, cfg.max_result_items)]:
        name = definition_name(entry)
        # URL parsers normalize dot segments. FastMCP also rejects path-like parameters.
        uri = None
        if name not in {".", ".."} and DEFAULT_RESOURCE_SECURITY.validate({"name": name}) is None:
            uri = DEFINITION_URI.format(kind=kind, name=quote(name, safe=""))
        item = {"name": name, "uri": uri}
        if kind == "edge_label" and not isinstance(entry, str):
            for endpoint in ("source", "target"):
                item[endpoint + "_label"] = edge_schema_endpoint_label(entry, endpoint)
        items.append(item)

    while True:
        end = start + len(items)
        next_uri = CATALOG_URI.format(kind=kind, offset=end) if end < len(entries) else None
        payload = {**_identity(cfg), "kind": kind, "total": len(entries), "items": items, "next_uri": next_uri}
        try:
            return _encode(payload, cfg.max_result_bytes)
        except _ResourceSizeError:
            if len(items) <= 1:
                raise
            items = items[: len(items) // 2]


def _definition(kind: str, name: str) -> str:
    _validate_kind(kind)
    cfg = MCPConfig.from_env()
    definition = schema_definition(_load(cfg), kind, name)
    if definition is None:
        raise ResourceError(f"Unknown {kind}. Browse {CATALOG_URI.format(kind=kind, offset=0)}.")
    return _encode({**_identity(cfg), "kind": kind, "definition": definition}, cfg.max_result_bytes)


def register_resources(app: FastMCP) -> None:
    @app.resource(SCHEMA_URI, name="hugegraph_schema", mime_type="application/json")
    def schema_resource() -> str:
        """Read property keys, vertex and edge labels, and indexes for the configured graph."""
        return _snapshot(counts_only=False)

    @app.resource(SUMMARY_URI, name="hugegraph_summary", mime_type="application/json")
    def summary_resource() -> str:
        """Read the graph name, graphspace and schema object counts without scanning vertices or edges."""
        return _snapshot(counts_only=True)

    @app.resource(CATALOG_URI, name="hugegraph_catalog", mime_type="application/json")
    def catalog(kind: str, offset: str) -> str:
        """List vertex_label, edge_label, property_key or index_label names, starting at offset 0.

        For relationship directions, read edge_label/page/0 for source and target labels.
        Follow next_uri for more. If an item's uri is null, use inspect_schema_tool with filter_kind and filter_name.
        """
        return _catalog(kind, offset)

    @app.resource(DEFINITION_URI, name="hugegraph_definition", mime_type="application/json")
    def definition(kind: str, name: str) -> str:
        """Read one definition directly by kind and name, including properties and ID strategy for vertex_label."""
        return _definition(kind, name)
