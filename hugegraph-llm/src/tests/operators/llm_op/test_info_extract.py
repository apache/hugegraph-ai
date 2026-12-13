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

import unittest
from unittest.mock import patch

import pytest

from hugegraph_llm.config.hugegraph_config import HugeGraphConfig
from hugegraph_llm.operators.llm_op.info_extract import (
    InfoExtract,
    extract_triples_by_regex,
    extract_triples_by_regex_with_schema,
)

pytestmark = pytest.mark.contract


class TestInfoExtract(unittest.TestCase):
    def setUp(self):
        self.schema = {
            "vertices": [
                {"vertex_label": "person", "properties": ["name", "age", "occupation"]},
                {"vertex_label": "webpage", "properties": ["name", "url"]},
            ],
            "edges": [
                {
                    "edge_label": "roommate",
                    "source_vertex_label": "person",
                    "target_vertex_label": "person",
                    "properties": [],
                }
            ],
        }

        self.llm = None
        self.info_extract = InfoExtract(self.llm, "text")

        self.llm_output = """
        {"id": "as-rymwkgbvqf", "object": "chat.completion", "created": 1706599975,
                  "result": "Based on the given graph schema and the extracted text, we can extract
                  the following triples:\n\n
                  1. (Alice, name, Alice) - person\n
                  2. (Alice, age, 25) - person\n
                  3. (Alice, occupation, lawyer) - person\n
                  4. (Bob, name, Bob) - person\n
                  5. (Bob, occupation, journalist) - person\n
                  6. (Alice, roommate, Bob) - roommate\n
                  7. (www.alice.com, name, www.alice.com) - webpage\n
                  8. (www.alice.com, url, www.alice.com) - webpage\n
                  9. (www.bob.com, name, www.bob.com) - webpage\n
                  10. (www.bob.com, url, www.bob.com) - webpage\n\n
                  However, the schema does not provide a direct relationship between people and
                  webpages they own. To establish such a relationship, we might need to introduce
                  a new edge label like \"owns\" or modify the schema accordingly. Assuming we
                  introduce a new edge label \"owns\", we can extract the following additional
                  triples:\n\n
                  1. (Alice, owns, www.alice.com) - owns\n2. (Bob, owns, www.bob.com) - owns\n\n
                  Please note that the extraction of some triples, like the webpage name and URL,
                  might seem redundant since they are the same. However,
                  I included them to strictly follow the given format. In a real-world scenario,
                  such redundancy might be avoided or handled differently.",
                  "is_truncated": false, "need_clear_history": false, "finish_reason": "normal",
                  "usage": {"prompt_tokens": 221, "completion_tokens": 325, "total_tokens": 546}}
    """

    def test_extract_by_regex_with_schema(self):
        graph = {"triples": [], "vertices": [], "edges": [], "schema": self.schema}
        extract_triples_by_regex_with_schema(self.schema, self.llm_output, graph)
        graph.pop("triples")
        # Convert dict_values to list for comparison
        expected_vertices = [
            {
                "id": "person-Alice",
                "name": "Alice",
                "label": "person",
                "properties": {"name": "Alice", "age": "25", "occupation": "lawyer"},
            },
            {
                "id": "person-Bob",
                "name": "Bob",
                "label": "person",
                "properties": {"name": "Bob", "occupation": "journalist"},
            },
            {
                "id": "webpage-www.alice.com",
                "name": "www.alice.com",
                "label": "webpage",
                "properties": {"name": "www.alice.com", "url": "www.alice.com"},
            },
            {
                "id": "webpage-www.bob.com",
                "name": "www.bob.com",
                "label": "webpage",
                "properties": {"name": "www.bob.com", "url": "www.bob.com"},
            },
        ]

        expected_edges = [{"start": "person-Alice", "end": "person-Bob", "type": "roommate", "properties": {}}]

        # Sort vertices and edges for consistent comparison
        actual_vertices = sorted(graph["vertices"], key=lambda x: x["id"])
        expected_vertices = sorted(expected_vertices, key=lambda x: x["id"])
        actual_edges = sorted(graph["edges"], key=lambda x: (x["start"], x["end"]))
        expected_edges = sorted(expected_edges, key=lambda x: (x["start"], x["end"]))

        self.assertEqual(actual_vertices, expected_vertices)
        self.assertEqual(actual_edges, expected_edges)
        self.assertEqual(graph["schema"], self.schema)

    def test_extract_by_regex_with_schema_lookup_semantics(self):
        """Property matching stays case-insensitive while edge labels stay exact."""
        llm_output = (
            "1. (Alice, AGE, 25) - person\n2. (Alice, roommate, Bob) - roommate\n3. (Alice, Roommate, Bob) - Roommate\n"
        )
        graph = {"triples": [], "vertices": [], "edges": [], "schema": self.schema}

        extract_triples_by_regex_with_schema(self.schema, llm_output, graph)

        alice = next(v for v in graph["vertices"] if v["id"] == "person-Alice")
        self.assertEqual(alice["properties"], {"AGE": "25"})
        self.assertEqual(
            graph["edges"],
            [{"start": "person-Alice", "end": "person-Bob", "type": "roommate", "properties": {}}],
        )

    def test_extract_by_regex(self):
        graph = {"triples": []}
        extract_triples_by_regex(self.llm_output, graph)
        self.assertEqual(
            graph,
            {
                "triples": [
                    ("Alice", "name", "Alice"),
                    ("Alice", "age", "25"),
                    ("Alice", "occupation", "lawyer"),
                    ("Bob", "name", "Bob"),
                    ("Bob", "occupation", "journalist"),
                    ("Alice", "roommate", "Bob"),
                    ("www.alice.com", "name", "www.alice.com"),
                    ("www.alice.com", "url", "www.alice.com"),
                    ("www.bob.com", "name", "www.bob.com"),
                    ("www.bob.com", "url", "www.bob.com"),
                    ("Alice", "owns", "www.alice.com"),
                    ("Bob", "owns", "www.bob.com"),
                ]
            },
        )


