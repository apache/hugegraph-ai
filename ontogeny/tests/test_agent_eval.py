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
# specific language governing permissions and
# limitations under the License.

"""M3: AgentCase eval -- scripted trajectories replayed through the real
broker as a deterministic selection function for agent-affecting changes.
"""

from __future__ import annotations

import shutil

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from ontogeny.action.models import OutboxRow, RevisionRow
from ontogeny.agent.models import AgentSessionRow, AgentStepRow
from ontogeny.config import Settings
from ontogeny.core import load_package
from ontogeny.core.models import FunctionExecution, Rule
from ontogeny.demo import seed_from_package
from ontogeny.service import ServiceContext

PLUGIN = """\
apiVersion: ontogeny/v1
kind: AgentPlugin
metadata:
  name: product-copilot
  display: Product copilot
spec:
  principal:
    id: "agent:product-copilot"
    Role: [product]
    site: hq
  transport: { kind: local }
  tools:
    allow: [describe_ontology, search_tapeout_version, act_tapeout]
  approval: { writes: auto, auto_actions: [act_tapeout] }
  budget: { steps: 25, wall_ms: 60000, writes_per_session: 5 }
"""

SUITE = """\
apiVersion: ontogeny/v1
kind: EvalSuite
metadata:
  name: planning-suite
spec:
  agents:
  - name: copilot-tapes-out-and-is-idempotent
    plugin: product-copilot
    script:
    - tool: search_tapeout_version
      args: { filter: { field: status, op: eq, value: PLANNED }, limit: 5 }
    - tool: act_tapeout
      args: { parameters: {}, target_id: TO-A1 }
    expect:
      outcomes: [ok, ok]
      idempotent: true
"""


@pytest_asyncio.fixture()
async def sc(golden_pkg_path, tmp_path):
    root = tmp_path / "pkg"
    shutil.copytree(golden_pkg_path, root)
    (root / "agents").mkdir(exist_ok=True)
    # the package ships its own plugins; these tests exercise one injected
    # plugin in isolation, so start the copy from an empty agents/ dir
    for f in (root / "agents").glob("*.yaml"):
        f.unlink()
    (root / "agents" / "copilot.yaml").write_text(PLUGIN, encoding="utf-8")
    (root / "evals" / "planning.yaml").write_text(SUITE, encoding="utf-8")
    src = tmp_path / "erp.db"
    # the package owns its source data: execute its own seed SQL so the tables
    # match the ontology exactly
    seed_from_package(golden_pkg_path, src, force=True)
    settings = Settings(
        dev_auth=True,
        db_dsn=f"sqlite+aiosqlite:///{tmp_path / 'main.db'}",
        env={"ERP_DSN": f"sqlite+aiosqlite:///{src}", "FAB_WEBHOOK": "https://fab-portal.example.test/hook"},
    )
    ctx = ServiceContext(settings, str(root))
    await ctx.initialize()
    for t in ctx.compiled.objects:
        await ctx.sync(t)
    return ctx


