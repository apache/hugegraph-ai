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

import asyncio
import json
import math
from copy import deepcopy

import pytest

from hugegraph_llm_sdk.extraction_runtime.property_graph import PropertyGraphBundle
from hugegraph_llm_sdk.extraction_runtime.review import ChunkInput, ExtractionOptions, Issue, arun_chunk, run_chunk
from hugegraph_llm_sdk.prompts import GraphPrompts

CHUNK = ChunkInput(index=0, text="Alice works for Acme. Alice is 30 years old.")


class ScriptedLLM:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.prompts = []

    def generate(self, *, prompt):
        self.prompts.append(prompt)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return json.dumps(response) if not isinstance(response, str) else response


@pytest.fixture
def schema():
    return {
        "vertexlabels": [
            {
                "id": 1,
                "name": "person",
                "id_strategy": "PRIMARY_KEY",
                "primary_keys": ["name"],
                "properties": ["name", "age", "tags"],
                "nullable_keys": ["age", "tags"],
            },
            {"id": 2, "name": "company", "primary_keys": ["name"], "properties": ["name"], "nullable_keys": []},
        ],
        "edgelabels": [{"name": "works_for", "source_label": "person", "target_label": "company", "properties": []}],
        "propertykeys": [
            {"name": "name", "data_type": "TEXT", "cardinality": "SINGLE"},
            {"name": "age", "data_type": "INT", "cardinality": "SINGLE"},
            {"name": "tags", "data_type": "TEXT", "cardinality": "SET"},
        ],
    }


@pytest.fixture
def graph():
    return {
        "vertices": [
            {"id": "alice", "label": "person", "properties": {"name": "Alice", "age": 30}},
            {"id": "acme", "label": "company", "properties": {"name": "Acme"}},
        ],
        "edges": [
            {
                "label": "works_for",
                "outV": "alice",
                "outVLabel": "person",
                "inV": "acme",
                "inVLabel": "company",
                "properties": {},
            }
        ],
    }


def bundle(schema, *responses):
    return PropertyGraphBundle(llm=ScriptedLLM(*responses), schema=schema)


def test_extract_and_validate_normalize_ids_without_changing_schema(schema, graph):
    original = deepcopy(schema)
    domain = bundle(schema, "```json\n" + json.dumps(graph) + "\n```")
    parsed = domain.extract(CHUNK)
    assert domain.validate(parsed, CHUNK) == []
    assert parsed["vertices"][0]["id"] == "1:Alice"
    assert parsed["edges"][0]["outV"] == "1:Alice"
    assert parsed["edges"][0]["inV"] == "2:Acme"
    assert parsed["vertices"][0]["type"] == "vertex"
    normalized = deepcopy(parsed)
    assert domain.validate(parsed, CHUNK) == []
    assert parsed == normalized
    assert schema == original
    assert CHUNK.text in domain.llm.prompts[0]
    assert GraphPrompts().extract in domain.llm.prompts[0]


def test_legacy_endpoint_and_multiple_primary_keys(schema, graph):
    schema["vertexlabels"][0]["primary_keys"] = ["name", "age"]
    graph["edges"][0] = {
        "label": "works_for",
        "source": {"label": "person", "properties": {"name": "Alice", "age": 30}},
        "target": {"label": "company", "properties": {"name": "Acme"}},
        "properties": {},
    }
    domain = bundle(schema, graph)
    parsed = domain.extract(CHUNK)
    assert domain.validate(parsed, CHUNK) == []
    assert parsed["edges"][0]["outV"] == "1:Alice!30"
    assert parsed["edges"][0]["inV"] == "2:Acme"


def test_invalid_entities_and_edges_remain_available_for_repair(schema, graph):
    graph["vertices"].append({"label": "unknown", "properties": {"unexpected": 3}})
    graph["vertices"].append("not-an-object")
    graph["vertices"][0]["properties"]["surprise"] = True
    graph["edges"][0]["inV"] = "missing"
    domain = bundle(schema, graph)
    parsed = domain.extract(CHUNK)
    issues = domain.validate(parsed, CHUNK)
    assert len(parsed["vertices"]) == 4 and len(parsed["edges"]) == 1
    assert parsed["vertices"][0]["properties"]["surprise"] is True
    assert parsed["edges"][0]["inV"] == "missing"
    assert {issue.path for issue in issues} >= {
        "vertices[2].label",
        "vertices[3]",
        "vertices[0].properties.surprise",
        "edges[0].inV",
    }


@pytest.mark.parametrize("properties", [{}, None, [], "bad"])
def test_missing_or_invalid_properties_are_reported(schema, graph, properties):
    graph["vertices"][0]["properties"] = properties
    domain = bundle(schema)
    issues = domain.validate(graph, CHUNK)
    assert any(issue.path.startswith("vertices[0].properties") for issue in issues)
    assert graph["vertices"][0]["properties"] == properties


@pytest.mark.parametrize("value", ["30", True, 2**31, 3.2])
def test_integer_type_and_range_are_checked_without_coercion(schema, graph, value):
    graph["vertices"][0]["properties"]["age"] = value
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "vertices[0].properties.age" for issue in issues)
    assert graph["vertices"][0]["properties"]["age"] == value


@pytest.mark.parametrize("value", ["engineer", ["engineer", "engineer"], ["engineer", 3]])
def test_collection_cardinality_and_element_types(schema, graph, value):
    graph["vertices"][0]["properties"]["tags"] = value
    assert any(issue.path == "vertices[0].properties.tags" for issue in bundle(schema).validate(graph, CHUNK))


@pytest.mark.parametrize(
    "data_type,value",
    [
        ("DATE", "2024-02-29"),
        ("DATE", "2024-2-9"),
        ("DATE", "2024-02-29 12:34:56"),
        ("DATE", "2024-2-9 12:34:56.1"),
        ("DATE", "2024-02-29 12:34:56.12"),
        ("DATE", "2024-02-29 12:34:56.123"),
        ("DATE", "0001-01-01"),
        ("DATE", "9999-12-31 23:59:59.999"),
        ("DATE", "1969-12-31 23:59:59.999"),
        ("DATE", 1709208000000),
        ("DATE", 0),
        ("DATE", -1),
        ("DATE", -(2**63)),
        ("DATE", 2**63 - 1),
        ("OBJECT", {"source": "invoice", "items": [1, 2]}),
        ("OBJECT", [{"source": "invoice"}]),
        ("OBJECT", "invoice"),
        ("BLOB", "AQID"),
        ("BLOB", "0x010203"),
        ("BLOB", [1, 2, 3]),
        ("UNMODELED_TYPE", {"value": 1}),
    ],
)
def test_compatible_property_values_reach_final_without_repair(schema, graph, data_type, value):
    schema["propertykeys"][1]["data_type"] = data_type
    graph["vertices"][0]["properties"]["age"] = value
    domain = bundle(schema, graph, {"decision": "pass", "issues": []})

    assert domain.validate(deepcopy(graph), CHUNK) == []
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())

    assert result.status == "final" and result.issues == []
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (1, 0, 2)
    assert result.graph["vertices"][0]["properties"] == graph["vertices"][0]["properties"]
    review_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert review_context["graph"]["vertices"][0]["properties"]["age"] == value


