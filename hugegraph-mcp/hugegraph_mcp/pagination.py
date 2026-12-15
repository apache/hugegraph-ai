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

"""Byte-budgeted page packing for MCP read responses."""

from __future__ import annotations

import json
from typing import Any

from hugegraph_mcp.cursor_store import CURSOR_ID_LENGTH


class ItemTooLargeError(ValueError):
    """Raised when a single item cannot fit within the response byte budget."""


def serialized_utf8_bytes(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def pack_page(
    response: dict[str, Any],
    items: list[Any],
    *,
    item_key: str,
    max_items: int,
    max_bytes: int,
    backend_more: bool = False,
) -> list[Any]:
    """Fill the response before committing a cursor and return the remaining items."""
    data = response["data"]
    # The public tool wrapper adds a float duration after the cursor has been committed.
    meta = {**response["meta"], "duration_ms": 1.7976931348623157e308}
    measured = {**response, "meta": meta}
    limit = min(len(items), max_items)
    exhausted = data.get("capture_exhausted")

    def set_metadata(count: int) -> None:
        more = backend_more or count < len(items)
        truncated = count < limit
        data.update(
            count=count, has_more=more, next_cursor="x" * CURSOR_ID_LENGTH if more else None, truncated=truncated
        )
        if "truncation_reason" in data:
            data["truncation_reason"] = "max_bytes_exceeded" if truncated else None
        if exhausted is not None:
            data["capture_exhausted"] = exhausted and not more

    # First try the requested page, including the cheaper no-cursor final page.
    data[item_key] = items[:limit]
    set_metadata(limit)
    if serialized_utf8_bytes(measured) <= max_bytes:
        return items[limit:]

    # Any smaller page will have a continuation and a truncation marker.
    data[item_key] = []
    set_metadata(max(0, limit - 1))
    remaining = max_bytes - serialized_utf8_bytes(measured)
    packed = data[item_key]
    for item in items[: max(0, limit - 1)]:
        cost = serialized_utf8_bytes(item) + int(bool(packed))
        if cost > remaining:
            break
        packed.append(item)
        remaining -= cost
    if not packed:
        raise ItemTooLargeError(f"Result and page metadata exceed response budget ({max_bytes} bytes).")
    set_metadata(len(packed))
    return items[len(packed) :]
