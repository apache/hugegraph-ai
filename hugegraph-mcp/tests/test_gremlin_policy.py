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

"""Tests for GremlinPolicy (Milestone 3)."""

from hugegraph_mcp.gremlin_policy import (
    GremlinDecision,
    GremlinPolicy,
    check_gremlin_read,
    gremlin_cost_warnings,
)


def test_safe_query_returns_allowed():
    decision = check_gremlin_read("g.V().limit(10)")

    assert decision.allowed is True
    assert decision.classification == "safe"
    assert decision.error_type is None
    assert decision.suggestion is None


def test_unsafe_query_returns_blocked():
    decision = check_gremlin_read("g.addV('person')")

    assert decision.allowed is False
    assert decision.classification == "unsafe"
    assert decision.error_type == "UNSAFE_GREMLIN"
    assert "write" in decision.reason.lower()


def test_uncertain_query_returns_blocked():
    decision = check_gremlin_read("g.V().unknownStep()")

    assert decision.allowed is False
    assert decision.classification == "uncertain"
    assert decision.error_type == "UNSAFE_GREMLIN"
    assert "ambiguous" in decision.reason.lower() or "unknown" in decision.reason.lower()


def test_decision_is_frozen_dataclass():
    decision = check_gremlin_read("g.V().count()")

    assert isinstance(decision, GremlinDecision)
    try:
        decision.allowed = False
        raise AssertionError("Should be frozen")
    except AttributeError:
        pass


def test_policy_class_instance():
    policy = GremlinPolicy()

    safe = policy.check_read("g.V().count()")
    assert safe.allowed is True

    unsafe = policy.check_read("g.V().drop()")
    assert unsafe.allowed is False

    uncertain = policy.check_read("g.V().map { it }")
    assert uncertain.allowed is False


def test_newly_denied_steps_as_unsafe():
    for step in ["sideEffect", "io", "call", "program"]:
        decision = check_gremlin_read(f"g.V().{step}('x')")
        assert decision.allowed is False, f"Expected blocked: {step}"
        assert decision.classification == "unsafe"


def test_accumulator_steps_are_read_only():
    for step in ["sack", "store", "aggregate", "cap"]:
        decision = check_gremlin_read(f"g.V().{step}('x')")
        assert decision.allowed is True, f"Expected allowed: {step}"
        assert decision.classification == "safe"


