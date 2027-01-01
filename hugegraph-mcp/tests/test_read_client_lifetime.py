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

from unittest.mock import MagicMock

import pytest


@pytest.mark.parametrize("kind", ["graph", "schema", "live_schema", "count"])
@pytest.mark.parametrize("failure", [False, True])
def test_read_client_lifetime(monkeypatch, kind, failure):
    from hugegraph_mcp import gremlin_tools, schema_tools
    from hugegraph_mcp.tools import inspect_schema, query_graph_data

    owner = MagicMock()
    client = owner.__enter__.return_value
    if kind == "graph":
        module = query_graph_data
        operation = client.graph.return_value.get_vertex_by_id
        operation.return_value = {"id": 42}
    elif kind == "count":
        module = gremlin_tools
        operation = client.gremlin.return_value.exec
        operation.return_value = [42]
    else:
        module = inspect_schema if kind == "schema" else schema_tools
        operation = client.schema.return_value.get_schema
        operation.return_value = {"vertexlabels": [], "edgelabels": [], "propertykeys": [], "indexlabels": []}
    monkeypatch.setattr(module, "build_hugegraph_client", lambda *args, **kwargs: owner)
    if failure:
        operation.side_effect = RuntimeError("backend unavailable")

    if kind == "graph":
        result = query_graph_data.query_graph_data(target="vertex", operation="get_by_id", id=42)
    elif kind == "schema":
        result = inspect_schema.inspect_schema(include_relations=False)
    elif kind == "count":
        result = gremlin_tools.execute_gremlin_read("g.V().count()")
    elif failure:
        with pytest.raises(RuntimeError, match="backend unavailable"):
            schema_tools.get_live_schema()
    else:
        assert "schema" in schema_tools.get_live_schema()

    if kind != "live_schema":
        assert result["ok"] is not failure
    operation.assert_called_once()
    owner.__exit__.assert_called_once()
    assert owner.__exit__.call_args.args[0] is (RuntimeError if failure else None)