@pytest.mark.parametrize(
    "value",
    [
        "2023-02-29",
        "2024-02-30 12:34:56",
        "2024-13-01",
        "0000-01-01",
        "2024-02-29 24:00:00",
        "2024-02-29 12:60:00",
        "2024-02-29 12:34:60",
        "2024-02-29 1:34:56",
        "2024-02-29 12:34:56.1234",
        "2024-02-29T12:34:56Z",
        "2024-02-29 12:34:56 trailing",
        "2024-02-29\t12:34:56",
        "2024-02-29\n12:34:56",
        "2024-02-29\r12:34:56",
        "2024-02-29\v12:34:56",
        "2024-02-29\f12:34:56",
        "2024-02-29\u00a012:34:56",
        "2024-02-29  12:34:56",
        "1709208000000",
        "not-a-date",
        True,
        False,
        1709208000000.0,
        2**63,
        -(2**63) - 1,
        ["2024-02-29"],
        {"date": "2024-02-29"},
    ],
)
def test_invalid_dates_are_blocked_before_review_and_preserved(schema, graph, value):
    schema["propertykeys"][1]["data_type"] = "DATE"
    graph["vertices"][0]["properties"]["age"] = value
    result = run_chunk(bundle=bundle(schema, graph), chunk=CHUNK, options=ExtractionOptions(max_fixes=0))
    assert result.status == "blocked" and result.reason == "validation_failed"
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 0, 1)
    assert any(issue.path == "vertices[0].properties.age" for issue in result.issues)
    assert result.graph["vertices"][0]["properties"]["age"] == value


@pytest.mark.parametrize("data_type,value", [("TEXT", ["x"]), ("BOOLEAN", {}), ("DOUBLE", []), ("UUID", {})])
def test_modeled_single_properties_still_reject_containers(schema, graph, data_type, value):
    schema["propertykeys"][1]["data_type"] = data_type
    graph["vertices"][0]["properties"]["age"] = value
    assert any(issue.path == "vertices[0].properties.age" for issue in bundle(schema).validate(graph, CHUNK))


@pytest.mark.parametrize(
    "data_type,cardinality,value",
    [
        ("DATE", "LIST", ["2024-02-29 12:34:56", 0, "2024-02-29 12:34:56"]),
        ("DATE", "SET", ["2024-02-29", 0]),
        ("DATE", "SET", ["2024-1-1", "2024-01-02"]),
        ("FLOAT", "SET", [1.0, 1.0000001192092896]),
        ("DOUBLE", "SET", [1.0, 1.00000001]),
        ("OBJECT", "LIST", [{"value": 1}, {"value": 1}]),
        ("OBJECT", "SET", [{"value": 1}, {"value": 2}]),
        ("BLOB", "LIST", [[1, 2], [1, 2]]),
        ("BLOB", "SET", [[1, 2], [3, 4]]),
    ],
)
def test_compatible_collection_properties(schema, graph, data_type, cardinality, value):
    schema["propertykeys"][1].update(data_type=data_type, cardinality=cardinality)
    graph["vertices"][0]["properties"]["age"] = value
    assert bundle(schema).validate(graph, CHUNK) == []


@pytest.mark.parametrize(
    "data_type,cardinality,value,message",
    [
        ("DATE", "LIST", "2024-02-29", "Expected an array"),
        ("DATE", "LIST", ["2024-02-30"], "data type DATE"),
        ("DATE", "SET", ["2024-1-1", "2024-01-01"], "contains duplicates"),
        ("FLOAT", "SET", [1.0, 1.00000001], "contains duplicates"),
        ("DOUBLE", "SET", [1, 1.0], "contains duplicates"),
        ("OBJECT", "LIST", {"value": 1}, "Expected an array"),
        ("OBJECT", "SET", [{"value": 1}, {"value": 1}], "contains duplicates"),
        ("BLOB", "SET", "AQID", "Expected an array"),
        ("BLOB", "SET", [[1, 2], [1, 2]], "contains duplicates"),
        ("OBJECT", "LIST", [None], "data type OBJECT"),
        ("BLOB", "LIST", [None], "data type BLOB"),
    ],
)
def test_collection_constraints_still_apply(schema, graph, data_type, cardinality, value, message):
    schema["propertykeys"][1].update(data_type=data_type, cardinality=cardinality)
    graph["vertices"][0]["properties"]["age"] = deepcopy(value)
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "vertices[0].properties.age" and message in issue.message for issue in issues)
    assert json.dumps(graph["vertices"][0]["properties"]["age"]) == json.dumps(value)


@pytest.mark.parametrize("data_type", ["DATE", "OBJECT", "BLOB"])
@pytest.mark.parametrize("required", [False, True])
def test_null_properties_remain_invalid_for_all_types(schema, graph, data_type, required):
    schema["propertykeys"][1]["data_type"] = data_type
    if required:
        schema["vertexlabels"][0]["nullable_keys"].remove("age")
    graph["vertices"][0]["properties"]["age"] = None
    issues = bundle(schema).validate(graph, CHUNK)
    expected = "Required property" if required else "Omit absent properties"
    assert any(issue.path == "vertices[0].properties.age" and expected in issue.message for issue in issues)


def test_missing_schema_constraints_are_not_invented(graph):
    schema = {
        "vertexlabels": [{"name": "person"}, {"name": "company"}],
        "edgelabels": [{"name": "works_for"}],
    }
    graph["vertices"][0]["properties"] = {}
    domain = bundle(schema)
    assert domain.validate(graph, CHUNK) == []
    assert graph["vertices"][0]["id"] == "alice"


def test_duplicate_ids_primary_keys_and_aliases_remain_invalid_on_revalidation(schema, graph):
    graph["vertices"].append(deepcopy(graph["vertices"][0]))
    domain = bundle(schema)
    first = domain.validate(graph, CHUNK)
    assert any("Duplicate vertex id" in issue.message for issue in first)
    assert any("Duplicate vertex primary key" in issue.message for issue in first)
    assert domain.validate(graph, CHUNK) == first
    graph["vertices"][-1]["properties"]["name"] = "Bob"
    before = deepcopy(graph)
    first = domain.validate(graph, CHUNK)
    assert any("Ambiguous" in issue.message for issue in first)
    assert graph == before
    assert domain.validate(graph, CHUNK) == first


