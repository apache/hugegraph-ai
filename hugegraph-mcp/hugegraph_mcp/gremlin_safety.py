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

"""Compatibility wrapper for the Gremlin read-only classifier.

The implementation lives in ``pyhugegraph.utils.gremlin_policy`` and is
re-exported through ``hugegraph_mcp.gremlin_policy``.  New code should use
``gremlin_policy.check_gremlin_read()`` or ``GremlinPolicy.check_read()``.
"""

# Compatibility imports: re-export the public API from gremlin_policy.
from hugegraph_mcp.gremlin_policy import (  # noqa: F401
    GremlinSafety,
    classify_gremlin_read_safety,
    is_safe_gremlin_read,
)
