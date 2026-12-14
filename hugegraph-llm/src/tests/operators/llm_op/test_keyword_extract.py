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

# pylint: disable=protected-access,unused-variable

import unittest
from unittest.mock import MagicMock, patch

import pytest

from hugegraph_llm.models.llms.base import BaseLLM
from hugegraph_llm.operators.llm_op.keyword_extract import KeywordExtract
from tests.fixtures.fake_llm import FakeLLM

pytestmark = pytest.mark.contract


class TestKeywordExtract(unittest.TestCase):
    def setUp(self):
        # Create mock LLM
        self.mock_llm = MagicMock(spec=BaseLLM)
        # Updated to match expected format: "keyword:score"
        self.mock_llm.generate.return_value = (
            "KEYWORDS: artificial intelligence:0.9, machine learning:0.8, neural networks:0.7"
        )

        # Sample query
        self.query = "What are the latest advancements in artificial intelligence and machine learning?"

        # Create KeywordExtract instance (language is now set from llm_settings)
        self.extractor = KeywordExtract(text=self.query, llm=self.mock_llm, max_keywords=5)

    def test_init_with_parameters(self):
        """Test initialization with provided parameters."""
        self.assertEqual(self.extractor._query, self.query)
        self.assertEqual(self.extractor._llm, self.mock_llm)
        self.assertEqual(self.extractor._max_keywords, 5)
        # Language is now set from llm_settings, will be converted in run()
        self.assertIsNotNone(self.extractor._extract_template)

    def test_init_with_defaults(self):
        """Test initialization with default values."""
        extractor = KeywordExtract()
        self.assertIsNone(extractor._query)
        self.assertIsNone(extractor._llm)
        self.assertEqual(extractor._max_keywords, 5)
        # Language is now set from llm_settings
        self.assertIsNotNone(extractor._extract_template)

    def test_init_with_custom_template(self):
        """Test initialization with custom template."""
        custom_template = "Extract keywords from: {question}\nMax keywords: {max_keywords}"
        extractor = KeywordExtract(extract_template=custom_template)
        self.assertEqual(extractor._extract_template, custom_template)

    @patch("hugegraph_llm.operators.llm_op.keyword_extract.LLMs")
    def test_run_with_provided_llm(self, mock_llms_class):
        """Test run method with provided LLM."""
        # Create context
        context = {}

        # Call the method
        result = self.extractor.run(context)

        # Verify that LLMs().get_extract_llm() was not called
        mock_llms_class.assert_not_called()

        # Verify that llm.generate was called
        self.mock_llm.generate.assert_called_once()

        # Verify the result
        self.assertIn("keywords", result)
        self.assertTrue(any("artificial intelligence" in kw for kw in result["keywords"]))
        self.assertTrue(any("machine learning" in kw for kw in result["keywords"]))
        self.assertTrue(any("neural networks" in kw for kw in result["keywords"]))
        self.assertEqual(result["query"], self.query)
        self.assertEqual(result["call_count"], 1)

    @patch("hugegraph_llm.operators.llm_op.keyword_extract.LLMs")
    def test_run_with_no_llm(self, mock_llms_class):
        """Test run method with no LLM provided."""
        # Setup mock
        mock_llm = MagicMock(spec=BaseLLM)
        mock_llm.generate.return_value = (
            "KEYWORDS: artificial intelligence:0.9, machine learning:0.8, neural networks:0.7"
        )
        mock_llms_instance = MagicMock()
        mock_llms_instance.get_extract_llm.return_value = mock_llm
        mock_llms_class.return_value = mock_llms_instance

        # Create extractor with no LLM
        extractor = KeywordExtract(text=self.query)

        # Create context
        context = {}

        # Call the method
        result = extractor.run(context)

        # Verify that LLMs().get_extract_llm() was called
        mock_llms_class.assert_called_once()
        mock_llms_instance.get_extract_llm.assert_called_once()

        # Verify that llm.generate was called
        mock_llm.generate.assert_called_once()

        # Verify the result
        self.assertIn("keywords", result)
        # Keywords are now returned as a dict with scores
        keywords = result["keywords"]
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)
        self.assertIn("neural networks", keywords)

    def test_run_with_no_query_in_init_but_in_context(self):
        """Test run method with no query in init but provided in context."""
        # Create extractor with no query
        extractor = KeywordExtract(llm=self.mock_llm)

        # Create context with query
        context = {"query": self.query}

        # Call the method
        result = extractor.run(context)

        # Verify the result
        self.assertIn("keywords", result)
        self.assertEqual(result["query"], self.query)

    def test_run_with_no_query_raises_assertion_error(self):
        """Test run method with no query raises assertion error."""
        # Create extractor with no query
        extractor = KeywordExtract(llm=self.mock_llm)

        # Create context with no query

        # Call the method and expect an assertion error
        with self.assertRaises(AssertionError) as cm:
            extractor.run({})

        # Verify the assertion message
        self.assertIn("No query for keywords extraction", str(cm.exception))

    @patch("hugegraph_llm.operators.llm_op.keyword_extract.LLMs")
    def test_run_with_invalid_llm_raises_assertion_error(self, mock_llms_class):
        """Test run method with invalid LLM raises assertion error."""
        # Setup mock to return an invalid LLM (not a BaseLLM instance)
        mock_llms_instance = MagicMock()
        mock_llms_instance.get_extract_llm.return_value = "not a BaseLLM instance"
        mock_llms_class.return_value = mock_llms_instance

        # Create extractor with no LLM
        extractor = KeywordExtract(text=self.query)

        # Call the method and expect an assertion error
        with self.assertRaises(AssertionError) as cm:
            extractor.run({})

        # Verify the assertion message
        self.assertIn("Invalid LLM Object", str(cm.exception))

    def test_run_with_context_parameters(self):
        """Test run method with parameters provided in context."""
        # Create context with max_keywords
        context = {"max_keywords": 10}

        # Call the method
        result = self.extractor.run(context)

        # Verify that the max_keywords parameter was updated
        self.assertEqual(self.extractor._max_keywords, 10)
        # Language is set from llm_settings and converted in run()
        self.assertIn(self.extractor._language, ["english", "chinese"])
        # Verify result has keywords
        self.assertIn("keywords", result)

    def test_run_with_existing_call_count(self):
        """Test run method with existing call_count in context."""
        # Create context with existing call_count
        context = {"call_count": 5}

        # Call the method
        result = self.extractor.run(context)

        # Verify that call_count was incremented
        self.assertEqual(result["call_count"], 6)

    def test_extract_keywords_from_response_with_start_token(self):
        """Test _extract_keywords_from_response method with start token."""
        response = (
            "Some text\nKEYWORDS: artificial intelligence:0.9, machine learning:0.8, neural networks:0.7\nMore text"
        )
        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False, start_token="KEYWORDS:")

        # Check for keywords - now returns dict with scores
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)
        self.assertIn("neural networks", keywords)

    def test_extract_keywords_from_markdown_code_block(self):
        """Test _extract_keywords_from_response strips markdown code fences."""
        response = """```text
KEYWORDS: artificial intelligence:0.9, machine learning:0.8, neural networks:0.7
```"""
        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False, start_token="KEYWORDS:")

        self.assertEqual(keywords["artificial intelligence"], 0.9)
        self.assertEqual(keywords["machine learning"], 0.8)
        self.assertEqual(keywords["neural networks"], 0.7)

    def test_extract_keywords_from_common_markdown_code_fences(self):
        """Test common fenced output variants from LLMs."""
        responses = [
            """```json
KEYWORDS: artificial intelligence:0.9, machine learning:0.8
```""",
            """```
KEYWORDS: artificial intelligence:0.9, machine learning:0.8
```""",
            "Here are the keywords:\n```text\r\nKEYWORDS: artificial intelligence:0.9, machine learning:0.8\r\n```\nDone.",
        ]

        for response in responses:
            with self.subTest(response=response):
                keywords = self.extractor._extract_keywords_from_response(
                    response, lowercase=False, start_token="KEYWORDS:"
                )

                self.assertEqual(keywords["artificial intelligence"], 0.9)
                self.assertEqual(keywords["machine learning"], 0.8)

    def test_extract_keywords_from_fenced_output_skips_malformed_items(self):
        """Test fenced output keeps valid keywords while skipping malformed items."""
        response = """```markdown
KEYWORDS: artificial intelligence:0.9, missing-score, bad score:not-a-number, graph:1.2, machine learning:0.8
```"""

        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False, start_token="KEYWORDS:")

        self.assertEqual(keywords["artificial intelligence"], 0.9)
        self.assertEqual(keywords["graph"], 1.0)
        self.assertEqual(keywords["machine learning"], 0.8)
        self.assertNotIn("missing-score", keywords)
        self.assertNotIn("bad score", keywords)

    def test_run_with_fake_llm_empty_output_returns_empty_keywords(self):
        """Test empty provider output follows the public empty-list fallback."""
        extractor = KeywordExtract(text=self.query, llm=FakeLLM([""]), max_keywords=5)

        result = extractor.run({})

        self.assertEqual(result["keywords"], [])
        self.assertEqual(result["call_count"], 1)

    def test_extract_keywords_from_response_deduplicates_by_last_score(self):
        """Test duplicate keyword entries are normalized by dict semantics."""
        response = "KEYWORDS: graph:0.3, vector:0.4, graph:0.9"

        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False, start_token="KEYWORDS:")

        self.assertEqual(keywords["graph"], 0.9)
        self.assertEqual(keywords["vector"], 0.4)

    def test_extract_keywords_from_non_list_provider_text_returns_empty_mapping(self):
        """Test non keyword-list provider text does not leak as a keyword."""
        response = "The answer is probably graph databases."

        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False, start_token="KEYWORDS:")

        self.assertEqual(keywords, {})

    def test_extract_keywords_from_response_without_start_token(self):
        """Test _extract_keywords_from_response method without start token."""
        response = "artificial intelligence:0.9, machine learning:0.8, neural networks:0.7"
        keywords = self.extractor._extract_keywords_from_response(response, lowercase=False)

        # Check for keywords - now returns dict with scores
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)
        self.assertIn("neural networks", keywords)

    def test_extract_keywords_from_response_with_lowercase(self):
        """Test _extract_keywords_from_response method with lowercase=True."""
        response = "KEYWORDS: Artificial Intelligence:0.9, Machine Learning:0.8, Neural Networks:0.7"
        keywords = self.extractor._extract_keywords_from_response(response, lowercase=True, start_token="KEYWORDS:")

        # Check for keywords in lowercase - now returns dict with scores
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)
        self.assertIn("neural networks", keywords)

    def test_extract_keywords_from_response_with_multi_word_tokens(self):
        """Test _extract_keywords_from_response method with multi-word tokens."""
        response = "KEYWORDS: artificial intelligence:0.9, machine learning:0.8"
        keywords = self.extractor._extract_keywords_from_response(response, start_token="KEYWORDS:")

        # Should include the keywords - returns dict with scores
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)
        # Verify scores
        self.assertEqual(keywords["artificial intelligence"], 0.9)
        self.assertEqual(keywords["machine learning"], 0.8)

    def test_extract_keywords_from_response_with_single_character_tokens(self):
        """Test _extract_keywords_from_response method with single character tokens."""
        response = "KEYWORDS: a:0.5, artificial intelligence:0.9, b:0.3, machine learning:0.8"
        keywords = self.extractor._extract_keywords_from_response(response, start_token="KEYWORDS:")

        # Single character tokens will be included if they have scores
        # Check for multi-word keywords
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine learning", keywords)

    def test_extract_keywords_from_response_with_apostrophes(self):
        """Test _extract_keywords_from_response method with apostrophes."""
        response = "KEYWORDS: artificial intelligence:0.9, machine's learning:0.8, neural's networks:0.7"
        keywords = self.extractor._extract_keywords_from_response(response, start_token="KEYWORDS:")

        # Check for keywords - apostrophes are preserved
        self.assertIn("artificial intelligence", keywords)
        self.assertIn("machine's learning", keywords)
        self.assertIn("neural's networks", keywords)

    def test_run_reuses_extractor_across_different_queries(self):
        """Test repeated run() calls with text=None do not leak query or max_keywords."""
        llm = MagicMock(spec=BaseLLM)
        llm.generate.side_effect = [
            "KEYWORDS: alpha:0.9, beta:0.8, gamma:0.7",
            "KEYWORDS: delta:0.9, epsilon:0.8, zeta:0.7",
        ]
        extractor = KeywordExtract(llm=llm, max_keywords=2)

        first = extractor.run({"query": "first query", "max_keywords": 1, "extract_method": "llm"})
        second = extractor.run({"query": "second query", "extract_method": "llm"})

        self.assertEqual(first["query"], "first query")
        self.assertEqual(first["keywords"], ["alpha"])
        self.assertEqual(second["query"], "second query")
        self.assertEqual(second["keywords"], ["delta", "epsilon"])
        self.assertIsNone(extractor._query)

    @patch("hugegraph_llm.operators.llm_op.keyword_extract.LLMs")
    def test_run_textrank_does_not_initialize_llm_and_uses_context_max_keywords(self, mock_llms_class):
        """Test textrank mode skips LLM initialization and respects context max_keywords."""
        extractor = KeywordExtract(max_keywords=5)
        with patch.object(
            extractor._textrank_model,
            "extract_keywords",
            return_value={"graph": 0.9, "databases": 0.7, "entities": 0.5},
        ) as mock_extract:
            result = extractor.run(
                {
                    "query": "Graph databases store connected entities and relationships efficiently.",
                    "extract_method": "textrank",
                    "max_keywords": 2,
                }
            )

        mock_llms_class.assert_not_called()
        mock_extract.assert_called_once_with("Graph databases store connected entities and relationships efficiently.")
        self.assertEqual(extractor._textrank_model.keyword_num, 2)
        self.assertEqual(result["keywords"], ["graph", "databases"])


if __name__ == "__main__":
    unittest.main()