def test_existing_endpoint_with_wrong_label_and_direction_is_reported(schema, graph):
    graph["edges"][0].update(outV="acme", outVLabel="person", inV="alice", inVLabel="person")
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "edges[0].outV" for issue in issues)
    assert any(issue.path == "edges[0].inVLabel" and "schema" in issue.message for issue in issues)
    assert len(graph["edges"]) == 1


def test_canonical_endpoint_id_must_have_its_actual_vertex_label(schema, graph):
    graph["edges"][0].update(outV="2:Acme", outVLabel="person")
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "edges[0].outVLabel" and "referenced vertex" in issue.message for issue in issues)


def test_custom_id_strategy_is_preserved_and_checked(schema, graph):
    schema["vertexlabels"][0]["id_strategy"] = "CUSTOMIZE_NUMBER"
    del schema["vertexlabels"][0]["primary_keys"]
    graph["vertices"][0]["id"] = 0
    graph["edges"][0]["outV"] = 0
    domain = bundle(schema)
    assert domain.validate(graph, CHUNK) == []
    assert graph["vertices"][0]["id"] == 0 and graph["edges"][0]["outV"] == 0
    graph["vertices"][0]["id"] = "not numeric"
    assert any("CUSTOMIZE_NUMBER" in issue.message for issue in domain.validate(graph, CHUNK))


@pytest.mark.parametrize(
    "response",
    [
        "not json",
        "{}",
        '{"vertices": [], "edges": null}',
        "[{}]",
        "NaN",
        '{"vertices": [], "edges": [], "value": 1e999}',
    ],
)
def test_invalid_graph_response_fails_instead_of_becoming_empty(schema, response):
    domain = bundle(schema, response)
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "failed" and result.stage == "extract"
    assert result.graph is None and result.llm_calls == 1


def test_flat_array_format_and_legitimate_empty_graph(schema):
    domain = bundle(schema, [], {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "final" and result.graph == {"vertices": [], "edges": []}
    assert result.llm_calls == 2


@pytest.mark.parametrize(
    "response",
    [
        {"decision": "unknown", "issues": []},
        {"decision": "pass"},
        {"decision": "pass", "issues": [{"path": "graph", "message": "wrong"}]},
        {"decision": "fix", "issues": []},
        {"decision": "block", "issues": ["wrong"]},
        {"decision": "fix", "issues": [{"path": "", "message": "wrong"}]},
        {"decision": "fix", "issues": [{"path": "graph", "message": "wrong", "evidence": 3}]},
    ],
)
def test_malformed_review_is_a_failed_review(schema, graph, response):
    result = run_chunk(bundle=bundle(schema, graph, response), chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "failed" and result.stage == "review"
    assert result.graph is not None and result.llm_calls == 2


def test_review_repair_full_graph_flow_and_prompt_context(schema, graph):
    wrong = deepcopy(graph)
    wrong["vertices"][0]["properties"]["age"] = 40
    review = {
        "decision": "fix",
        "issues": [{"path": "vertices[0].properties.age", "message": "Age should be 30", "evidence": CHUNK.text}],
    }
    domain = PropertyGraphBundle(
        llm=ScriptedLLM(wrong, review, graph, {"decision": "pass", "issues": []}),
        schema=schema,
        prompts=GraphPrompts(review="CUSTOM REVIEW", repair="CUSTOM REPAIR"),
    )
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "final" and result.graph["vertices"][0]["properties"]["age"] == 30
    assert result.issues == [] and (result.reviews_used, result.fixes_used, result.llm_calls) == (2, 1, 4)
    review_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    repair_context = json.loads(domain.llm.prompts[2].split("\n## Input\n")[1])
    assert domain.llm.prompts[1].startswith("CUSTOM REVIEW")
    assert domain.llm.prompts[2].startswith("CUSTOM REPAIR")
    assert review_context["text"] == CHUNK.text and review_context["schema"] == schema
    assert repair_context["graph"]["vertices"][0]["properties"]["age"] == 40
    assert repair_context["issues"] == review["issues"]


def test_schema_issues_enter_repair_and_repaired_graph_is_revalidated(schema, graph):
    wrong = deepcopy(graph)
    wrong["vertices"][0]["properties"]["age"] = "thirty"
    also_wrong = deepcopy(graph)
    also_wrong["edges"][0]["inV"] = "missing"
    domain = bundle(schema, wrong, also_wrong)
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=1))
    assert result.status == "blocked" and result.reviews_used == 0
    assert any(issue.path == "edges[0].inV" for issue in result.issues)
    assert not any(issue.path == "vertices[0].properties.age" for issue in result.issues)
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert repair_context["graph"]["vertices"][0]["properties"]["age"] == "thirty"
    assert any(issue["path"] == "vertices[0].properties.age" for issue in repair_context["issues"])


def test_failed_repair_preserves_previous_graph(schema, graph):
    domain = bundle(
        schema, graph, {"decision": "fix", "issues": [{"path": "edges", "message": "Wrong relation"}]}, "bad JSON"
    )
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "failed" and result.stage == "repair"
    assert result.graph["edges"][0]["label"] == "works_for"
    assert result.llm_calls == 3 and result.fixes_used == 1


def test_custom_extract_prompt_and_isolated_schema(schema, graph):
    domain = PropertyGraphBundle(llm=ScriptedLLM(graph), schema=schema, example_prompt="CUSTOM EXTRACT\n")
    schema["vertexlabels"].clear()
    parsed = domain.extract(CHUNK)
    assert domain.llm.prompts[0].startswith("CUSTOM EXTRACT\n")
    assert domain.validate(parsed, CHUNK) == []


def test_explicit_block_review_keeps_evidence(schema, graph):
    review = {
        "decision": "block",
        "issues": [{"path": "graph", "message": "Not supported by source", "evidence": "source"}],
    }
    result = run_chunk(bundle=bundle(schema, graph, review), chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "blocked"
    assert result.issues == [Issue("graph", "Not supported by source", "source")]


def _set_uuid_case(schema, graph, target, value):
    if target == "property":
        schema["propertykeys"][1]["data_type"] = "UUID"
        graph["vertices"][0]["properties"]["age"] = value
        return "vertices[0].properties.age"
    schema["vertexlabels"][0]["id_strategy"] = "CUSTOMIZE_UUID"
    del schema["vertexlabels"][0]["primary_keys"]
    graph["vertices"][0]["id"] = value
    graph["edges"][0]["outV"] = value
    return "vertices[0].id"


def _uuid_case_value(graph, target):
    vertex = graph["vertices"][0]
    return vertex["properties"]["age"] if target == "property" else vertex["id"]


@pytest.mark.parametrize("target", ["property", "id"])
@pytest.mark.parametrize(
    "value",
    [
        "12345678-1234-5678-1234-567812345678",
        "ABCDEFAB-CDEF-ABCD-EFAB-CDEFABCDEFAB",
        "12345678123456781234567812345678",
        "ABCDEFABCDEFABCDEFABCDEFABCDEFAB",
        "00000000-0000-0000-0000-000000000000",
        "ffffffffffffffffffffffffffffffff",
    ],
)
def test_standard_ascii_uuids_reach_final_without_normalization(schema, graph, target, value):
    _set_uuid_case(schema, graph, target, value)
    domain = bundle(schema, graph, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())

    assert result.status == "final" and result.issues == []
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (1, 0, 2)
    assert _uuid_case_value(result.graph, target) == value
    if target == "id":
        assert result.graph["edges"][0]["outV"] == value
    review_graph = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])["graph"]
    assert _uuid_case_value(review_graph, target) == value


