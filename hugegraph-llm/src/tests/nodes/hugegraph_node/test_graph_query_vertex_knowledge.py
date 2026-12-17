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

from hugegraph_llm.nodes.hugegraph_node.graph_query_node import GraphQueryNode

ALICE_PATH = "A{name: alice}--[knows]-->B{name: bob}"


def _vertex(vid, **props):
    return {"label": "person", "id": vid, "props": props}


def _edge(out_v, in_v, label="knows", **props):
    return {"label": label, "inV": in_v, "outV": out_v, "props": props}


def _path(*objects):
    return {"objects": list(objects)}


def _alice_bob_path():
    return _path(_vertex("A", name="alice"), _edge("A", "B"), _vertex("B", name="bob"))


def test_same_vertex_dedups_between_path_and_vertex_query():
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex([{"id": "A", "properties": {"name": "alice", "role": ""}}])
    assert vertex_knowledge == {"A": "A{name: alice}"}

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result([_alice_bob_path()])
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == {ALICE_PATH}
    assert vertex_degree_list[0] == {"A{name: alice}"}
    assert vertex_degree_list[1] == {"B{name: bob}"}


def test_isolated_matched_vertex_stays_in_graph_result():
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex(
        [
            {"id": "A", "properties": {"name": "alice"}},
            {"id": "Z", "properties": {"name": "zoe"}},
        ]
    )

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result([_alice_bob_path()])
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == {ALICE_PATH, "Z{name: zoe}"}
    assert vertex_degree_list[0] == {"A{name: alice}", "Z{name: zoe}"}


def test_covered_matched_vertex_does_not_add_standalone_entry():
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex([{"id": "A", "properties": {"name": "alice"}}])

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result([_alice_bob_path()])
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == {ALICE_PATH}
    assert vertex_degree_list[0] == {"A{name: alice}"}


def test_without_paths_all_matched_vertices_become_knowledge():
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex([{"id": "A", "properties": {"name": "alice"}}])

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result([])
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == set(vertex_knowledge.values())
    assert vertex_degree_list == [{"A{name: alice}"}]


def test_falsy_property_values_render_in_both_knowledge_forms():
    """0 and False are values: the standalone vertex renderer and the path renderer both keep them."""
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex(
        [{"id": "P", "properties": {"name": "widget", "stock": 0, "active": False}}]
    )
    assert vertex_knowledge == {"P": "P{active: False, name: widget, stock: 0}"}

    subgraph, _, _, _ = node._format_graph_query_result(
        [
            _path(
                _vertex("A", name="alice", stock=0, active=False),
                _edge("A", "B", since=0),
                _vertex("B", name="bob"),
            )
        ]
    )
    assert subgraph == {"A{active: False, name: alice, stock: 0}--[knows{since: 0}]-->B{name: bob}"}


def test_multi_cardinality_property_dedups_by_vertex_identity():
    """The path template unfolds a list property (first value only): still the same vertex.

    `VID_QUERY_NEIGHBOR_TPL` renders `hobby` as `valueMap().by(unfold())`, i.e. a scalar, while
    `VERTEX_QUERY_TPL` returns the whole list. Comparing rendered strings therefore misses the
    duplicate; comparing vertex ids does not.
    """
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex(
        [{"id": "A", "properties": {"name": "alice", "hobby": ["chess", "go"]}}]
    )
    assert vertex_knowledge == {"A": "A{hobby: [chess, go], name: alice}"}

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result(
        [_path(_vertex("A", name="alice", hobby="chess"), _edge("A", "B"), _vertex("B", name="bob"))]
    )
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == {"A{hobby: chess, name: alice}--[knows]-->B{name: bob}"}
    # the rerank bucket keeps the rendering that actually occurs in the knowledge
    assert vertex_degree_list[0] == {"A{hobby: chess, name: alice}"}


def test_vertex_rendered_twice_in_paths_is_covered_once():
    """A vertex already rendered further up a path is abbreviated to its id; the id still covers it."""
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex([{"id": "A", "properties": {"name": "alice"}}])

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result(
        [
            _alice_bob_path(),
            _path(_vertex("A", name="alice"), _edge("A", "C"), _vertex("C", name="cara")),
        ]
    )
    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    assert subgraph == {ALICE_PATH, "A--[knows]-->C{name: cara}"}
    assert covered["A"] == "A{name: alice}"


def test_property_order_does_not_change_the_rendering():
    """Neither template guarantees a property order, so the renderer imposes one."""
    node = GraphQueryNode()
    first = node._format_graph_from_vertex([{"id": "V", "properties": {"name": "x", "age": 30}}])
    second = node._format_graph_from_vertex([{"id": "V", "properties": {"age": 30, "name": "x"}}])
    assert first == second == {"V": "V{age: 30, name: x}"}


def test_reversed_property_order_dedups_by_id(monkeypatch):
    """imbajin's case: the two templates can render the same vertex in different orders."""
    node = GraphQueryNode()
    # Force backend-style rendering instead of the canonical one, so the vertex
    # query and the path really do produce two different strings for vertex A.
    monkeypatch.setattr(
        node,
        "_format_props_str",
        lambda props, item_type: ", ".join(f"{k}: {v}" for k, v in props.items() if v is not None and v != ""),
    )
    vertex_knowledge = node._format_graph_from_vertex([{"id": "A", "properties": {"name": "alice", "age": 30}}])
    assert vertex_knowledge == {"A": "A{name: alice, age: 30}"}

    subgraph, vertex_degree_list, _, covered = node._format_graph_query_result(
        [_path(_vertex("A", age=30, name="alice"), _edge("A", "B"), _vertex("B", name="bob"))]
    )
    assert vertex_degree_list[0] == {"A{age: 30, name: alice}"}
    assert vertex_degree_list[1] == {"B{name: bob}"}

    node._merge_vertex_knowledge(vertex_knowledge, covered, subgraph, vertex_degree_list)

    # Only the path entry remains; the reversed standalone rendering is not resurrected.
    assert subgraph == {"A{age: 30, name: alice}--[knows]-->B{name: bob}"}


def test_empty_property_values_render_as_absent():
    node = GraphQueryNode()
    vertex_knowledge = node._format_graph_from_vertex(
        [{"id": "V", "properties": {"name": "x", "tags": [], "role": None, "note": ""}}]
    )
    assert vertex_knowledge == {"V": "V{name: x}"}
