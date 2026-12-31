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

from hugegraph_llm.utils.gremlin_guard import gremlin_readonly_rejection_reason


def test_read_only_gremlin_is_allowed():
    assert gremlin_readonly_rejection_reason("g.V().hasLabel('person').limit(10)") is None


def test_mutating_gremlin_is_rejected():
    reason = gremlin_readonly_rejection_reason("g.V().drop()")

    assert reason is not None
    assert reason.startswith("unsafe:")


def test_ambiguous_gremlin_is_rejected():
    reason = gremlin_readonly_rejection_reason("g.V().sideEffect { it.get().value('name') }")

    assert reason is not None
    assert reason.startswith("unsafe:") or reason.startswith("uncertain:")