@pytest.mark.parametrize("target", ["property", "id"])
@pytest.mark.parametrize(
    "value",
    [
        "not-a-uuid",
        "",
        None,
        123,
        True,
        {},
        ["12345678-1234-5678-1234-567812345678"],
        "12345678-1234-5678-1234-56781234567g",
        "1234567812345678123456781234567g",
        "1-1-1-1-1",
        "123456781234567812345678123456789",
        "12345678123456781234567812345678901",
        "12345678_1234-5678-1234-567812345678",
        "12345678--234-5678-1234-567812345678",
        "12345678-1234-5678-1234-56781234567 ",
        "1234567_123456781234567812345678",
        "{12345678-1234-5678-1234-567812345678}",
        "urn:uuid:12345678-1234-5678-1234-567812345678",
        "8000000000000000-1-1-1-0000000000000",
        "𝟙2345678-1234-5678-1234-567812345678",
        # Keep the first validator's UUID contract narrow, even where Java is lenient.
        "123456789-123-1234-1234-123456789012",
        "+1234567-1234-1234-1234-123456789012",
        "00000000000000001-1-1-1-000000000000",
        "7fffffffffffffff-1-1-1-0000000000000",
        "+123456789abcdef+123456789abcdef",
        "ＡＢＣＤＥＦ12-1234-1234-1234-123456789012",
        "١٢٣٤٥٦٧٨-1234-1234-1234-123456789012",
    ],
)
def test_invalid_uuids_are_blocked_before_review_and_preserved(schema, graph, target, value):
    path = _set_uuid_case(schema, graph, target, value)
    result = run_chunk(bundle=bundle(schema, graph), chunk=CHUNK, options=ExtractionOptions(max_fixes=0))

    assert result.status == "blocked" and result.reason == "validation_failed"
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 0, 1)
    assert any(issue.path == path for issue in result.issues)
    assert _uuid_case_value(result.graph, target) == value


@pytest.mark.parametrize("alias", ["A8098C1A-F86E-11DA-BD1A-00112444BE1E", "a8098c1af86e11dabd1a00112444be1e"])
@pytest.mark.parametrize("data_type,cardinality", [("UUID", "SET"), ("UUID", "LIST"), ("TEXT", "SET")])
def test_uuid_aliases_are_duplicates_only_in_uuid_sets(schema, graph, data_type, cardinality, alias):
    schema["propertykeys"][2].update(data_type=data_type, cardinality=cardinality)
    values = ["a8098c1a-f86e-11da-bd1a-00112444be1e", alias]
    graph["vertices"][0]["properties"]["tags"] = values.copy()

    issues = bundle(schema).validate(graph, CHUNK)

    if data_type == "UUID" and cardinality == "SET":
        assert issues == [Issue("vertices[0].properties.tags", "SET property contains duplicates")]
    else:
        assert issues == []
    assert graph["vertices"][0]["properties"]["tags"] == values


@pytest.mark.parametrize("cardinality", ["LIST", "SET"])
@pytest.mark.parametrize("valid", [False, True])
def test_uuid_collection_elements_are_validated(schema, graph, cardinality, valid):
    value = ["12345678-1234-5678-1234-567812345678", "ABCDEFABCDEFABCDEFABCDEFABCDEFAB" if valid else "not-a-uuid"]
    _set_uuid_case(schema, graph, "property", value)
    schema["propertykeys"][1]["cardinality"] = cardinality
    issues = bundle(schema).validate(graph, CHUNK)
    assert (issues == []) is valid
    if not valid:
        assert any(issue.path == "vertices[0].properties.age" and "UUID" in issue.message for issue in issues)
    assert graph["vertices"][0]["properties"]["age"] == value


@pytest.mark.parametrize("target", ["property", "id"])
@pytest.mark.parametrize("invalid", ["not-a-uuid", "+1234567-1234-1234-1234-123456789012"])
def test_invalid_uuid_can_be_repaired_then_reviewed(schema, graph, target, invalid):
    valid = "12345678-1234-5678-1234-567812345678"
    _set_uuid_case(schema, graph, target, valid)
    wrong = deepcopy(graph)
    if target == "id":
        wrong["vertices"][0]["id"] = wrong["edges"][0]["outV"] = invalid
    else:
        wrong["vertices"][0]["properties"]["age"] = invalid
    domain = bundle(schema, wrong, graph, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())

    assert result.status == "final" and result.issues == []
    assert _uuid_case_value(result.graph, target) == valid
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (1, 1, 3)
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert _uuid_case_value(repair_context["graph"], target) == invalid
    assert any("UUID" in issue["message"] for issue in repair_context["issues"])


@pytest.mark.parametrize("target", ["property", "id"])
def test_uuid_repair_is_revalidated_and_retains_latest_invalid_graph(schema, graph, target):
    _set_uuid_case(schema, graph, target, "not-a-uuid")
    replacement = deepcopy(graph)
    if target == "id":
        replacement["vertices"][0]["id"] = replacement["edges"][0]["outV"] = "still-not-a-uuid"
    else:
        replacement["vertices"][0]["properties"]["age"] = "still-not-a-uuid"
    result = run_chunk(bundle=bundle(schema, graph, replacement), chunk=CHUNK, options=ExtractionOptions(max_fixes=1))

    assert result.status == "blocked" and result.reason == "validation_failed"
    assert _uuid_case_value(result.graph, target) == "still-not-a-uuid"
    assert any("UUID" in issue.message for issue in result.issues)
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 1, 2)


@pytest.mark.parametrize("target", ["property", "id"])
def test_failed_uuid_repair_keeps_invalid_value_and_diagnostics(schema, graph, target):
    path = _set_uuid_case(schema, graph, target, "not-a-uuid")
    result = run_chunk(bundle=bundle(schema, graph, "bad JSON"), chunk=CHUNK, options=ExtractionOptions())

    assert result.status == "failed" and result.stage == "repair"
    assert result.reason == "repair_failed: JSONDecodeError"
    assert _uuid_case_value(result.graph, target) == "not-a-uuid"
    assert any(issue.path == path and "UUID" in issue.message for issue in result.issues)
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 1, 2)


