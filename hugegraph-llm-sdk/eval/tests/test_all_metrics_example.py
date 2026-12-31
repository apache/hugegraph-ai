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

import runpy
from datetime import UTC, datetime
from pathlib import Path

import pytest

import hugegraph_llm_eval as sdk
from hugegraph_llm_eval.contracts.domain.evaluation import EvaluationRecordStatus, EvaluationRunStatus, Measurement
from hugegraph_llm_eval.contracts.errors import FailureCategory, FailureDetail
from hugegraph_llm_eval.contracts.identity import EvaluationRecordId, EvaluationRunId, EvaluatorRef


def _result(status: EvaluationRecordStatus, *, measured: bool = False) -> sdk.EvaluationResult:
    run_id = EvaluationRunId.new()
    failure = None
    if status is EvaluationRecordStatus.FAILED:
        failure = FailureDetail(
            category=FailureCategory.INVALID_INPUT, code="invalid_input", message="bad input", retryable=False
        )
    record = sdk.EvaluationRecord(
        run_id=run_id,
        record_id=EvaluationRecordId.new(),
        invocation_key="sample",
        evaluator=EvaluatorRef(namespace="test", name="sample", revision="v1"),
        status=status,
        measurements=(Measurement(name="sample", value=0.0, unit="ratio"),) if measured else (),
        failure=failure,
        reason="sample",
        attempts=1,
        latency_ms=0,
        created_at=datetime.now(UTC),
    )
    run_status = EvaluationRunStatus.FAILED if failure else EvaluationRunStatus.COMPLETED
    return sdk.EvaluationResult(run_id, run_status, (record,))


@pytest.mark.parametrize(
    ("group", "status", "exit_code"),
    [
        ("retrieval", EvaluationRecordStatus.FAILED, 1),
        ("answers", EvaluationRecordStatus.COMPLETED, 1),
        ("batch", EvaluationRecordStatus.FAILED, 1),
        ("batch", EvaluationRecordStatus.COMPLETED, 1),
        ("answers", EvaluationRecordStatus.NOT_APPLICABLE, 0),
        ("batch", EvaluationRecordStatus.NOT_APPLICABLE, 0),
    ],
)
def test_all_metrics_reports_every_group_before_exiting(monkeypatch, capsys, group, status, exit_code) -> None:
    examples = Path(__file__).parents[1] / "examples"
    monkeypatch.syspath_prepend(str(examples))
    monkeypatch.delenv("EVAL_JUDGE_MODEL", raising=False)
    measured = _result(EvaluationRecordStatus.COMPLETED, measured=True)
    target = _result(status)

    def evaluate(evaluators, sample, *, options):
        return target if options.request_key == group else measured

    monkeypatch.setattr(sdk, "evaluate", evaluate)
    monkeypatch.setattr(
        sdk, "evaluate_many", lambda *args, **kwargs: (measured, target if group == "batch" else measured)
    )
    try:
        runpy.run_path(str(examples / "all_metrics.py"), run_name="__main__")
    except SystemExit as exc:
        assert exc.code == exit_code
    else:
        assert exit_code == 0
    out = capsys.readouterr().out
    assert "graph extraction:" in out
    assert "batch: 2 samples" in out
    if status is EvaluationRecordStatus.FAILED:
        assert "failure invalid_input: bad input" in out
