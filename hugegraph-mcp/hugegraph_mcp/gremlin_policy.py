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

"""GremlinPolicy — unified Gremlin safety policy for the MCP server.

The conservative classifier, lexer, numeric parser and cost advisory live in
the shared ``pyhugegraph.utils.gremlin_policy`` module; this module keeps the
MCP-specific decision wording and environment threshold.
"""

from __future__ import annotations

import os

from pyhugegraph.utils.gremlin_policy import (
    DEFAULT_MAX_REPEAT_TIMES,
    GremlinClassification,
    GremlinDecision,
    classify_gremlin_read_safety,
    is_safe_gremlin_read,
)
from pyhugegraph.utils.gremlin_policy import (
    GremlinPolicy as _SharedGremlinPolicy,
)
from pyhugegraph.utils.gremlin_policy import (
    gremlin_cost_warnings as _gremlin_cost_warnings,
)

GremlinSafety = GremlinClassification  # Compatibility alias.
_MAX_REPEAT_TIMES = DEFAULT_MAX_REPEAT_TIMES
_MCP_UNSAFE_SUGGESTION = "Use execute_gremlin_write for write operations when write access is enabled."

__all__ = [
    "GremlinClassification",
    "GremlinDecision",
    "GremlinPolicy",
    "GremlinSafety",
    "check_gremlin_read",
    "classify_gremlin_read_safety",
    "gremlin_cost_warnings",
    "is_safe_gremlin_read",
]


class GremlinPolicy(_SharedGremlinPolicy):
    """Unified Gremlin safety policy for MCP read execution paths."""

    def __init__(self):
        super().__init__(unsafe_suggestion=_MCP_UNSAFE_SUGGESTION)


_policy = GremlinPolicy()


def check_gremlin_read(gremlin_query: str) -> GremlinDecision:
    """Check a Gremlin query with the MCP module-level default policy."""
    return _policy.check_read(gremlin_query)


def _parse_repeat_threshold() -> int:
    value = os.getenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES")
    if value is None or value.strip() == "":
        return _MAX_REPEAT_TIMES
    try:
        parsed = int(value)
    except ValueError:
        return _MAX_REPEAT_TIMES
    if parsed <= 0:
        return _MAX_REPEAT_TIMES
    return parsed


def gremlin_cost_warnings(gremlin_query: str) -> list[str]:
    """Return lightweight cost warnings using the MCP repeat-depth threshold."""
    return _gremlin_cost_warnings(gremlin_query, max_repeat_times=_parse_repeat_threshold())