def _set_numeric_case(schema, graph, target, value, *, cardinality="SINGLE", data_type="FLOAT"):
    if target == "id":
        schema["vertexlabels"][0]["id_strategy"] = "CUSTOMIZE_NUMBER"
        schema["vertexlabels"][0].pop("primary_keys", None)
        graph["vertices"][0]["id"] = graph["edges"][0]["outV"] = value
        return "vertices[0].id"
    schema["propertykeys"][1].update(data_type=data_type, cardinality=cardinality)
    if target == "edges":
        schema["edgelabels"][0]["properties"] = ["age"]
        graph["vertices"][0]["properties"].pop("age", None)
    graph[target][0]["properties"]["age"] = value
    return f"{target}[0].properties.age"


def _numeric_case_value(graph, target):
    return graph["vertices"][0]["id"] if target == "id" else graph[target][0]["properties"]["age"]


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (-(2**63), True),
        (-1, True),
        (0, True),
        (2**63 - 1, True),
        (-(2**63) - 1, False),
        (2**63, False),
        (2**64 + 1, False),
        (True, False),
        (1.5, False),
        ("1", False),
    ],
)
def test_custom_number_bounds_preserve_ids_and_endpoints(schema, graph, value, valid):
    path = _set_numeric_case(schema, graph, "id", value)
    domain = bundle(schema, graph, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=0))

    assert result.status == ("final" if valid else "blocked")
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == ((1, 0, 2) if valid else (0, 0, 1))
    assert result.graph["vertices"][0]["id"] == value
    assert result.graph["edges"][0]["outV"] == value
    if valid:
        assert result.issues == []
        review_graph = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])["graph"]
        assert review_graph["vertices"][0]["id"] == review_graph["edges"][0]["outV"] == value
    else:
        assert result.reason == "validation_failed"
        assert any(issue.path == path and "signed 64-bit" in issue.message for issue in result.issues)


def test_numeric_bounds_do_not_restrict_ids_without_a_declared_strategy(schema, graph):
    value = 2**64 + 1
    _set_numeric_case(schema, graph, "id", value)
    del schema["vertexlabels"][0]["id_strategy"]
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []
    assert result.graph["vertices"][0]["id"] == result.graph["edges"][0]["outV"] == value


# Independent Java Float.valueOf(Number.toString()) boundary observations.
FLOAT32_MAX = float.fromhex("0x1.fffffep+127")
FLOAT32_MIDPOINT = 340282356779733661637539395458142568448


@pytest.mark.parametrize("target", ["vertices", "edges"])
@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (1e100, False),
        (-1e100, False),
        (1.1, True),
        (FLOAT32_MAX, True),
        (math.nextafter(FLOAT32_MAX, math.inf), True),
        (3.40282347e38, True),
        (1e-45, True),
        (-1e-45, True),
        (1e-50, True),
        (-1e-50, True),
        (0.0, True),
        (-0.0, True),
        (FLOAT32_MIDPOINT - 1, True),
        (-(FLOAT32_MIDPOINT - 1), True),
        (FLOAT32_MIDPOINT, False),
        (-FLOAT32_MIDPOINT, False),
        (FLOAT32_MIDPOINT + 1, False),
        (-(FLOAT32_MIDPOINT + 1), False),
        (float(FLOAT32_MIDPOINT), True),
        (-float(FLOAT32_MIDPOINT), True),
        (math.nextafter(float(FLOAT32_MIDPOINT), -math.inf), True),
        (math.nextafter(float(FLOAT32_MIDPOINT), math.inf), False),
        (-math.nextafter(float(FLOAT32_MIDPOINT), -math.inf), True),
        (-math.nextafter(float(FLOAT32_MIDPOINT), math.inf), False),
        (True, False),
        ("1.1", False),
    ],
)
def test_float32_finiteness_preserves_rounding_underflow_and_original_values(schema, graph, target, value, valid):
    path = _set_numeric_case(schema, graph, target, value)
    domain = bundle(schema, graph, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=0))

    assert result.status == ("final" if valid else "blocked")
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == ((1, 0, 2) if valid else (0, 0, 1))
    # JSON comparison also detects signed-zero, int/float, and precision changes.
    assert json.dumps(_numeric_case_value(result.graph, target)) == json.dumps(value)
    if valid:
        assert result.issues == []
        review_graph = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])["graph"]
        assert json.dumps(_numeric_case_value(review_graph, target)) == json.dumps(value)
    else:
        assert result.reason == "validation_failed"
        assert any(issue.path == path and "FLOAT" in issue.message for issue in result.issues)


@pytest.mark.parametrize("target", ["vertices", "edges"])
@pytest.mark.parametrize("cardinality", ["LIST", "SET"])
@pytest.mark.parametrize("value,valid", [([1.1, 1e-50], True), ([1.1, 1e100], False), ([1.1, -1e100], False)])
def test_float32_collection_elements_follow_the_same_validation(schema, graph, target, cardinality, value, valid):
    path = _set_numeric_case(schema, graph, target, value, cardinality=cardinality)
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}),
        chunk=CHUNK,
        options=ExtractionOptions(max_fixes=0),
    )
    assert result.status == ("final" if valid else "blocked")
    assert (result.reviews_used, result.llm_calls) == ((1, 2) if valid else (0, 1))
    assert _numeric_case_value(result.graph, target) == value
    if not valid:
        assert any(issue.path == path and "FLOAT" in issue.message for issue in result.issues)


@pytest.mark.parametrize("value", [1e100, -1e100])
def test_double_retains_large_finite_values(schema, graph, value):
    _set_numeric_case(schema, graph, "vertices", value, data_type="DOUBLE")
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []
    assert _numeric_case_value(result.graph, "vertices") == value


@pytest.mark.parametrize("target,invalid,valid", [("id", 2**64 + 1, 2**63 - 1), ("vertices", 1e100, 1.1)])
def test_numeric_overflow_can_be_repaired_then_reviewed(schema, graph, target, invalid, valid):
    path = _set_numeric_case(schema, graph, target, invalid)
    repaired = deepcopy(graph)
    _set_numeric_case(schema, repaired, target, valid)
    domain = bundle(schema, graph, repaired, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())

    assert result.status == "final" and result.issues == []
    assert _numeric_case_value(result.graph, target) == valid
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (1, 1, 3)
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert _numeric_case_value(repair_context["graph"], target) == invalid
    assert any(issue["path"] == path for issue in repair_context["issues"])
    if target == "id":
        assert repair_context["graph"]["edges"][0]["outV"] == invalid
        assert result.graph["edges"][0]["outV"] == valid


