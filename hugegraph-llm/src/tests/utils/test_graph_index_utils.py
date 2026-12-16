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

from unittest.mock import Mock

from hugegraph_llm.utils import graph_index_utils as module


def test_get_vertex_details_preserves_explicit_empty_password(monkeypatch):
    calls = []
    client = Mock()
    client.gremlin.return_value.exec.return_value = {"data": []}

    class FakePyHugeClient:
        def __new__(cls, *args):
            calls.append(args)
            return client

    monkeypatch.setattr(module, "PyHugeClient", FakePyHugeClient)

    result = module.get_vertex_details(
        ["1:a"],
        {
            "url": "http://snapshot:8080",
            "graph": "graph_a",
            "user": "user_a",
            "pwd": "",
            "graphspace": "space_a",
        },
    )

    assert result == []
    assert calls == [("http://snapshot:8080", "graph_a", "user_a", "", "space_a")]
