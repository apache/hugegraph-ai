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

"""Reported provider usage survives output failures and is charged once per attempt."""

from datetime import timedelta

import pytest

pytest.importorskip("openai", reason="install hugegraph-llm-eval[openai] to run provider contracts")

import httpx
from fakes import NOW
from openai import LengthFinishReasonError, OpenAI
from test_judge import FakeCompletions, _judge, _request, _response

from hugegraph_llm_eval import openai_judge
from hugegraph_llm_eval.contracts.domain.judge import ProviderAttemptStatus
from hugegraph_llm_eval.contracts.errors import FailureCategory
from hugegraph_llm_eval.evaluation.judges.base import JudgeCallError, JudgeOptions
from hugegraph_llm_eval.evaluation.judges.session import JudgeSession
from hugegraph_llm_eval.evaluation.limits import CostBudget


@pytest.mark.parametrize("failure_kind", ["length", "length_exception", "invalid_output", "refusal"])
def test_failed_response_usage_survives_and_is_charged(failure_kind: str) -> None:
    response = _response()
    if failure_kind in {"length", "length_exception"}:
        response.choices[0].finish_reason = "length"
    elif failure_kind == "invalid_output":
        response.choices[0].message.parsed = None
    else:
        response.choices[0].message.refusal = "refused"
    first = LengthFinishReasonError(completion=response) if failure_kind == "length_exception" else response
    session = JudgeSession(_judge(FakeCompletions(first, _response())), JudgeOptions(max_attempts=2))

    if failure_kind == "refusal":
        with pytest.raises(JudgeCallError):
            session.call("score", _request())
        expected_attempts = 1
    else:
        session.call("score", _request())
        expected_attempts = 2

    call = session.calls[0]
    assert len(call.provenance.attempts) == expected_attempts
    assert call.provenance.attempts[0].usage is not None
    assert call.provenance.attempts[0].usage.total_tokens == 120
    budget = CostBudget(0.01)
    budget.charge(session.calls)
    assert budget.spent == pytest.approx(expected_attempts * 0.00036)
    assert not budget.unverifiable()
    if call.usage is not None:
        # The call-level field remains the final response, not the aggregate of retries.
        assert call.usage.cost_usd == pytest.approx(0.00036)


def test_exhausted_invalid_responses_preserve_every_billed_attempt() -> None:
    first, second = _response(), _response()
    first.choices[0].finish_reason = second.choices[0].finish_reason = "length"
    session = JudgeSession(_judge(FakeCompletions(first, second)), JudgeOptions(max_attempts=2))

    with pytest.raises(JudgeCallError):
        session.call("score", _request())

    budget = CostBudget(0.0005)
    budget.charge(session.calls)
    assert budget.spent == pytest.approx(0.00072)
    assert budget.exceeded()
    assert not budget.unverifiable()


def test_unknown_attempt_keeps_known_cost_without_claiming_complete_usage() -> None:
    session = JudgeSession(
        _judge(FakeCompletions(TimeoutError("no response"), _response())),
        JudgeOptions(max_attempts=2),
    )
    session.call("score", _request())

    budget = CostBudget(0.01)
    budget.charge(session.calls)
    assert budget.spent == pytest.approx(0.00036)
    assert budget.unverifiable()


@pytest.mark.parametrize("elapsed_ms", [49, 50, 51])
def test_provider_deadline_is_checked_when_the_response_arrives(monkeypatch, elapsed_ms: int) -> None:
    transport = FakeCompletions(_response())
    judge = _judge(transport)
    ticks = iter([NOW, NOW + timedelta(milliseconds=elapsed_ms)])
    monkeypatch.setattr(judge, "_clock", lambda: next(ticks))
    options = JudgeOptions(deadline=NOW + timedelta(milliseconds=50), max_attempts=2)
    session = JudgeSession(judge, options, clock=lambda: NOW)

    if elapsed_ms < 50:
        assert session.call("score", _request()).score == 0.9
        expected = ProviderAttemptStatus.COMPLETED
    else:
        with pytest.raises(JudgeCallError) as captured:
            session.call("score", _request())
        assert captured.value.failure.category is FailureCategory.TIMEOUT
        assert captured.value.failure.code == "judge_deadline_exceeded"
        expected = ProviderAttemptStatus.FAILED

    assert len(transport.calls) == 1
    (attempt,) = session.calls[0].provenance.attempts
    assert attempt.status is expected
    assert attempt.usage is not None and attempt.usage.total_tokens == 120
    budget = CostBudget(0.01)
    budget.charge(session.calls)
    assert budget.spent == pytest.approx(0.00036)
    assert not budget.unverifiable()


@pytest.mark.parametrize(
    ("invalid", "first_total"),
    [('{"score":5,"reason":"out of range"}', 120), ("not json", 120), ("not json", 99), ("not json", None)],
)
def test_sdk_structured_output_error_preserves_usage_before_retry(invalid: str, first_total: int | None) -> None:
    replies = iter([(invalid, first_total), ('{"score":0.9,"reason":"ok"}', 120)])

    def respond(request: httpx.Request) -> httpx.Response:
        content, total = next(replies)
        usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": total}
        return httpx.Response(
            200,
            json={
                "id": "completion",
                "object": "chat.completion",
                "created": 0,
                "model": "example",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": usage if total is not None else None,
            },
        )

    with OpenAI(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(respond))) as client:
        judge = openai_judge(model="example", client=client, input_usd_per_million=2, output_usd_per_million=8)
        session = JudgeSession(judge, JudgeOptions(max_attempts=2))
        assert session.call("score", _request()).score == 0.9

    failed, completed = session.calls[0].provenance.attempts
    assert failed.failure is not None and failed.failure.code == "invalid_structured_output"
    assert completed.status is ProviderAttemptStatus.COMPLETED
    budget = CostBudget(0.01)
    budget.charge(session.calls)
    if first_total == 120:
        assert failed.usage is not None and failed.usage.total_tokens == 120
        assert budget.spent == pytest.approx(0.00072)
        assert not budget.unverifiable()
    else:
        assert failed.usage is None
        assert budget.spent == pytest.approx(0.00036)
        assert budget.unverifiable()