@pytest.mark.parametrize("target,invalid,replacement", [("id", 2**64 + 1, -(2**63) - 1), ("vertices", 1e100, -1e100)])
def test_numeric_repair_is_revalidated_and_keeps_latest_invalid_graph(schema, graph, target, invalid, replacement):
    path = _set_numeric_case(schema, graph, target, invalid)
    repaired = deepcopy(graph)
    _set_numeric_case(schema, repaired, target, replacement)
    result = run_chunk(bundle=bundle(schema, graph, repaired), chunk=CHUNK, options=ExtractionOptions(max_fixes=1))
    assert result.status == "blocked" and result.reason == "validation_failed"
    assert _numeric_case_value(result.graph, target) == replacement
    assert any(issue.path == path for issue in result.issues)
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 1, 2)


@pytest.mark.parametrize("target,invalid", [("id", 2**64 + 1), ("vertices", 1e100)])
def test_failed_numeric_repair_preserves_invalid_graph_and_issues(schema, graph, target, invalid):
    path = _set_numeric_case(schema, graph, target, invalid)
    result = run_chunk(bundle=bundle(schema, graph, "bad JSON"), chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "failed" and result.stage == "repair"
    assert result.reason == "repair_failed: JSONDecodeError"
    assert _numeric_case_value(result.graph, target) == invalid
    assert any(issue.path == path for issue in result.issues)
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 1, 2)


def _identity_pair(schema, graph, data_type, values):
    first = graph["vertices"][0]
    second = deepcopy(first)
    second["id"] = "second"
    second["properties"]["name"] = "Bob"
    graph["vertices"].append(second)
    if data_type == "CUSTOMIZE_UUID":
        schema["vertexlabels"][0]["id_strategy"] = data_type
        schema["vertexlabels"][0].pop("primary_keys", None)
        first["id"], second["id"] = values
        graph["edges"][0]["outV"] = values[0]
        return "vertices[2].id"
    schema["vertexlabels"][0]["primary_keys"] = ["age"]
    schema["vertexlabels"][0]["nullable_keys"].remove("age")
    schema["propertykeys"][1]["data_type"] = data_type
    first["properties"]["age"], second["properties"]["age"] = values
    return "vertices[2].properties"


@pytest.mark.parametrize(
    "first,alias",
    [
        ("a8098c1a-f86e-11da-bd1a-00112444be1e", "A8098C1A-F86E-11DA-BD1A-00112444BE1E"),
        ("a8098c1a-f86e-11da-bd1a-00112444be1e", "a8098c1af86e11dabd1a00112444be1e"),
    ],
)
def test_uuid_alias_identities_are_blocked_without_rewriting_values(schema, graph, first, alias):
    path = _identity_pair(schema, graph, "CUSTOMIZE_UUID", (first, alias))
    domain = bundle(schema, graph)
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=0))

    assert result.status == "blocked" and result.reason == "validation_failed"
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 0, 1)
    assert any(issue.path == path and "Duplicate vertex id" in issue.message for issue in result.issues)
    assert [result.graph["vertices"][i]["id"] for i in (0, 2)] == [first, alias]
    assert result.graph["edges"][0]["outV"] == first
    assert domain.validate(result.graph, CHUNK) == result.issues


@pytest.mark.parametrize(
    "data_type,values",
    [
        ("FLOAT", (1, 1.0)),
        ("FLOAT", (1.0, 1.00000001)),
        ("FLOAT", (1.0000000596046448, 1.0000001192092896)),
        ("FLOAT", (0.0, 1e-50)),
        ("FLOAT", (-0.0, -1e-50)),
        ("DOUBLE", (1, 1.0)),
        ("DOUBLE", (9007199254740992, 9007199254740993)),
        ("UUID", ("a8098c1a-f86e-11da-bd1a-00112444be1e", "A8098C1A-F86E-11DA-BD1A-00112444BE1E")),
        ("DATE", ("2024-1-1", "2024-01-01 00:00:00")),
        ("DATE", ("2024-01-01 00:00:00.1", "2024-01-01 00:00:00.100")),
        ("DATE", (0, 0)),
    ],
)
def test_primary_identity_uses_converted_values_without_rewriting_properties(schema, graph, data_type, values):
    path = _identity_pair(schema, graph, data_type, values)
    result = run_chunk(bundle=bundle(schema, graph), chunk=CHUNK, options=ExtractionOptions(max_fixes=0))

    assert result.status == "blocked" and result.reason == "validation_failed"
    assert result.reviews_used == 0 and result.llm_calls == 1
    assert any(issue.path == path and "Duplicate vertex primary key" in issue.message for issue in result.issues)
    assert json.dumps([result.graph["vertices"][i]["properties"]["age"] for i in (0, 2)]) == json.dumps(values)


@pytest.mark.parametrize(
    "data_type,values",
    [
        ("CUSTOMIZE_UUID", ("a8098c1a-f86e-11da-bd1a-00112444be1e", "a8098c1a-f86e-11da-bd1a-00112444be1f")),
        ("FLOAT", (0.0, -0.0)),
        ("DOUBLE", (0.0, -0.0)),
        ("FLOAT", (1.0, 1.0000000596046448)),
        ("DOUBLE", (1.0, 1.00000001)),
        ("TEXT", ("1", "1.0")),
        ("OBJECT", ({"value": 1}, {"value": 1.0})),
        ("DATE", ("2024-01-01 00:00:00.001", "2024-01-01 00:00:00.1")),
        ("DATE", (0, 1)),
        ("DATE", (0, "2024-01-01")),
        ("DATE", (0, "1970-01-02")),
        ("DATE", ("1969-12-31", 0)),
        ("DATE", (-1, "1970-01-01 23:59:59.999")),
        ("DATE", (-(2**63), "0001-01-01")),
        ("DATE", (2**63 - 1, "9999-12-31 23:59:59.999")),
    ],
)
def test_distinct_identity_controls_still_reach_final(schema, graph, data_type, values):
    _identity_pair(schema, graph, data_type, values)
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []
    assert result.reviews_used == 1 and result.llm_calls == 2