class TestInfoExtractIdLengthLimit(unittest.TestCase):
    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_length_limit_defaults_to_settings(self, mock_settings):
        mock_settings.max_element_id_length = 10
        extractor = InfoExtract(None)
        self.assertFalse(extractor.valid("x" * 10))
        self.assertTrue(extractor.valid("x" * 9))

    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_explicit_length_limit_overrides_settings(self, mock_settings):
        mock_settings.max_element_id_length = 10
        extractor = InfoExtract(None, max_length=5)
        self.assertFalse(extractor.valid("x" * 5))
        self.assertTrue(extractor.valid("x" * 4))

    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_filter_long_id_uses_configured_limit(self, mock_settings):
        mock_settings.max_element_id_length = 10
        extractor = InfoExtract(None)
        graph = {"vertices": [{"id": "short"}, {"id": "x" * 10}], "edges": []}
        result = extractor._filter_long_id(graph)
        self.assertEqual([vertex["id"] for vertex in result["vertices"]], ["short"])

    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_explicit_length_limit_must_be_positive(self, mock_settings):
        mock_settings.max_element_id_length = 10
        with self.assertRaisesRegex(ValueError, "max_length must be a positive integer"):
            InfoExtract(None, max_length=0)
        with self.assertRaisesRegex(ValueError, "max_length must be a positive integer"):
            InfoExtract(None, max_length=-1)

    def test_settings_reject_nonpositive_length_limit(self):
        for bad in (0, -1):
            with self.assertRaisesRegex(ValueError, "max_element_id_length must be a positive integer"):
                HugeGraphConfig(max_element_id_length=bad)

    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_length_limit_is_exclusive(self, mock_settings):
        """The limit is a strict upper bound: an id of exactly `limit` bytes is already too long."""
        mock_settings.max_element_id_length = 3
        extractor = InfoExtract(None)
        self.assertTrue(extractor.valid("ab"))
        self.assertFalse(extractor.valid("abc"))
        # the comparison is on UTF-8 bytes, not characters
        mock_settings.max_element_id_length = 7
        multi_byte = InfoExtract(None)
        self.assertFalse(multi_byte.valid("中文a"))  # 3 + 3 + 1 = 7 bytes
        self.assertTrue(multi_byte.valid("中文"))  # 6 bytes

    @patch("hugegraph_llm.operators.llm_op.info_extract.huge_settings")
    def test_default_limit_leaves_255_bytes(self, mock_settings):
        """Default 256 with an exclusive comparison: 255 bytes pass, 256 are dropped."""
        mock_settings.max_element_id_length = 256
        extractor = InfoExtract(None)
        self.assertTrue(extractor.valid("x" * 255))
        self.assertFalse(extractor.valid("x" * 256))