def test_tinkerpop_read_steps_are_safe():
    for query in [
        "g.V().hasNot('age')",
        "g.V().hasKey('name')",
        "g.V().hasValue('Alice')",
        "g.V().propertyMap()",
        "g.V().filter(out('knows'))",
        "g.V().choose(has('age'), values('name'), values('id'))",
        "g.V().map(values('name'))",
        "g.V().flatMap(out('knows'))",
        "g.V().aggregate('x').cap('x')",
        "g.V().store('x').cap('x')",
        "g.V().sack()",
        "g.V().math('_ + 1')",
        "g.V().repeat(out()).times(2).loops()",
        "g.V().barrier()",
        "g.V().tree()",
        "g.V().branch(values('name')).option('a', constant(1))",
        "g.V().coin(0.5)",
        "g.V().element()",
        "g.V().properties().key()",
        "g.V().properties().value()",
        "g.V().path().from('a').to('b')",
        "g.V().path().with('x')",
        "g.V().timeLimit(100)",
        "g.V().inject(1)",
        "g.V().index()",
        "g.V().subgraph('sg')",
        "g.V().pageRank()",
        "g.V().peerPressure()",
        "g.V().connectedComponent()",
        "g.V().shortestPath()",
        "g.V().values('name').all(eq('a'))",
        "g.V().values('name').any(eq('a'))",
        "g.V().values('name').asBool()",
        "g.V().values('name').asDate()",
        "g.V().values('name').asNumber()",
        "g.V().values('name').asString()",
        "g.V().values('name').combine('x')",
        "g.V().values('name').concat('x')",
        "g.V().values('name').conjoin('x')",
        "g.V().values('name').dateAdd(DT.day, 1)",
        "g.V().values('name').dateDiff(DT.day, 1)",
        "g.V().values('name').difference('x')",
        "g.V().values('name').discard('x')",
        "g.V().values('name').disjunct('x')",
        "g.V().values('name').format('x')",
        "g.V().values('name').intersect('x')",
        "g.V().values('name').length()",
        "g.V().values('name').lTrim()",
        "g.V().values('name').merge('x')",
        "g.V().values('name').none()",
        "g.V().values('name').product('x')",
        "g.V().values('name').replace('a', 'b')",
        "g.V().values('name').reverse()",
        "g.V().values('name').rTrim()",
        "g.V().values('name').split(',')",
        "g.V().values('name').substring(0, 1)",
        "g.V().values('name').toLower()",
        "g.V().values('name').toUpper()",
        "g.V().values('name').trim()",
        "g.V().select(Pop.first, 'name')",
        "g.V().select(Pop.last, 'name')",
        "g.V().select(Pop.all, 'name')",
        "g.V().select(Pop.mixed, 'name')",
        "g.V().select(first, 'name')",
        "g.V().select(last, 'name')",
        "g.V().match(__.as('a').out('knows').as('b')).select('a', 'b')",
        "g.V().has(T.label, 'person')",
        "g.V().has('age', P.gt(30))",
        "g.V().order().by('age', Order.desc)",
        "g.V().order().by(shuffle)",
        "g.V().count(local)",
        "g.V().count(Scope.local)",
        "g.V().valueMap().select(Column.keys)",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is True, query
        assert decision.classification == "safe", query


def test_bare_identifier_wrapped_in_parentheses_is_uncertain():
    decision = check_gremlin_read("g.V().has('age', (secret_token))")

    assert decision.allowed is False
    assert decision.classification == "uncertain"


def test_bare_identifier_nested_in_function_call_is_uncertain():
    decision = check_gremlin_read("g.V().has('age', coalesce(secret_token))")

    assert decision.allowed is False
    assert decision.classification == "uncertain"


def test_quoted_or_dynamic_members_are_uncertain():
    for query in [
        "g.V().'drop'().'iterate'()",
        'g.V()."property"(\'flag\', true)."iterate"()',
        "g.V().('drop')()",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, f"Expected blocked: {query}"
        assert decision.classification == "uncertain"


def test_allowed_literal_tokens_remain_safe():
    for query in [
        "g.V().has('active', true)",
        "g.V().has('active', false)",
        "g.V().has('deleted_at', null)",
    ]:
        decision = check_gremlin_read(query)
        assert decision.allowed is True, f"Expected allowed: {query}"


def test_groovy_numeric_literals_are_safe():
    for query in [
        "g.V().has('weight', 1e3)",
        "g.V().has('weight', 1.5e-3)",
        "g.V().limit(123L)",
        "g.V().range(0, 2L)",
        "g.V().has('mask', 0xFF)",
        "g.V().has('mask', 0b1010)",
        "g.V().has('count', 1_000)",
        "g.V().has('ratio', 1.5f)",
        "g.V().has('ratio', 2d)",
        "g.V().has('big', 10G)",
    ]:
        decision = check_gremlin_read(query)
        assert decision.allowed is True, f"Expected allowed: {query}"
        assert decision.classification == "safe", query


def test_malformed_numeric_literals_stay_uncertain():
    for query in [
        "g.V().has('weight', 1e)",
        "g.V().has('weight', 1e3abc)",
        "g.V().has('weight', 1e3Lfoo)",
        "g.V().has('weight', 0x)",
        "g.V().has('weight', 1__0)",
    ]:
        decision = check_gremlin_read(query)
        assert decision.allowed is False, query
        assert decision.classification == "uncertain", query


def test_mutation_after_numeric_literal_is_unsafe():
    decision = check_gremlin_read("g.V().has('weight', 1e3).drop()")

    assert decision.allowed is False
    assert decision.classification == "unsafe"


def test_edge_endpoint_where_traversal_is_safe():
    decision = check_gremlin_read(
        "g.V().hasLabel('person').has('name','Alice')"
        ".outE('knows').where(inV().hasLabel('person').has('name','Bob')).count()"
    )

    assert decision.allowed is True
    assert decision.classification == "safe"


def test_comments_cannot_hide_write_steps():
    for query in [
        "g.V().drop/**/()",
        "g.V().drop//\n()",
        "g.V().drop /* */ ()",
        "g.V().addV/**/('pwned')",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, query
        assert decision.classification == "unsafe", query


def test_comments_inside_strings_are_not_lexed_as_comments():
    for query in [
        "g.V().has('note', '/* not a comment */').limit(1)",
        "g.V().has('url', 'https://example.test//path').limit(1)",
        "g.V().has('quote', 'escaped \\' // text').limit(1)",
        "g.V().has('note', '''/* not a comment */''').limit(1)",
        "g./**/V/**/()./**/has('name', 'Alice')",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is True, query
        assert decision.classification == "safe", query


def test_incomplete_or_unexplained_lexical_structure_is_uncertain():
    for query in [
        "g.V().count() /* unterminated",
        "g.V().count() /* outer /* inner */",
        "g.V().count(/* outer /* drop() */ */)",
        "g.V().has('name', 'unterminated)",
        "g.V().has('name', 'line\nbreak')",
        "g.V().count() / stray",
        "g.V().count().",
        "g.V()count()",
        "g.V()true",
        "g.V().count()/**/42",
        "g.V().count()/* comment */()",
        "g.V(:).count()",
        "g.V().has('x', :::)",
        "g.V().count(),",
        "g.V().has(,'name')",
        "g.V().has('name', true,)",
        "g.V().has('name', [1:])",
        "g.V().dr/**/op()",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, query
        assert decision.classification == "uncertain", query


def test_interpolated_strings_are_not_treated_as_static_literals():
    for query in [
        'g.V().has("name", "${dynamic}")',
        'g.V().has("name", "#{dynamic}")',
        'g.V().has("name", "prefix -> suffix")',
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, query
        assert decision.classification == "uncertain", query


def test_bare_dollar_interpolation_in_gstrings_is_uncertain():
    for query in [
        'g.V().has("name", "$name")',
        'g.V().has("name", "$a.b")',
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, query
        assert decision.classification == "uncertain", query


def test_dollar_in_single_quoted_string_is_not_interpolated():
    decision = check_gremlin_read("g.V().has('name', '$literal')")

    assert decision.allowed is True
    assert decision.classification == "safe"


_GROOVY_APOS = chr(92) + "u0027"
_GROOVY_STAR = chr(92) + "u002a"
_GROOVY_A = chr(92) + "u0041"


def test_groovy_unicode_escapes_are_uncertain():
    for query in [
        f"g.V().has('name','x{_GROOVY_APOS}).drop()//')",
        f"g.V() /* {_GROOVY_STAR}/.drop()// */",
        f"g.V().has('name','{_GROOVY_A}')",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is False, query
        assert decision.classification == "uncertain", query


def test_gremlin_cost_warnings_bounded_limit_query_is_empty():
    assert gremlin_cost_warnings("g.V().limit(10)") == []


def test_gremlin_cost_warnings_count_query_is_empty():
    assert gremlin_cost_warnings("g.V().count()") == []


def test_gremlin_cost_warnings_unbounded_query_mentions_limit():
    warnings = gremlin_cost_warnings("g.V()")

    assert warnings
    assert any("limit" in warning for warning in warnings)


def test_gremlin_cost_warnings_repeat_without_times():
    warnings = gremlin_cost_warnings("g.V().repeat(out())")

    assert any("repeat" in warning and "times" in warning for warning in warnings)


def test_gremlin_cost_warnings_repeat_times_exceeds_threshold(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES", "10")

    warnings = gremlin_cost_warnings("g.V().repeat(out()).times(100).limit(10)")

    assert any("depth" in warning or "maximum" in warning for warning in warnings)


def test_gremlin_cost_warnings_accepts_numeric_depth_forms(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES", "10")
    for depth in ["100", "100L", "0x64", "0b1100100", "1_00", "1e2", "100.0"]:
        warnings = gremlin_cost_warnings(f"g.V().repeat(out()).times({depth}).limit(10)")

        assert any("depth" in warning or "maximum" in warning for warning in warnings), depth


def test_gremlin_cost_warnings_allows_depth_at_threshold(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES", "10")
    for depth in ["10", "10L", "0xA", "1_0"]:
        warnings = gremlin_cost_warnings(f"g.V().repeat(out()).times({depth}).limit(10)")

        assert not any("depth" in warning for warning in warnings), depth


def test_gremlin_cost_warnings_uses_groovy_octal_depths(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES", "10")
    for depth in ["011", "012"]:
        warnings = gremlin_cost_warnings(f"g.V().repeat(out()).times({depth}).limit(10)")

        assert not any("depth" in warning for warning in warnings), depth

    warnings = gremlin_cost_warnings("g.V().repeat(out()).times(013).limit(10)")
    assert any("depth" in warning or "maximum" in warning for warning in warnings)

    warnings = gremlin_cost_warnings("g.V().repeat(out()).times(08).limit(10)")
    assert any("interpreted" in warning for warning in warnings)


def test_gremlin_cost_warnings_warns_when_depth_cannot_be_interpreted(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES", "10")

    warnings = gremlin_cost_warnings("g.V().repeat(out()).times(depth).limit(10)")

    assert any("interpreted" in warning for warning in warnings)


def test_gremlin_cost_warnings_group_with_limit_is_not_heavy_warning():
    warnings = gremlin_cost_warnings('g.V().group().by("name").limit(5)')

    assert not any("Heavy step" in warning for warning in warnings)


def test_gremlin_cost_warnings_group_without_limit_is_heavy_warning():
    warnings = gremlin_cost_warnings("g.V().group()")

    assert any("Heavy step" in warning for warning in warnings)


def test_text_predicates_and_with_options_are_safe():
    queries = [
        "g.V().has('name', containing('x'))",
        "g.V().has('name', startingWith('x'))",
        "g.V().has('name', endingWith('x'))",
        "g.V().has('name', regex('x'))",
        "g.V().has('name', notContaining('x'))",
        "g.V().has('name', notStartingWith('x'))",
        "g.V().has('name', notEndingWith('x'))",
        "g.V().has('name', notRegex('x'))",
        "g.V().has('name', TextP.containing('x'))",
        "g.V().has('name', TextP.startingWith('x'))",
        "g.V().has('name', TextP.endingWith('x'))",
        "g.V().has('name', TextP.regex('x'))",
        "g.V().has('name', TextP.notContaining('x'))",
        "g.V().has('name', TextP.notStartingWith('x'))",
        "g.V().has('name', TextP.notEndingWith('x'))",
        "g.V().has('name', TextP.notRegex('x'))",
        "g.V().valueMap().with(WithOptions.tokens)",
        "g.V().valueMap().with(WithOptions.all)",
    ]
    for query in queries:
        decision = check_gremlin_read(query)

        assert decision.allowed is True, query
        assert decision.classification == "safe", query


def test_text_contains_predicate_is_safe():
    for query in [
        "g.V().has('address', Text.contains('building'))",
        "g.V().has('address', contains('building'))",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is True, query
        assert decision.classification == "safe", query


def test_enum_date_direction_and_toe_forms_are_safe():
    for query in [
        "g.V().values('name').dateAdd(DT.day, 1)",
        "g.V().values('name').dateAdd(DT.hour, 1)",
        "g.V().values('name').dateDiff(DT.day, 1)",
        "g.V().choose(has('age')).option(none, constant(1))",
        "g.V().choose(has('age')).option(Pick.none, constant(1))",
        "g.V().outE().toE(Direction.OUT, 'knows')",
        "g.V().toV(Direction.OUT, 'knows')",
        "g.V().toE(Direction.IN, 'knows')",
        "g.V().toV(Direction.BOTH, 'knows')",
    ]:
        decision = check_gremlin_read(query)

        assert decision.allowed is True, query
        assert decision.classification == "safe", query