@pytest.mark.parametrize(
    "data_type,values,replacement",
    [
        (
            "CUSTOMIZE_UUID",
            ("a8098c1a-f86e-11da-bd1a-00112444be1e", "A8098C1A-F86E-11DA-BD1A-00112444BE1E"),
            "a8098c1a-f86e-11da-bd1a-00112444be1f",
        ),
        ("FLOAT", (1, 1.0), 2.0),
    ],
)
def test_semantic_identity_repair_is_revalidated_and_reviewed(schema, graph, data_type, values, replacement):
    path = _identity_pair(schema, graph, data_type, values)
    repaired = deepcopy(graph)
    if data_type == "CUSTOMIZE_UUID":
        repaired["vertices"][2]["id"] = replacement
    else:
        repaired["vertices"][2]["properties"]["age"] = replacement
    domain = bundle(schema, graph, repaired, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "final" and result.issues == []
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (1, 1, 3)
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert any(issue["path"] == path for issue in repair_context["issues"])
    field = "id" if data_type == "CUSTOMIZE_UUID" else "properties"
    assert repair_context["graph"]["vertices"][2][field] == graph["vertices"][2][field]


def test_repaired_semantic_duplicate_stays_blocked_and_keeps_latest_values(schema, graph):
    _identity_pair(schema, graph, "FLOAT", (1, 1.0))
    repaired = deepcopy(graph)
    repaired["vertices"][2]["properties"]["age"] = 1.00000001
    result = run_chunk(bundle=bundle(schema, graph, repaired), chunk=CHUNK, options=ExtractionOptions(max_fixes=1))
    assert result.status == "blocked" and result.reason == "validation_failed"
    assert result.graph["vertices"][2]["properties"]["age"] == 1.00000001
    assert any("Duplicate vertex primary key" in issue.message for issue in result.issues)
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == (0, 1, 2)


@pytest.mark.parametrize("strategy,vertex_id", [("CUSTOMIZE_STRING", "same"), ("CUSTOMIZE_NUMBER", 7)])
def test_global_raw_id_duplicates_across_labels_remain_invalid(schema, graph, strategy, vertex_id):
    for definition, vertex in zip(schema["vertexlabels"], graph["vertices"], strict=False):
        definition["id_strategy"] = strategy
        definition.pop("primary_keys", None)
        vertex["id"] = vertex_id
    graph["edges"] = []
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "vertices[1].id" and "Duplicate vertex id" in issue.message for issue in issues)


def test_uuid_endpoint_uses_the_label_id_type_and_keeps_original_spelling(schema, graph):
    vertex_id = "a8098c1a-f86e-11da-bd1a-00112444be1e"
    _set_uuid_case(schema, graph, "id", vertex_id)
    graph["edges"][0]["outV"] = vertex_id.upper()
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []
    assert result.graph["edges"][0]["outV"] == vertex_id.upper()


def _mixed_id_types(schema, graph):
    vertex_id = "a8098c1a-f86e-11da-bd1a-00112444be1e"
    for definition, strategy, vertex in zip(
        schema["vertexlabels"], ("CUSTOMIZE_STRING", "CUSTOMIZE_UUID"), graph["vertices"], strict=False
    ):
        definition["id_strategy"] = strategy
        definition.pop("primary_keys", None)
        vertex["id"] = vertex_id
    graph["edges"][0].update(outV=vertex_id, inV=vertex_id)
    return vertex_id


def test_string_and_uuid_ids_with_the_same_text_reference_distinct_vertices(schema, graph):
    vertex_id = _mixed_id_types(schema, graph)
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []
    assert [vertex["id"] for vertex in result.graph["vertices"]] == [vertex_id, vertex_id]
    assert result.graph["edges"][0]["outV"] == result.graph["edges"][0]["inV"] == vertex_id


def test_endpoint_cannot_resolve_an_equal_text_id_of_another_type(schema, graph):
    _mixed_id_types(schema, graph)
    graph["vertices"].pop()
    result = run_chunk(bundle=bundle(schema, graph), chunk=CHUNK, options=ExtractionOptions(max_fixes=0))
    assert result.status == "blocked" and result.reviews_used == 0
    assert any(issue.path == "edges[0].inV" for issue in result.issues)


def test_primary_key_and_custom_string_ids_still_share_the_global_string_id_scope(schema, graph):
    schema["vertexlabels"][1]["id_strategy"] = "CUSTOMIZE_STRING"
    schema["vertexlabels"][1].pop("primary_keys")
    graph["vertices"][1]["id"] = "1:Alice"
    graph["edges"][0]["inV"] = "1:Alice"
    issues = bundle(schema).validate(graph, CHUNK)
    assert any(issue.path == "vertices[1].id" and "Duplicate vertex id" in issue.message for issue in issues)


@pytest.mark.parametrize("fixed", [False, True])
def test_uuid_identity_collision_across_labels_is_repaired_and_revalidated(schema, graph, fixed):
    vertex_id = _mixed_id_types(schema, graph)
    schema["vertexlabels"][0]["id_strategy"] = "CUSTOMIZE_UUID"
    graph["vertices"][1]["id"] = vertex_id.upper()
    graph["edges"][0]["inV"] = vertex_id.upper()
    repaired = deepcopy(graph)
    replacement = "a8098c1a-f86e-11da-bd1a-00112444be1f" if fixed else vertex_id.replace("-", "")
    repaired["vertices"][1]["id"] = repaired["edges"][0]["inV"] = replacement
    domain = bundle(schema, graph, repaired, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=1))
    assert result.status == ("final" if fixed else "blocked")
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == ((1, 1, 3) if fixed else (0, 1, 2))
    assert result.graph["vertices"][1]["id"] == replacement
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert repair_context["graph"]["vertices"][1]["id"] == vertex_id.upper()
    assert any(issue["path"] == "vertices[1].id" for issue in repair_context["issues"])
    if not fixed:
        assert any(issue.path == "vertices[1].id" and "Duplicate" in issue.message for issue in result.issues)


@pytest.mark.parametrize(
    "date_count,different_other_key,values",
    [
        (1, False, (0, "1970-01-01 00:00:00")),
        (2, False, (0, "1970-01-01 00:00:00")),
        (1, True, (0, "1970-01-01 00:00:00")),
        (2, True, (0, "1970-01-01 00:00:00")),
        (1, False, (0, "1970-01-01 23:59:59.999")),
        (1, False, (0, "1969-12-31 00:00:00.001")),
        (1, False, (-1, "1969-12-31 23:59:59.999")),
        (1, False, (-62135596800000, "0001-01-01")),
        (1, False, (253402300799999, "9999-12-31 23:59:59.999")),
    ],
)
def test_date_primary_representation_mixing_requires_resolvable_identity(
    schema, graph, date_count, different_other_key, values
):
    _identity_pair(schema, graph, "DATE", values)
    if date_count == 2:
        schema["vertexlabels"][0]["properties"].append("second_date")
        schema["vertexlabels"][0]["primary_keys"].append("second_date")
        schema["propertykeys"].append({"name": "second_date", "data_type": "DATE", "cardinality": "SINGLE"})
        graph["vertices"][0]["properties"]["second_date"] = 0
        graph["vertices"][2]["properties"]["second_date"] = "1970-01-01"
    if different_other_key:
        schema["vertexlabels"][0]["primary_keys"].insert(0, "name")
    domain = bundle(schema, graph, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=0))
    assert result.status == ("final" if different_other_key else "blocked")
    assert (result.reviews_used, result.llm_calls) == ((1, 2) if different_other_key else (0, 1))
    if not different_other_key:
        assert any(
            issue.path == "vertices[2].properties.age" and "Ambiguous DATE" in issue.message for issue in result.issues
        )
        assert domain.validate(result.graph, CHUNK) == result.issues
    assert [result.graph["vertices"][i]["properties"]["age"] for i in (0, 2)] == list(values)


