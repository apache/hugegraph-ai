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

from copy import deepcopy

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.hugegraph]

QUALITY_SCHEMA = {
    "vertices": [
        {"vertex_label": "quality_person", "properties": ["name", "age"], "primary_keys": ["name"]},
        {"vertex_label": "quality_software", "properties": ["name", "lang"], "primary_keys": ["name"]},
    ],
    "edges": [
        {
            "edge_label": "quality_created",
            "source_vertex_label": "quality_person",
            "target_vertex_label": "quality_software",
            "properties": ["date"],
        }
    ],
}

QUALITY_GRAPH = {
    "vertices": [
        {"label": "quality_person", "properties": {"name": "marko", "age": 29}},
        {"label": "quality_software", "properties": {"name": "lop", "lang": "java"}},
    ],
    "edges": [
        {
            "label": "quality_created",
            "source": "marko",
            "target": "lop",
            "properties": {"date": "2026-05-31"},
        }
    ],
}

QUALITY_COMMIT_SCHEMA = {
    "propertykeys": [
        {"name": "name", "data_type": "TEXT", "cardinality": "SINGLE"},
        {"name": "age", "data_type": "INT", "cardinality": "SINGLE"},
        {"name": "lang", "data_type": "TEXT", "cardinality": "SINGLE"},
        {"name": "date", "data_type": "TEXT", "cardinality": "SINGLE"},
    ],
    "vertexlabels": [
        {
            "name": "quality_person",
            "properties": ["name", "age"],
            "primary_keys": ["name"],
            "nullable_keys": [],
        },
        {
            "name": "quality_software",
            "properties": ["name", "lang"],
            "primary_keys": ["name"],
            "nullable_keys": [],
        },
    ],
    "edgelabels": [
        {
            "name": "quality_created",
            "source_label": "quality_person",
            "target_label": "quality_software",
            "properties": ["date"],
        }
    ],
}

QUALITY_COMMIT_DATA = {
    "schema": QUALITY_COMMIT_SCHEMA,
    "vertices": [
        {"label": "quality_person", "properties": {"name": "marko", "age": 29}},
        {"label": "quality_software", "properties": {"name": "lop", "lang": "java"}},
    ],
    "edges": [
        {
            "label": "quality_created",
            "outV": "quality_person:marko",
            "inV": "quality_software:lop",
            "properties": {"date": "2026-05-31"},
        }
    ],
}


def _create_quality_schema(client):
    schema = client.schema()
    schema.property_key("name").as_text().if_not_exist().create()
    schema.property_key("age").as_int().if_not_exist().create()
    schema.property_key("lang").as_text().if_not_exist().create()
    schema.property_key("date").as_text().if_not_exist().create()
    schema.vertex_label("quality_person").properties("name", "age").primary_keys("name").if_not_exist().create()
    schema.vertex_label("quality_software").properties("name", "lang").primary_keys("name").if_not_exist().create()
    schema.edge_label("quality_created").source_label("quality_person").target_label("quality_software").properties(
        "date"
    ).if_not_exist().create()


def _commit_quality_graph():
    from hugegraph_llm.operators.hugegraph_op.commit_to_hugegraph import Commit2Graph

    commit = Commit2Graph()
    data = deepcopy(QUALITY_COMMIT_DATA)
    return commit.run(data)


def test_schema_manager_reads_real_schema(hugegraph_client, hugegraph_service):
    from hugegraph_llm.operators.hugegraph_op.schema_manager import SchemaManager

    _create_quality_schema(hugegraph_client)

    manager = SchemaManager(graph_name=hugegraph_service.graph)
    context = manager.run({})

    assert "schema" in context
    assert "simple_schema" in context
    assert isinstance(context["schema"]["vertexlabels"], list)
    assert any(label["name"] == "quality_person" for label in context["schema"]["vertexlabels"])