class TestAgentEval:
    async def test_eval_writes_only_to_isolated_snapshots(self, sc, monkeypatch):
        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        suite.spec.agents.append(suite.spec.agents[0].model_copy(deep=True))
        suite.spec.agents[1].name = "second-independent-case"

        async def forbidden(*args, **kwargs):
            raise AssertionError("evaluation used the live broker/runtime")

        monkeypatch.setattr(sc.agents, "call_tool", forbidden)
        monkeypatch.setattr(sc.runtime, "execute", forbidden)
        async with sc.sessionmaker() as s:
            before = await sc.repo.get(s, "tapeout-version", "TO-A1")
            counts = [
                await s.scalar(select(func.count()).select_from(m))
                for m in (RevisionRow, OutboxRow, AgentSessionRow, AgentStepRow)
            ]
            first = await sc.eval_runner.run(s, suite)
            second = await sc.eval_runner.run(s, suite)
            assert [c["outcomes"] for c in first["cases"]] == [["ok", "ok"], ["ok", "ok"]]
            assert [c["replay"] for c in first["cases"]] == [c["replay"] for c in second["cases"]]
            assert all(c["ok"] for c in first["cases"] + second["cases"])
            assert await sc.repo.get(s, "tapeout-version", "TO-A1") == before
            assert counts == [
                await s.scalar(select(func.count()).select_from(m))
                for m in (RevisionRow, OutboxRow, AgentSessionRow, AgentStepRow)
            ]

    async def test_candidate_action_rules_are_used(self, sc):
        suite = sc.compiled.eval_suites["planning-suite"]
        candidate = load_package(sc.package_root)
        action = candidate.find("Action", "tapeout")
        action.spec.rules[0].expr = "false"
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        assert not report["cases"][0]["ok"]
        assert report["cases"][0]["actual"] == ["ok", "rejected"]

    async def test_webhook_effect_is_never_delivered(self, sc, monkeypatch):
        candidate = load_package(sc.package_root)
        action = candidate.find("Action", "tapeout")
        next(effect for effect in action.spec.effects if effect.kind == "webhook").when = None

        async def forbidden(*args, **kwargs):
            raise AssertionError("evaluation attempted an HTTP delivery")

        monkeypatch.setattr(httpx.AsyncClient, "post", forbidden)
        suite = sc.compiled.eval_suites["planning-suite"]
        async with sc.sessionmaker() as s:
            before = await s.scalar(select(func.count()).select_from(OutboxRow))
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
            assert report["cases"][0]["ok"], report
            assert await s.scalar(select(func.count()).select_from(OutboxRow)) == before

    async def test_function_backed_action_fails_closed(self, sc):
        candidate = load_package(sc.package_root)
        action = candidate.find("Action", "tapeout")
        action.spec.execution = FunctionExecution(kind="function", entry="capacity.py:capacity")
        suite = sc.compiled.eval_suites["planning-suite"]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        assert not report["cases"][0]["ok"]
        assert "cannot execute function-backed tool" in report["cases"][0]["error"]

    async def test_function_tool_fails_closed(self, sc):
        candidate = load_package(sc.package_root)
        candidate.find("AgentPlugin", "product-copilot").spec.tools.allow.append("call_analyze_yield_loss")
        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        suite.spec.agents[0].script = [
            {"tool": "call_analyze_yield_loss", "args": {"parameters": {"test_id": "WT-501"}}}
        ]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        assert not report["cases"][0]["ok"]
        assert "cannot execute function-backed tool" in report["cases"][0]["error"]

    async def test_incompatible_candidate_schema_fails_closed(self, sc):
        candidate = load_package(sc.package_root)
        candidate.find("ObjectType", "tapeout-version").spec.properties["mask_cost"].type = "string"
        suite = sc.compiled.eval_suites["planning-suite"]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        assert not report["cases"][0]["ok"]
        assert "incompatible eval snapshot" in report["cases"][0]["error"]

    async def test_scripted_replay_passes_on_rule_rejection(self, sc):
        suite = sc.compiled.eval_suites["planning-suite"]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite)
        case = report["cases"][0]
        assert case["kind"] == "agent"
        assert case["ok"], case
        assert case["outcomes"] == ["ok", "ok"]
        # idempotency: the replay must show the second tapeout refused by rules
        # (TO-A1 is FAB after the first run, and only PLANNED versions tape out)
        assert "replay" in case
        assert case["replay"][1] == "rejected"

    async def test_replay_of_archive_and_keyed_create(self, sc):
        candidate = load_package(sc.package_root)
        plugin = candidate.find("AgentPlugin", "product-copilot").spec
        plugin.principal.Role.append("fab")
        tools = ["act_retract_wafer_test", "act_create_tapeout_version"]
        plugin.tools.allow.extend(tools)
        plugin.approval.auto_actions.extend(tools)
        # Use a caller-supplied key instead of generating a fresh ID on replay.
        create = candidate.find("Action", "create-tapeout-version")
        create.spec.effects[0].properties["version_id"] = "parameters.project"

        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        suite.spec.agents[0].script = [
            {"tool": tools[0], "args": {"target_id": "WT-501", "parameters": {"reason": "duplicate"}}},
            {"tool": tools[1], "args": {"parameters": {"project": "TO-EVAL"}}},
        ]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        case = report["cases"][0]
        assert case["outcomes"] == ["ok", "ok"], case
        assert case["replay"] == ["not_found", "revision_conflict"]
        assert case["ok"], case
        assert report["passed"]

    async def test_replay_expression_error_does_not_prove_idempotency(self, sc):
        candidate = load_package(sc.package_root)
        plugin = candidate.find("AgentPlugin", "product-copilot").spec
        plugin.principal.Role.append("fab")
        tool = "act_retract_wafer_test"
        plugin.tools.allow.append(tool)
        plugin.approval.auto_actions.append(tool)
        # The first run archives the target. On replay the rule cannot evaluate its quantity.
        retract = candidate.find("Action", "retract-wafer-test")
        retract.spec.rules.append(Rule(expr="target.tested_qty * 1 >= 0"))

        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        suite.spec.agents[0].script = [
            {"tool": tool, "args": {"target_id": "WT-501", "parameters": {"reason": "duplicate"}}}
        ]
        suite.spec.agents[0].expect.outcomes = ["ok"]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        case = report["cases"][0]
        assert case["outcomes"] == ["ok"], case
        assert case["replay"] == ["expr_error"]
        assert not case["ok"]
        assert not report["passed"]
        assert "unexpected replay outcome" in case["error"]

    async def test_scripted_replay_detects_double_apply(self, sc):
        suite = sc.compiled.eval_suites["planning-suite"]
        candidate = load_package(sc.package_root)
        # Leave the version PLANNED so the same action can execute again.
        del candidate.find("Action", "tapeout").spec.effects[0].set["status"]
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        case = report["cases"][0]
        assert not case["ok"]
        assert case["replay"][1] == "ok"
        assert "executed twice" in case["error"]

    async def test_exhausted_step_budget_does_not_prove_idempotency(self, sc):
        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        # Request only the idempotency check. The search consumes the one
        # available step, so neither run reaches the tapeout action.
        suite.spec.agents[0].expect.outcomes = []
        candidate = load_package(sc.package_root)
        candidate.find("AgentPlugin", "product-copilot").spec.budget.steps = 1
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        case = report["cases"][0]
        assert case["outcomes"] == case["replay"] == ["ok", "agent_budget_exceeded"]
        assert not case["ok"]
        assert not report["passed"]
        assert "act_tapeout" in case["error"]

    @pytest.mark.parametrize("refusal", ["denied", "rejected"])
    async def test_refusal_on_both_runs_does_not_prove_idempotency(self, sc, refusal):
        suite = sc.compiled.eval_suites["planning-suite"].model_copy(deep=True)
        suite.spec.agents[0].expect.outcomes = []
        candidate = load_package(sc.package_root)
        if refusal == "denied":
            candidate.find("AgentPlugin", "product-copilot").spec.tools.allow.remove("act_tapeout")
        else:
            candidate.find("Action", "tapeout").spec.rules[0].expr = "false"
        async with sc.sessionmaker() as s:
            report = await sc.eval_runner.run(s, suite, candidate_pkg=candidate)
        case = report["cases"][0]
        assert case["outcomes"] == case["replay"] == ["ok", refusal]
        assert not case["ok"]
        assert not report["passed"]
        assert "act_tapeout" in case["error"]
        assert "first run" in case["error"]

    async def test_outcome_mismatch_fails_the_case(self, sc):
        """A candidate that changes behaviour (here: the write tool leaves the
        plugin's allow list) must turn the suite red -- the selection function
        biting. The broker serves the COMPILED snapshot, so that is what the
        test swaps, exactly like a promotion would."""
        from dataclasses import replace as dc_replace

        suite = sc.compiled.eval_suites["planning-suite"]
        plug = sc.compiled.agent_plugins["product-copilot"]
        stripped = plug.model_copy(deep=True)
        stripped.spec.tools.allow = [t for t in stripped.spec.tools.allow if t != "act_tapeout"]
        original_compiled = sc.compiled
        sc.compiled = dc_replace(original_compiled, agent_plugins={"product-copilot": stripped})
        try:
            async with sc.sessionmaker() as s:
                report = await sc.eval_runner.run(s, suite)
            case = report["cases"][0]
            assert not case["ok"], case
            assert case["actual"] == ["ok", "denied"]
        finally:
            sc.compiled = original_compiled
