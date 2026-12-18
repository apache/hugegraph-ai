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

"""Encode values as safe Gremlin literals for string-built traversals."""

import math
from typing import Any


def gremlin_literal(value: Any) -> str:
    """Encode a vertex ID or keyword as a safe Gremlin literal.

    Several recall and fallback queries are built by string formatting, so
    values read from the graph or extracted by an LLM must not be able to
    close the literal and inject Groovy statements.  Single-quoted Gremlin
    strings do not interpolate, so escaping backslash/quote/line breaks is
    sufficient.
    """

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "Double.NaN"
        return "Double.POSITIVE_INFINITY" if value > 0 else "Double.NEGATIVE_INFINITY"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("\r", "\\r").replace("\n", "\\n")
        return f"'{escaped}'"
    raise ValueError(f"Unsupported Gremlin literal type: {type(value).__name__}")


def gremlin_literal_list(values: Any) -> str:
    if not isinstance(values, (list, tuple)):
        raise ValueError("Gremlin list values must be a list or tuple")
    return "[" + ",".join(gremlin_literal(value) for value in values) + "]"