@pytest.mark.parametrize("other_values", [(1, 2), (0, "1970-01-02")])
def test_known_unequal_date_column_disambiguates_other_mixed_date_columns(schema, graph, other_values):
    _identity_pair(schema, graph, "DATE", (0, "1970-01-01 00:00:00"))
    schema["vertexlabels"][0]["properties"].append("second_date")
    schema["vertexlabels"][0]["primary_keys"].append("second_date")
    schema["propertykeys"].append({"name": "second_date", "data_type": "DATE", "cardinality": "SINGLE"})
    graph["vertices"][0]["properties"]["second_date"] = other_values[0]
    graph["vertices"][2]["properties"]["second_date"] = other_values[1]
    result = run_chunk(
        bundle=bundle(schema, graph, {"decision": "pass", "issues": []}), chunk=CHUNK, options=ExtractionOptions()
    )
    assert result.status == "final" and result.issues == []


@pytest.mark.parametrize("replacement,final", [(1, True), ("1970-01-01 05:00:00", False), ("2024-01-01", True)])
def test_mixed_date_primary_keys_can_be_repaired_and_must_be_revalidated(schema, graph, replacement, final):
    _identity_pair(schema, graph, "DATE", (0, "1970-01-01"))
    repaired = deepcopy(graph)
    repaired["vertices"][2]["properties"]["age"] = replacement
    domain = bundle(schema, graph, repaired, {"decision": "pass", "issues": []})
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(max_fixes=1))
    assert result.status == ("final" if final else "blocked")
    assert (result.reviews_used, result.fixes_used, result.llm_calls) == ((1, 1, 3) if final else (0, 1, 2))
    assert result.graph["vertices"][2]["properties"]["age"] == replacement
    repair_context = json.loads(domain.llm.prompts[1].split("\n## Input\n")[1])
    assert repair_context["graph"]["vertices"][2]["properties"]["age"] == "1970-01-01"
    assert any("Ambiguous DATE" in issue["message"] for issue in repair_context["issues"])


@pytest.mark.parametrize("asynchronous", [False, True])
def test_injected_prompts_and_business_validator_are_used_after_repair(schema, graph, asynchronous):
    repaired = deepcopy(graph)
    repaired["vertices"][0]["properties"]["age"] = 31
    calls = []

    def business_rule(current_graph, current_schema, text):
        assert current_schema == schema and current_schema is not schema
        assert text == CHUNK.text
        assert current_graph["vertices"][0]["id"] == "1:Alice"
        age = current_graph["vertices"][0]["properties"]["age"]
        calls.append(age)
        return [Issue("vertices[0].properties.age", "age must be 31", text)] if age != 31 else []

    class Model(ScriptedLLM):
        def generate(self, *, prompt):
            assert not asynchronous, "The async bundle must not fall back to synchronous model calls"
            return super().generate(prompt=prompt)

        async def agenerate(self, *, prompt):
            assert asynchronous
            await asyncio.sleep(0)
            return super().generate(prompt=prompt)

    model = Model(graph, repaired, {"decision": "pass", "issues": []})
    domain = PropertyGraphBundle(
        llm=model,
        schema=schema,
        prompts=GraphPrompts(extract="extract marker", review="review marker", repair="repair marker"),
        validators=[business_rule],
    )
    kwargs = {"bundle": domain, "chunk": CHUNK, "options": ExtractionOptions()}
    result = asyncio.run(arun_chunk(**kwargs)) if asynchronous else run_chunk(**kwargs)
    assert result.status == "final" and result.issues == []
    assert calls == [30, 31]
    assert (result.llm_calls, result.fixes_used, result.reviews_used) == (3, 1, 1)
    assert model.prompts[0].startswith("extract marker")
    assert model.prompts[1].startswith("repair marker")
    assert model.prompts[2].startswith("review marker")
    repair_input = json.loads(model.prompts[1].split("\n## Input\n")[1])
    assert repair_input["issues"] == [
        {"path": "vertices[0].properties.age", "message": "age must be 31", "evidence": CHUNK.text}
    ]


def test_business_validation_cannot_be_bypassed_by_repair(schema, graph):
    calls = []

    def never_valid(current_graph, current_schema, text):
        calls.append(current_graph)
        return [Issue("vertices", "required business evidence missing")]

    domain = PropertyGraphBundle(llm=ScriptedLLM(graph, graph), schema=schema, validators=[never_valid])
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "blocked"
    assert len(calls) == 2
    assert result.llm_calls == 2 and result.reviews_used == 0
    assert result.issues == [Issue("vertices", "required business evidence missing")]


def test_business_rules_append_to_base_validation_issues(schema, graph):
    graph["vertices"][0]["properties"]["age"] = "wrong type"
    domain = PropertyGraphBundle(
        llm=ScriptedLLM(graph),
        schema=schema,
        validators=[lambda *_: [Issue("vertices", "business constraint")]],
    )
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions(), review=False)
    assert result.status == "blocked"
    assert any("data type INT" in issue.message for issue in result.issues)
    assert result.issues[-1] == Issue("vertices", "business constraint")


@pytest.mark.parametrize("invalid_result", [None, "problem", ["problem"], (Issue("vertices", "problem"),)])
def test_invalid_validator_contract_is_a_validate_failure(schema, graph, invalid_result):
    domain = PropertyGraphBundle(llm=ScriptedLLM(graph), schema=schema, validators=[lambda *_: invalid_result])
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "failed" and result.stage == "validate"
    assert result.reason == "validate_failed: TypeError"
    assert result.graph is not None and result.llm_calls == 1


def test_example_prompt_overrides_only_extraction_prompt(schema, graph):
    model = ScriptedLLM(graph, {"decision": "pass", "issues": []})
    domain = PropertyGraphBundle(
        llm=model,
        schema=schema,
        example_prompt="custom extraction",
        prompts=GraphPrompts(extract="unused", review="custom review", repair="custom repair"),
    )
    result = run_chunk(bundle=domain, chunk=CHUNK, options=ExtractionOptions())
    assert result.status == "final"
    assert model.prompts[0].startswith("custom extraction")
    assert model.prompts[1].startswith("custom review")
