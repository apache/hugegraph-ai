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

"""GremlinPolicy — 统一的 Gremlin 安全策略层。

所有 MCP Gremlin 读执行路径通过 GremlinPolicy.check_read() 做安全检查。
返回结构化决策，包含 allowed、classification、reason、error_type、suggestion。

本模块同时拥有 Gremlin 安全分类器的实现（原 gremlin_safety.py）。
gremlin_safety.py 保留为兼容 wrapper，重新导出公共 API。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

GremlinClassification = Literal["safe", "unsafe", "uncertain"]
GremlinSafety = GremlinClassification  # Compatibility alias.

# ========== Classifier constants ==========

_DYNAMIC_MARKERS = ("${", "#{", "->")
# Groovy expands unicode escapes before lexing, so ``'`` can close a
# string/comment and expose a following mutation to the server while the raw
# token scanner still sees it as literal text.
_UNICODE_ESCAPE = re.compile(r"\\u+[0-9a-fA-F]{4}")
# Supported Groovy numeric literal forms: decimal, hex, binary, scientific
# notation, digit separators, and numeric type suffixes (long, float, double,
# BigDecimal, BigInteger, Integer).  Unknown forms remain separate tokens and
# are rejected by the adjacency check.
_GROOVY_NUMBER = re.compile(
    r"""
    (?:
        0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*[lLgG]?
      | 0[bB][01](?:_?[01])*[lLgG]?
      | \d(?:_?\d)*(?:\.\d(?:_?\d)*)?(?:[eE][+-]?\d(?:_?\d)*)?[fFdDlLgGiI]?
    )
    """,
    re.VERBOSE,
)
_MAX_REPEAT_TIMES = 10
_ALLOWED_ARG_TOKENS = {"true", "false", "null", "asc", "desc"}
# TinkerPop enum constants can appear as bare statically imported names or as
# members of ``T``/``P``/``Pop``/``Order``/``Scope``/``Column``.  Only read-only
# enum members are accepted; an unknown member (for example ``P.drop``) stays
# uncertain.
_ALLOWED_BARE_ENUM_TOKENS = frozenset(
    {
        "label",
        "id",
        "key",
        "value",
        "keys",
        "values",
        "local",
        "global",
        "first",
        "last",
        "all",
        "mixed",
        "shuffle",
        "none",
    }
)
_ENUM_NAMESPACE_MEMBERS = {
    "t": frozenset({"label", "id", "key", "value"}),
    "p": frozenset(
        {
            "eq",
            "neq",
            "lt",
            "lte",
            "gt",
            "gte",
            "within",
            "without",
            "between",
            "inside",
            "outside",
            "startingwith",
            "endingwith",
            "containing",
            "textcontains",
            "textstartswith",
            "textendswith",
            "regex",
            "not",
        }
    ),
    "pop": frozenset({"first", "last", "all", "mixed"}),
    "order": frozenset({"asc", "desc", "shuffle"}),
    "scope": frozenset({"local", "global"}),
    "column": frozenset({"keys", "values"}),
    "textp": frozenset(
        {
            "containing",
            "notcontaining",
            "startingwith",
            "notstartingwith",
            "endingwith",
            "notendingwith",
            "regex",
            "notregex",
        }
    ),
    "withoptions": frozenset({"tokens", "none", "ids", "labels", "keys", "values", "all", "indexer", "list", "map"}),
    "text": frozenset({"contains"}),
    "dt": frozenset({"second", "minute", "hour", "day"}),
    "pick": frozenset({"any", "none", "unproductive"}),
    "direction": frozenset({"out", "in", "both", "proper", "from", "to"}),
}
_WRITE_METHODS = {
    "addv",
    "adde",
    "drop",
    "dropv",
    "drope",
    "remove",
    "clear",
    "sideeffect",
    "io",
    "call",
    "program",
    "mergev",
    "mergee",
}
_READ_METHODS = {
    "v",
    "e",
    "count",
    "limit",
    "range",
    "has",
    "haslabel",
    "hasid",
    "haskey",
    "hasvalue",
    "hasnot",
    "values",
    "valuemap",
    "propertymap",
    "elementmap",
    "id",
    "label",
    "key",
    "value",
    "keys",
    "properties",
    "element",
    "out",
    "in",
    "both",
    "oute",
    "ine",
    "bothe",
    "outv",
    "inv",
    "bothv",
    "otherv",
    "path",
    "simplepath",
    "cyclicpath",
    "tree",
    "where",
    "not",
    "and",
    "or",
    "filter",
    "is",
    "coin",
    "dedup",
    "sample",
    "order",
    "by",
    "group",
    "groupcount",
    "sum",
    "max",
    "min",
    "mean",
    "aggregate",
    "store",
    "sack",
    "cap",
    "fold",
    "unfold",
    "project",
    "match",
    "skip",
    "tail",
    "math",
    "format",
    "choose",
    "option",
    "branch",
    "union",
    "coalesce",
    "optional",
    "local",
    "repeat",
    "times",
    "until",
    "emit",
    "loops",
    "barrier",
    "map",
    "flatmap",
    "identity",
    "constant",
    "as",
    "select",
    "from",
    "to",
    "toe",
    "tov",
    "with",
    "timelimit",
    "tolist",
    "toset",
    "next",
    "hasnext",
    "explain",
    "profile",
    "inject",
    "index",
    "subgraph",
    "pagerank",
    "peerpressure",
    "connectedcomponent",
    "shortestpath",
    "all",
    "any",
    "asbool",
    "asdate",
    "asnumber",
    "asstring",
    "combine",
    "concat",
    "conjoin",
    "dateadd",
    "datediff",
    "difference",
    "discard",
    "disjunct",
    "intersect",
    "length",
    "ltrim",
    "merge",
    "none",
    "product",
    "replace",
    "reverse",
    "rtrim",
    "split",
    "substring",
    "tolower",
    "toupper",
    "trim",
    # Predicates are pure value filters and only appear as call arguments.
    "containing",
    "lt",
    "lte",
    "gt",
    "gte",
    "eq",
    "neq",
    "within",
    "without",
    "between",
    "inside",
    "outside",
    "startingwith",
    "endingwith",
    "textcontains",
    "textstartswith",
    "textendswith",
    "regex",
    "notcontaining",
    "notstartingwith",
    "notendingwith",
    "notregex",
    "contains",
}
_ANONYMOUS_READ_METHODS = frozenset(_READ_METHODS)


@dataclass(frozen=True)
class _GremlinToken:
    """A token produced by the conservative Gremlin scanner."""

    kind: Literal["identifier", "number", "string", "punctuation", "unknown"]
    value: str
    start: int = 0
    end: int = 0


@dataclass(frozen=True)
class _GremlinLexResult:
    tokens: tuple[_GremlinToken, ...]
    valid: bool
    normalized: str


@dataclass(frozen=True)
class _GremlinTokenAnalysis:
    method_names: tuple[str, ...]
    has_write_method: bool
    uncertain: bool


_SAFE_PUNCTUATION = frozenset(".(),[]:-")
_OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}
_CLOSE_TO_OPEN = {value: key for key, value in _OPEN_TO_CLOSE.items()}


def _is_identifier_start(char: str) -> bool:
    return char == "_" or (char.isascii() and char.isalpha())


def _is_identifier_part(char: str) -> bool:
    return _is_identifier_start(char) or (char.isascii() and char.isdigit())


def _append_masked(normalized: list[str], source: str) -> None:
    """Mask comments/string contents while retaining line structure."""

    normalized.extend("\n" if char == "\n" else " " for char in source)


def _consume_quoted(query: str, start: int) -> int | None:
    """Return the first offset after a quoted literal, or None if incomplete."""

    quote = query[start]
    triple = query.startswith(quote * 3, start)
    index = start + (3 if triple else 1)
    length = len(query)

    while index < length:
        char = query[index]
        if char == "\\":
            # A trailing escape cannot be a complete Groovy string.
            if index + 1 >= length:
                return None
            index += 2
            continue
        if triple:
            if query.startswith(quote * 3, index):
                return index + 3
        elif char == quote:
            return index + 1
        elif char in "\r\n":
            # Single/double quoted Groovy strings are not multiline; callers
            # should not let a malformed literal hide code on the next line.
            return None
        index += 1

    return None


def _lex_gremlin_query(query: str) -> _GremlinLexResult:
    """Tokenize strings/comments and code in one pass.

    This is deliberately a small safety scanner, not a Groovy parser.  It only
    needs to establish that every visible member is a known call and that no
    lexical structure is incomplete.  Unknown syntax is retained as an
    ``unknown`` token so callers can fail closed instead of silently dropping it.
    """

    tokens: list[_GremlinToken] = []
    normalized: list[str] = []
    index = 0
    length = len(query)
    valid = True

    while index < length:
        char = query[index]

        if char.isspace():
            normalized.append(char)
            index += 1
            continue

        # Groovy line and block comments are recognized outside strings only.
        if char == "/" and index + 1 < length and query[index + 1] == "/":
            start = index
            index += 2
            while index < length and query[index] not in "\r\n":
                index += 1
            _append_masked(normalized, query[start:index])
            continue
        if char == "/" and index + 1 < length and query[index + 1] == "*":
            start = index
            end = query.find("*/", index + 2)
            if end < 0:
                _append_masked(normalized, query[start:])
                valid = False
                break
            # Groovy block comments are not nestable.  Treat a nested opener
            # as ambiguous instead of allowing its apparent inner close to
            # swallow executable tokens (for example ``/* /* */ drop()``).
            if "/*" in query[index + 2 : end]:
                _append_masked(normalized, query[start:])
                valid = False
                break
            index = end + 2
            _append_masked(normalized, query[start:index])
            continue

        if char in {"'", '"'}:
            start = index
            end = _consume_quoted(query, index)
            if end is None:
                _append_masked(normalized, query[start:])
                valid = False
                break
            tokens.append(_GremlinToken("string", query[start:end], start, end))
            # Keep delimiters in the normalized form for compatibility with
            # cost-warning callers, but never expose literal contents as code.
            delimiter_length = 3 if query.startswith(char * 3, start) else 1
            normalized.extend(query[start : start + delimiter_length])
            _append_masked(
                normalized,
                query[start + delimiter_length : end - delimiter_length],
            )
            normalized.extend(query[end - delimiter_length : end])
            index = end
            continue

        if _is_identifier_start(char):
            start = index
            index += 1
            while index < length and _is_identifier_part(query[index]):
                index += 1
            value = query[start:index]
            tokens.append(_GremlinToken("identifier", value, start, index))
            normalized.extend(value)
            continue

        if char.isascii() and char.isdigit():
            start = index
            match = _GROOVY_NUMBER.match(query, index)
            end = match.end() if match is not None else index + 1
            value = query[start:end]
            tokens.append(_GremlinToken("number", value, start, end))
            normalized.extend(value)
            index = end
            continue

        if char in _SAFE_PUNCTUATION:
            tokens.append(_GremlinToken("punctuation", char, index, index + 1))
            normalized.append(char)
            index += 1
            continue

        # Keep operators, interpolation markers, slashy literals, and unicode
        # syntax visible.  The analyzer will reject them as unexplained rather
        # than allowing a failed extraction to become ``safe``.
        tokens.append(_GremlinToken("unknown", char, index, index + 1))
        normalized.append(char)
        index += 1

    return _GremlinLexResult(tuple(tokens), valid, "".join(normalized))


def _has_invalid_token_adjacency(tokens: tuple[_GremlinToken, ...]) -> bool:
    """Reject token sequences that cannot be explained by the small grammar.

    The scanner deliberately does not parse Groovy expressions.  It must still
    avoid treating a literal left behind after a traversal (for example
    ``g.V()true``) as an innocuous argument.  Checking delimiter/value
    boundaries closes that fail-open gap while preserving ordinary traversal
    arguments, lists, and maps.
    """

    closers = set(_CLOSE_TO_OPEN)
    value_kinds = {"identifier", "number", "string"}
    stack: list[str] = []
    for index in range(1, len(tokens)):
        previous = tokens[index - 1]
        current = tokens[index]
        previous_value = previous.value
        current_value = current.value

        # A completed expression may continue only as a traversal member,
        # an enclosing delimiter, or a comma-separated outer argument.
        if previous_value in closers and current_value not in {
            ".",
            ",",
            ")",
            "]",
            "}",
        }:
            return True

        # Adjacent values (including a value followed by a new call/index
        # delimiter) indicate a missing comma/operator.  Operators are kept
        # out of the safe punctuation set, so they remain uncertain elsewhere.
        if (
            (
                previous.kind in {"number", "string"}
                and (current.kind in value_kinds or current_value in {"(", "[", "{"})
            )
            or (previous.kind == "identifier" and current.kind in value_kinds)
            or (
                previous.kind == "identifier"
                and previous.value.lower() in _ALLOWED_ARG_TOKENS
                and current_value in {"(", "[", "{"}
            )
        ):
            return True
        if previous.kind == "identifier" and current.kind == "identifier":
            return True

        # Commas and map colons only have meaning inside an argument/list/map
        # delimiter.  A separator cannot start or end a value; rejecting these
        # malformed boundaries prevents punctuation-only residual source from
        # being mistaken for a valid literal expression.
        if current_value == ",":
            if not stack or previous_value in {"(", "[", "{", ",", ":"}:
                return True
            if index + 1 >= len(tokens) or tokens[index + 1].value in {
                ",",
                ":",
                ")",
                "]",
                "}",
            }:
                return True
        if current_value == ":":
            if not stack or stack[-1] != "[":
                return True
            # ``[:]`` is the one empty-map form in this small grammar.  Any
            # other separator with no key/value on one side is malformed.
            if previous_value in {",", ":", "(", "{"}:
                return True
            if index + 1 >= len(tokens):
                return True
            next_value = tokens[index + 1].value
            if previous_value == "[":
                return next_value != "]"
            if next_value in {",", ":", ")", "}", "]"}:
                return True

        # Keep unary/binary minus conservative: a minus must have a numeric
        # operand in this small literal grammar.  Other operators are already
        # represented as unknown tokens and therefore fail closed.
        if current_value == "-":
            next_index = index + 1
            if next_index >= len(tokens) or tokens[next_index].kind != "number":
                return True

        if current_value in _OPEN_TO_CLOSE:
            stack.append(current_value)
        elif current_value in closers and stack:
            stack.pop()

    return False


def _analyze_tokens(lexed: _GremlinLexResult) -> _GremlinTokenAnalysis:
    tokens = lexed.tokens
    methods: list[str] = []
    has_write_method = False
    uncertain = not lexed.valid or not tokens or _has_invalid_token_adjacency(tokens)
    stack: list[str] = []

    for index, token in enumerate(tokens):
        if token.kind == "unknown":
            uncertain = True
            continue

        if token.kind == "string":
            # GStrings can interpolate arbitrary Groovy expressions.  Besides
            # ``${...}`` Groovy also interpolates bare ``$name``/``$a.b`` in
            # double-quoted strings, so any dollar sign there is ambiguous.
            # Single-quoted strings do not interpolate, but existing dynamic
            # markers remain rejected there for compatibility.
            if token.value.startswith('"') and "$" in token.value:
                uncertain = True
                continue
            if any(marker in token.value for marker in _DYNAMIC_MARKERS):
                uncertain = True
                continue

        if token.kind == "punctuation":
            if token.value in _OPEN_TO_CLOSE:
                stack.append(token.value)
            elif token.value in _CLOSE_TO_OPEN:
                if not stack or stack.pop() != _CLOSE_TO_OPEN[token.value]:
                    uncertain = True
            elif token.value in {";", "+", "=", "?", "!", "*", "%", "/"}:
                uncertain = True
            continue

        if token.kind != "identifier":
            continue

        lowered = token.value.lower()
        previous = tokens[index - 1] if index else None
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        is_member = previous is not None and previous.value == "."
        is_call = following is not None and following.value == "("

        if lowered == "__":
            # The anonymous traversal root is only meaningful when it starts a
            # chain (``__.out()``).  A bare ``__`` value is not explainable.
            if following is not None and following.value == ".":
                continue
            uncertain = True
            continue

        if lowered in _ENUM_NAMESPACE_MEMBERS and not is_member and following is not None and following.value == ".":
            # ``T.label``/``P.gt(...)``: the namespace is a static import and
            # the member is validated when it is visited below.
            continue

        if is_member:
            owner = tokens[index - 2] if index >= 2 else None
            if (
                owner is not None
                and owner.kind == "identifier"
                and lowered in _ENUM_NAMESPACE_MEMBERS.get(owner.value.lower(), ())
            ):
                if is_call:
                    methods.append(lowered)
                continue
            # A member must be a call.  This closes the old gap where a bare
            # write identifier was consumed by a separate loose regex.
            if not is_call:
                uncertain = True
                if lowered in _WRITE_METHODS or lowered in {"property", "iterate"}:
                    has_write_method = True
                continue
            methods.append(lowered)
            if lowered in _WRITE_METHODS or lowered in {"property", "iterate"}:
                has_write_method = True
            continue

        if is_call:
            # Only the anonymous traversal steps supported by the old
            # classifier are explainable without a receiver (for example
            # ``inV()`` inside ``where``). Treat every other bare call as
            # unexplained rather than allowing ``count()``/a user function to
            # masquerade as a valid traversal step.
            if lowered in _ANONYMOUS_READ_METHODS:
                methods.append(lowered)
            elif lowered in _WRITE_METHODS or lowered in {"property", "iterate"}:
                has_write_method = True
            else:
                uncertain = True
            continue

        if index == 0 and lowered == "g":
            continue
        if lowered in _ALLOWED_ARG_TOKENS or lowered in _ALLOWED_BARE_ENUM_TOKENS:
            continue
        # Every remaining identifier is an unexplained variable, enum, map key,
        # or dynamic expression.  It must not be silently ignored.
        uncertain = True

    if stack:
        uncertain = True

    # The public read contract starts at exactly g.V(...) or g.E(...).
    if len(tokens) < 4:
        uncertain = True
    else:
        root = tokens[:4]
        if not (
            root[0].kind == "identifier"
            and root[0].value.lower() == "g"
            and root[1].value == "."
            and root[2].kind == "identifier"
            and root[2].value.lower() in {"v", "e"}
            and root[3].value == "("
        ):
            uncertain = True

    # Dynamic member names (``.\"drop\"()`` / ``.(expr)()``) never enter the
    # identifier stream and therefore need an explicit structural rejection.
    for index, token in enumerate(tokens):
        if token.value == ".":
            next_token = tokens[index + 1] if index + 1 < len(tokens) else None
            if next_token is None or next_token.kind != "identifier":
                uncertain = True

    if any(marker in lexed.normalized for marker in _DYNAMIC_MARKERS):
        uncertain = True

    if any(token.value in {"{", "}"} for token in tokens):
        uncertain = True

    return _GremlinTokenAnalysis(tuple(methods), has_write_method, uncertain)


# ========== Classifier implementation ==========


def classify_gremlin_read_safety(gremlin_query: str) -> GremlinSafety:
    """Classify a Gremlin query for use by the read-only execution tool.

    The classifier intentionally rejects ambiguous queries. It is a conservative
    safety gate, not a complete Gremlin parser.
    """

    if not isinstance(gremlin_query, str) or not gremlin_query.strip():
        return "uncertain"
    if _UNICODE_ESCAPE.search(gremlin_query):
        return "uncertain"

    lexed = _lex_gremlin_query(gremlin_query)
    analysis = _analyze_tokens(lexed)

    if analysis.has_write_method:
        return "unsafe"
    if analysis.uncertain:
        return "uncertain"
    if any(method not in _READ_METHODS for method in analysis.method_names):
        return "uncertain"

    return "safe"


def is_safe_gremlin_read(gremlin_query: str) -> bool:
    """Return True only when the query is confidently read-only."""
    return classify_gremlin_read_safety(gremlin_query) == "safe"


def _extract_method_names(query_without_strings: str) -> list[str]:
    lexed = _lex_gremlin_query(query_without_strings)
    return list(_analyze_tokens(lexed).method_names)


def _has_unsafe_write_steps(query_without_strings: str, lowered_methods: list[str]) -> bool:
    del lowered_methods  # The shared lexer is the source of truth.
    return _analyze_tokens(_lex_gremlin_query(query_without_strings)).has_write_method


def _has_dynamic_construction_markers(original_query: str, query_without_strings: str) -> bool:
    del query_without_strings
    # Analyze the original source so interpolation and dynamic member markers
    # that occur inside a quoted literal are still visible to this compatibility
    # helper.  The public classifier uses the same source directly.
    return _analyze_tokens(_lex_gremlin_query(original_query)).uncertain


def _has_bare_identifier_arguments(query_without_strings: str) -> bool:
    return _analyze_tokens(_lex_gremlin_query(query_without_strings)).uncertain


def _strip_string_literals(query: str) -> str:
    """Replace strings/comments with masked text using the shared scanner."""

    return _lex_gremlin_query(query).normalized


# ========== Structured decision ==========


@dataclass(frozen=True)
class GremlinDecision:
    """Gremlin 安全检查的结构化决策。"""

    allowed: bool
    classification: GremlinClassification
    reason: str
    error_type: str | None
    suggestion: str | None


class GremlinPolicy:
    """统一的 Gremlin 安全策略。

    所有 MCP Gremlin 读执行路径必须通过 check_read() 检查。
    """

    def check_read(self, gremlin_query: str) -> GremlinDecision:
        """检查 Gremlin 查询是否允许作为只读查询执行。"""
        classification = classify_gremlin_read_safety(gremlin_query)

        if classification == "safe":
            return GremlinDecision(
                allowed=True,
                classification="safe",
                reason="Query is a known read-only traversal.",
                error_type=None,
                suggestion=None,
            )

        if classification == "unsafe":
            return GremlinDecision(
                allowed=False,
                classification="unsafe",
                reason="Query contains write or mutate operations.",
                error_type="UNSAFE_GREMLIN",
                suggestion=("Use execute_gremlin_write for write operations when write access is enabled."),
            )

        # classification == "uncertain"
        return GremlinDecision(
            allowed=False,
            classification="uncertain",
            reason="Query contains unknown or ambiguous steps; cannot confirm read-only safety.",
            error_type="UNSAFE_GREMLIN",
            suggestion="Use a clearly read-only Gremlin traversal starting with g.V() or g.E().",
        )


# Module-level singleton.
_policy = GremlinPolicy()


def check_gremlin_read(gremlin_query: str) -> GremlinDecision:
    """便捷函数：使用默认策略检查 Gremlin 查询。"""
    return _policy.check_read(gremlin_query)


def _parse_repeat_threshold() -> int:
    value = os.getenv("HUGEGRAPH_MCP_MAX_REPEAT_TIMES")
    if value is None or value.strip() == "":
        return _MAX_REPEAT_TIMES
    try:
        parsed = int(value)
    except ValueError:
        return _MAX_REPEAT_TIMES
    if parsed <= 0:
        return _MAX_REPEAT_TIMES
    return parsed


def _parse_groovy_number(value: str) -> int | float | None:
    """Convert a token matched by ``_GROOVY_NUMBER`` to its numeric value."""

    text = value.replace("_", "")
    try:
        if text.startswith(("0x", "0X")):
            digits = text[2:]
            if digits and digits[-1] in "lLgG":
                digits = digits[:-1]
            return int(digits, 16)
        if text.startswith(("0b", "0B")):
            digits = text[2:]
            if digits and digits[-1] in "lLgG":
                digits = digits[:-1]
            return int(digits, 2)
        if any(char in text for char in ".eE"):
            if text[-1] in "fFdDgG":
                text = text[:-1]
            return float(text)
        if text[-1] in "lLgGiI":
            text = text[:-1]
        return int(text, 10)
    except (ValueError, IndexError):
        return None


def _times_depths(gremlin_query: str) -> list[int | float | None]:
    """Extract ``times(...)`` numeric depths, using the shared token scanner.

    ``None`` marks a call whose depth is not a single numeric literal and
    therefore cannot be compared with the advisory threshold.
    """

    tokens = _lex_gremlin_query(gremlin_query).tokens
    depths: list[int | float | None] = []
    for index, token in enumerate(tokens):
        if token.kind != "identifier" or token.value.lower() != "times":
            continue
        if index == 0 or tokens[index - 1].value != ".":
            continue
        if index + 1 >= len(tokens) or tokens[index + 1].value != "(":
            continue
        end = index + 2
        while end < len(tokens) and tokens[end].value != ")":
            end += 1
        if end >= len(tokens):
            continue
        arguments = tokens[index + 2 : end]
        if len(arguments) == 1 and arguments[0].kind == "number":
            depths.append(_parse_groovy_number(arguments[0].value))
        else:
            depths.append(None)
    return depths


def gremlin_cost_warnings(gremlin_query: str) -> list[str]:
    """轻量成本边界检查：只产 warning 不阻断。非完整 parser，仅挡明显风险。"""

    query_without_strings = _strip_string_literals(gremlin_query)
    methods = [method.lower() for method in _extract_method_names(query_without_strings)]
    method_set = set(methods)
    warnings: list[str] = []

    if method_set.isdisjoint({"limit", "range", "count"}):
        warnings.append("Unbounded traversal: result set is not limited; consider adding .limit() or .range().")

    if "repeat" in method_set:
        if "times" not in method_set:
            warnings.append("repeat() without times() may recurse without an explicit depth bound.")
        else:
            max_times = _parse_repeat_threshold()
            depths = _times_depths(gremlin_query)
            if not depths:
                warnings.append(
                    "repeat().times(n) depth could not be read from a call argument; "
                    f"cannot compare with recommended maximum {max_times}."
                )
            for depth in depths:
                if depth is None:
                    warnings.append(
                        "repeat().times(n) depth cannot be interpreted from a numeric literal; "
                        f"cannot compare with recommended maximum {max_times}."
                    )
                elif depth > max_times:
                    warnings.append(f"repeat().times(n) depth {depth} exceeds recommended maximum {max_times}.")

    if any(method in method_set for method in ("path", "group", "profile")) and method_set.isdisjoint(
        {"limit", "range"}
    ):
        warnings.append("Heavy step (path/group/profile) without limit/range may be expensive.")

    return list(dict.fromkeys(warnings))
