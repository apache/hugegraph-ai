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

import json
import re

import pytest

from hugegraph_llm_eval.integrations.answer.evaluators.claims import ClaimDecompositionOutput, NLIVerdictsOutput
from hugegraph_llm_eval.integrations.answer.evaluators.correctness import CorrectnessOutput
from hugegraph_llm_eval.integrations.retrieval.evaluators.context_quality import (
    ContextPrecisionOutput,
    ContextRelevancyOutput,
)
from hugegraph_llm_eval.integrations.retrieval.evaluators.coverage import EvidenceRecallOutput
from hugegraph_llm_eval.prompt import answer_judge_prompt, retrieval_judge_prompt


@pytest.mark.parametrize("language", ("en", "zh"))
@pytest.mark.parametrize(
    ("builder", "kind", "inputs", "output"),
    [
        (answer_judge_prompt, "decompose", {"task", "question", "text"}, ClaimDecompositionOutput),
        (answer_judge_prompt, "verify", {"task", "context", "statements"}, NLIVerdictsOutput),
        (answer_judge_prompt, "correctness", {"task", "question", "candidate", "reference"}, CorrectnessOutput),
        (retrieval_judge_prompt, "context_precision", {"question", "ground_truth", "contexts"}, ContextPrecisionOutput),
        (retrieval_judge_prompt, "context_relevancy", {"question", "contexts"}, ContextRelevancyOutput),
        (retrieval_judge_prompt, "evidence_recall", {"question", "contexts", "evidence"}, EvidenceRecallOutput),
    ],
)
def test_default_judge_examples_follow_task_schema(language, builder, kind, inputs, output) -> None:
    prompt = builder(kind, language)
    assert not re.search(r"\{\{|\{[a-z_]+\}", prompt)
    input_heading, output_heading = (
        ("Example input:", "Example output:") if language == "en" else ("示例输入：", "示例输出：")
    )
    request, response = prompt.split(input_heading)[1].split(output_heading)
    payload = json.loads(request)
    assert set(payload) == inputs
    result = output.model_validate_json(response)
    if hasattr(result, "verdicts"):
        field, index = {
            "verify": ("statements", "statement_index"),
            "context_precision": ("contexts", "context_index"),
            "context_relevancy": ("contexts", "context_index"),
            "evidence_recall": ("evidence", "evidence_index"),
        }[kind]
        assert {getattr(item, index) for item in result.verdicts} == {item[index] for item in payload[field]}
