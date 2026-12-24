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

"""Read-only Gremlin policy used by HugeGraph-AI execution paths.

The conservative classifier and structured decision live in the shared
``pyhugegraph.utils.gremlin_policy`` module that both HugeGraph-AI and the MCP
server depend on.  This module keeps the HugeGraph-AI import path stable.
"""

from pyhugegraph.utils.gremlin_policy import (
    GremlinClassification,
    GremlinDecision,
    GremlinPolicy,
    check_gremlin_read,
    classify_gremlin_read_safety,
)

__all__ = [
    "GremlinClassification",
    "GremlinDecision",
    "GremlinPolicy",
    "check_gremlin_read",
    "classify_gremlin_read_safety",
]
