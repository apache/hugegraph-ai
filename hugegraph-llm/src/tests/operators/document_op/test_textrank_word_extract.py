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

from unittest.mock import patch

import pytest

from hugegraph_llm.operators.document_op.textrank_word_extract import MultiLingualTextRank


def test_multi_preprocess_does_not_duplicate_english_tokens():
    tr = MultiLingualTextRank(keyword_num=5, window_size=3)
    with (
        patch.object(
            MultiLingualTextRank,
            "_get_valid_tokens",
            return_value=[
                ("Apache", "NNP"),
                ("HugeGraph", "NNP"),
                ("stores", "VBZ"),
                ("graph", "NN"),
                ("the", "DT"),
                ("data", "NNS"),
            ],
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.stopwords",
            return_value={"the"},
        ),
    ):
        words = tr._multi_preprocess("Apache HugeGraph stores the graph data")

    assert words == ["Apache", "HugeGraph", "stores", "graph", "data"]


def test_extract_keywords_preserves_window_size_edges():
    tr = MultiLingualTextRank(keyword_num=5, window_size=3)
    with (
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.check_nltk_data",
            return_value=True,
        ),
        patch.object(
            MultiLingualTextRank,
            "_get_valid_tokens",
            return_value=[
                ("Apache", "NNP"),
                ("HugeGraph", "NNP"),
                ("stores", "VBZ"),
                ("graph", "NN"),
            ],
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.stopwords",
            return_value=set(),
        ),
    ):
        ranks = tr.extract_keywords("Apache HugeGraph stores graph")

    assert set(ranks) == {"Apache", "HugeGraph", "stores", "graph"}
    assert tr.graph is not None
    assert tr.graph.has_edge("Apache", "graph")
    assert tr.graph["Apache"]["HugeGraph"]["weight"] == 1


@pytest.mark.parametrize("nltk_tag", ["JJ", "NN"])
def test_multi_preprocess_segments_cjk_without_unsegmented_duplication(nltk_tag):
    tr = MultiLingualTextRank(keyword_num=5, window_size=3)
    with (
        patch.object(
            MultiLingualTextRank,
            "_get_valid_tokens",
            return_value=[("\u56fe\u6570\u636e\u5e93", nltk_tag), ("graph", "NN")],
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.stopwords",
            return_value=set(),
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.pseg.cut",
            return_value=[("\u56fe", "n"), ("\u6570\u636e\u5e93", "n")],
        ),
    ):
        words = tr._multi_preprocess("\u56fe\u6570\u636e\u5e93 graph")

    assert words == ["\u56fe", "\u6570\u636e\u5e93", "graph"]


def test_multi_preprocess_filters_english_stopwords_inside_mixed_cjk_tokens():
    tr = MultiLingualTextRank(keyword_num=5, window_size=3)
    with (
        patch.object(
            MultiLingualTextRank,
            "_get_valid_tokens",
            return_value=[("the\u56fe\u6570\u636e\u5e93", "NN")],
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.stopwords",
            side_effect=lambda lang="english": {"the"} if lang == "english" else set(),
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.pseg.cut",
            return_value=[("the", "eng"), ("\u56fe", "n"), ("\u6570\u636e\u5e93", "n")],
        ),
    ):
        words = tr._multi_preprocess("the\u56fe\u6570\u636e\u5e93")

    assert words == ["\u56fe", "\u6570\u636e\u5e93"]


def test_multi_preprocess_restores_placeholders_once():
    tr = MultiLingualTextRank(keyword_num=5, window_size=3)
    with (
        patch.object(
            MultiLingualTextRank,
            "_get_valid_tokens",
            return_value=[("__shieldword_0__", "NN"), ("graph", "NN")],
        ),
        patch(
            "hugegraph_llm.operators.document_op.textrank_word_extract.NLTKHelper.stopwords",
            return_value=set(),
        ),
    ):
        words = tr._multi_preprocess("graph-database graph")

    assert words == ["graph-database", "graph"]