def test_commit_to_graph_writes_vertices_and_edges(hugegraph_client):
    _commit_quality_graph()

    counts = hugegraph_client.gremlin().exec(
        """
        g.V().hasLabel('quality_person', 'quality_software').count()
        """
    )["data"][0]
    edges = hugegraph_client.gremlin().exec(
        """
        g.E().hasLabel('quality_created').
          project('out', 'in', 'date').
          by(outV().values('name')).
          by(inV().values('name')).
          by(values('date'))
        """
    )["data"]

    assert counts == 2
    assert len(edges) == 1
    assert edges[0]["out"] == "marko"
    assert edges[0]["in"] == "lop"
    assert edges[0]["date"] == "2026-05-31"


def test_fetch_graph_data_returns_counts_and_samples(hugegraph_client):
    from hugegraph_llm.operators.hugegraph_op.fetch_graph_data import FetchGraphData

    _commit_quality_graph()
    result = FetchGraphData(hugegraph_client).run({})

    assert {"vertex_num", "edge_num", "vertices", "edges", "note"}.issubset(result)
    assert result["vertex_num"] == 2
    assert result["edge_num"] == 1
    assert isinstance(result["vertices"], list)
    assert isinstance(result["edges"], list)


def test_gremlin_execute_surfaces_invalid_query(hugegraph_client, monkeypatch):
    from hugegraph_llm.config import huge_settings
    from hugegraph_llm.nodes.hugegraph_node.gremlin_execute import GremlinExecuteNode

    # This test exercises server-side error surfacing, not the read-only guard.
    monkeypatch.setattr(huge_settings, "graph_gremlin_read_only", False)
    node = GremlinExecuteNode()
    node.wk_input = type("Input", (), {"requested_outputs": ["raw_execution_result"]})()
    result = node.operator_schedule({"raw_result": "g.V2()"})

    assert result["template_exec_res"] == ""
    message = result["raw_exec_res"]
    if hugegraph_client.version().version()["versions"]["core"].startswith("1.7."):
        assert "No signature of method:" in message
        assert ".V2() is applicable for argument types: ()" in message
    else:
        assert "SCRIPT_COMPILE_DENIED" in message
        assert "Cannot find matching method" in message
        assert "GraphTraversalSource#V2()" in message


@pytest.mark.parametrize(
    ("requested_output", "result_key", "query_key"),
    [
        ("template_execution_result", "template_exec_res", "result"),
        ("raw_execution_result", "raw_exec_res", "raw_result"),
    ],
)
def test_gremlin_execute_passes_request_connection(monkeypatch, requested_output, result_key, query_key):
    from unittest.mock import Mock

    from hugegraph_llm.nodes.hugegraph_node.gremlin_execute import GremlinExecuteNode

    run_query = Mock(return_value="query result")
    monkeypatch.setattr(
        "hugegraph_llm.nodes.hugegraph_node.gremlin_execute.run_gremlin_query",
        run_query,
    )
    connection = {
        "url": "http://request:8080",
        "graph": "request_graph",
        "user": "user",
        "pwd": "pwd",
        "graphspace": "space",
    }
    node = GremlinExecuteNode()
    node.wk_input = type(
        "Input",
        (),
        {"requested_outputs": [requested_output], "graph_client_config": connection},
    )()

    result = node.operator_schedule({query_key: "g.V()"})

    assert result[result_key] == "query result"
    run_query.assert_called_once_with(query="g.V().limit(100)", connection=connection)


def test_gremlin_execute_passes_none_connection_for_default_config(monkeypatch):
    from unittest.mock import Mock

    from hugegraph_llm.nodes.hugegraph_node.gremlin_execute import GremlinExecuteNode

    run_query = Mock(return_value="query result")
    monkeypatch.setattr(
        "hugegraph_llm.nodes.hugegraph_node.gremlin_execute.run_gremlin_query",
        run_query,
    )
    node = GremlinExecuteNode()
    node.wk_input = type(
        "Input",
        (),
        {"requested_outputs": ["raw_execution_result"], "graph_client_config": None},
    )()

    node.operator_schedule({"raw_result": "g.E()"})

    run_query.assert_called_once_with(query="g.E().limit(100)", connection=None)
