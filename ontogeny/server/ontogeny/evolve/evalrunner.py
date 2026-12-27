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

"""EvalRunner: the deterministic selection ladder (evolution-loop §4).

L1 static (validate) is run by the promoter. This runner executes L2:
  - query regressions against the live object tables (shape / latency / counts)
  - ACTION TIME-TRAVEL REPLAY: historical revisions are replayed against the
    *candidate* package's rules; outcomes are compared with what humans
    actually did. The system-versioned store makes this a labeled dataset.
LLM-judge is deliberately absent: explanation is never a pass condition.
"""

from __future__ import annotations

import re
import time
from typing import Any

from sqlalchemy import select

from ..action.models import RevisionRow
from ..core import expr as _expr
from ..core.loader import OntologyPackage
from ..engine.service import assemble_row
from ..errors import TypeMismatchError
from ..registry.compiled import compile_package

SYSTEM_COLUMNS = ("_rev", "_valid_from", "_valid_to", "_synced_at")


def declared_columns(compiled, object_type: str) -> list[str]:
    """Columns the query API promises for an object type (derived included)."""
    obj = compiled.objects.get(object_type)
    if obj is None:
        return []
    return [*obj.spec.properties, *SYSTEM_COLUMNS]


def assemble_revision_state(compiled, object_type: str, state: dict | None) -> dict | None:
    """Compute the applicable derived fields without modifying historical audit data."""
    if state is None or state == {"archived": True}:
        return state
    return assemble_row(compiled, object_type, state)


def missing_revision_fields(compiled, object_type: str, state: dict, expressions: list[str]) -> set[str]:
    """Return fields that cannot be established from a historical snapshot.

    A missing key differs from a key explicitly set to None: schema changes
    may have introduced or renamed a field since this revision was recorded.
    Expand expression-derived properties to their stored input fields.
    """
    properties = compiled.objects[object_type].spec.properties
    assembled = assemble_revision_state(compiled, object_type, state)
    missing: set[str] = set()
    visiting: set[str] = set()

    def field(name: str) -> None:
        prop = properties.get(name)
        if prop is not None and prop.derived_kind() == "expr":
            if name in visiting:
                missing.add(name)
                return
            visiting.add(name)
            expression(prop.derived)
            visiting.remove(name)
        elif name not in state:
            missing.add(name)

    def walk(node) -> None:
        if isinstance(node, _expr.Path):
            if len(node.parts) >= 2 and node.parts[0] == "target":
                field(node.parts[1])
                value = assembled.get(node.parts[1])
                for part in node.parts[2:]:
                    if value is None:
                        break  # explicit null is known
                    if not isinstance(value, dict) or part not in value:
                        missing.add(".".join(node.parts[1:]))
                        break
                    value = value[part]
            elif len(node.parts) == 1 and node.parts[0] not in ("target", "parameters", "user", "principal"):
                field(node.parts[0])
        elif isinstance(node, _expr.Bin):
            walk(node.left)
            if node.op == "has" and isinstance(node.left, _expr.Path) and node.left.parts[0] == "target":
                if isinstance(node.right, _expr.Path) and len(node.right.parts) == 1:
                    walk(_expr.Path((*node.left.parts, node.right.parts[0])))
            elif node.op != "has":
                walk(node.right)
        elif isinstance(node, _expr.Un):
            walk(node.operand)
        elif isinstance(node, _expr.Call):
            for child in node.args:
                walk(child)
        elif isinstance(node, _expr.ListLit):
            for child in node.items:
                walk(child)

    def expression(src: str) -> None:
        try:
            walk(_expr.parse(src))
        except _expr.ExpressionError:
            missing.add("<invalid expression>")

    for expr in expressions:
        expression(expr)
    return missing


def bind_revision_parameters(action, raw: dict) -> tuple[dict, set[str]]:
    """Rebind recorded parameters under the selected action contract."""
    bound: dict[str, Any] = {}
    unknown: set[str] = set()
    for name, pdef in action.spec.parameters.items():
        value = raw.get(name, pdef.default)
        if value is None:
            if pdef.required:
                unknown.add(f"parameters.{name}")
            else:
                bound[name] = None
            continue
        try:
            bound[name] = pdef.ptype().coerce(value, prop=name)
        except (TypeMismatchError, ValueError, TypeError):
            unknown.add(f"parameters.{name}")
    return bound, unknown


def missing_revision_parameters(action, raw: dict, bound: dict, expressions: list[str]) -> set[str]:
    """Detect nested historical parameter fields that coercion would invent as null."""
    missing: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, _expr.Path) and len(node.parts) >= 2 and node.parts[0] == "parameters":
            name = node.parts[1]
            if name not in action.spec.parameters:
                missing.add(f"parameters.{name}")
                return
            # An absent top-level parameter uses the current action's declared
            # default, which has already been coerced exactly as at runtime.
            value = raw[name] if name in raw else bound.get(name)
            for part in node.parts[2:]:
                if value is None:
                    break  # an explicitly null parent is known
                if not isinstance(value, dict) or part not in value:
                    missing.add(".".join(node.parts))
                    break
                value = value[part]
        elif isinstance(node, _expr.Bin):
            walk(node.left)
            if node.op == "has" and isinstance(node.left, _expr.Path) and node.left.parts[0] == "parameters":
                if isinstance(node.right, _expr.Path) and len(node.right.parts) == 1:
                    walk(_expr.Path((*node.left.parts, node.right.parts[0])))
            elif node.op != "has":
                walk(node.right)
        elif isinstance(node, _expr.Un):
            walk(node.operand)
        elif isinstance(node, _expr.Call):
            for child in node.args:
                walk(child)
        elif isinstance(node, _expr.ListLit):
            for child in node.items:
                walk(child)

    for expr in expressions:
        try:
            walk(_expr.parse(expr))
        except _expr.ExpressionError:
            missing.add("<invalid expression>")
    return missing


def _parse_since(since: str) -> int:
    m = re.fullmatch(r"(\d+)d", since.strip())
    return int(m.group(1)) if m else 90


class EvalRunner:
    def __init__(self, repo, query_service, agent_broker=None) -> None:
        self.repo = repo
        self.query = query_service
        self.agent_broker = agent_broker

    async def run(
        self,
        session,
        suite,
        *,
        candidate_pkg: OntologyPackage | None = None,
        system_principal: dict | None = None,
    ) -> dict[str, Any]:
        principal = system_principal or {"id": "eval-runner", "Role": {"eval"}}
        compiled = compile_package(candidate_pkg) if candidate_pkg is not None else self.query.compiled
        report: dict[str, Any] = {"cases": [], "passed": True}

        for case in suite.spec.queries:
            q = case.query
            object_type = str(q.get("object"))
            started = time.perf_counter()
            error: str | None = None
            objects: list[dict] = []
            try:
                out = await self.query.query(
                    session,
                    object_type,
                    principal,
                    filt=q.get("filter"),
                    sort=q.get("sort"),
                    limit=int(q.get("limit") or 100),
                )
                objects = out["objects"]
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            latency = round((time.perf_counter() - started) * 1000, 2)
            ok = error is None
            details: dict[str, Any] = {"latency_ms": latency, "rows": len(objects)}
            if ok and case.expect.columns:
                # Validate against the *declared schema*, never against the rows
                # that happen to exist: an empty result is a legitimate outcome,
                # and gating on it would keep the suite red (blocking the RSI
                # loop) whenever a filter matches nothing.
                schema = set(declared_columns(compiled, object_type))
                details["missing_columns"] = sorted(set(case.expect.columns) - schema)
                ok = not details["missing_columns"]
            if ok and case.expect.min_rows is not None:
                ok = len(objects) >= case.expect.min_rows
                details["min_rows"] = case.expect.min_rows
            if ok and case.expect.max_latency_ms is not None:
                ok = latency <= case.expect.max_latency_ms
                details["latency_budget"] = case.expect.max_latency_ms
            if ok and case.expect.row_count_max is not None:
                ok = len(objects) <= case.expect.row_count_max
            report["cases"].append({"name": case.name, "kind": "query", "ok": ok, **details, "error": error})
            report["passed"] = report["passed"] and ok

        for case in suite.spec.replays:
            days = _parse_since(case.since)
            cutoff = _dt_now_minus_days(days)
            revisions = (
                (
                    await session.execute(
                        select(RevisionRow)
                        .where(
                            RevisionRow.action == case.action,
                            RevisionRow.outcome == "executed",
                            RevisionRow.created_at >= cutoff,
                        )
                        .order_by(RevisionRow.created_at)
                    )
                )
                .scalars()
                .all()
            )
            action_res = compiled.actions.get(case.action)
            if action_res is None:
                report["cases"].append(
                    {
                        "kind": "replay",
                        "action": case.action,
                        "ok": False,
                        "error": "action missing in candidate package",
                    }
                )
                report["passed"] = False
                continue
            total = matched = after_rejected = 0
            unknown: list[dict[str, Any]] = []
            for rev in revisions:
                if rev.object_type != action_res.spec.target:
                    continue  # this action now targets a different object type
                # the revision's own before/after snapshots are the truth: a
                # `get(at=rev.created_at)` lands exactly on the new version's
                # _valid_from boundary and silently returns the AFTER state,
                # which made any outcomes-match assertion unsatisfiable
                before = (
                    rev.before
                    if rev.before is not None
                    else await self.repo.get(session, action_res.spec.target, rev.object_id, at=rev.created_at)
                )
                after = (
                    rev.after
                    if rev.after is not None
                    else await self.repo.get(session, action_res.spec.target, rev.object_id)
                )
                if before is None:
                    # not replayable: the revision predates the current package's
                    # target binding (action retargeted / object type renamed), so
                    # the object does not exist under this type. It is not
                    # evidence either way and must stay out of the denominator --
                    # counting it made `after_rejected == total` impossible and
                    # kept the suite red forever after a retargeting.
                    continue
                rules = [r.expr for r in action_res.spec.rules]
                raw_params = rev.params or {}
                params, missing = bind_revision_parameters(action_res, raw_params)
                missing |= missing_revision_parameters(action_res, raw_params, params, rules)
                missing |= missing_revision_fields(compiled, action_res.spec.target, before, rules)
                if after is not None and after != {"archived": True} and case.expect.no_double_close:
                    missing |= missing_revision_fields(compiled, action_res.spec.target, after, rules)
                if missing:
                    unknown.append({"revision": rev.id, "missing_fields": sorted(missing)})
                    continue
                before = assemble_revision_state(compiled, action_res.spec.target, before)
                after = assemble_revision_state(compiled, action_res.spec.target, after)
                ctx = _expr.ExprContext(target=before, parameters=params, principal={"id": rev.principal})
                try:
                    rules_ok = all(bool(_expr.evaluate(r.expr, ctx)) for r in action_res.spec.rules)
                    # The runtime rejects archived objects before evaluating rules.
                    rejects_after = after == {"archived": True}
                    if after is not None and not rejects_after and case.expect.no_double_close:
                        ctx2 = _expr.ExprContext(target=after, parameters=params, principal={"id": rev.principal})
                        rejects_after = not all(bool(_expr.evaluate(r.expr, ctx2)) for r in action_res.spec.rules)
                except _expr.ExpressionError as exc:
                    unknown.append({"revision": rev.id, "error": str(exc)})
                    continue
                total += 1
                matched += int(rules_ok)
                after_rejected += int(rejects_after)
            ok = not unknown
            expectations: dict[str, Any] = {"replays": total, "outcome_matches": matched}
            if unknown:
                expectations["unknown_revisions"] = unknown
            if total and case.expect.outcomes_match is not None:
                ok = ok and matched / total >= case.expect.outcomes_match
            if total and case.expect.no_double_close:
                expectations["after_state_rejections"] = after_rejected
                ok = ok and after_rejected == total
            report["cases"].append({"kind": "replay", "action": case.action, "ok": ok, **expectations})
            report["passed"] = report["passed"] and ok

        for case in getattr(suite.spec, "agents", []) or []:
            ok, details = await self._run_agent_case(session, case, compiled if candidate_pkg is not None else None)
            report["cases"].append({"name": case.name, "kind": "agent", "ok": ok, **details})
            report["passed"] = report["passed"] and ok

        if not report["cases"]:
            report["passed"] = False
            report["error"] = "no executable eval cases"

        return report

    async def _run_agent_case(self, source_session, case, candidate=None) -> tuple[bool, dict[str, Any]]:
        """Replay a trajectory through the broker against a disposable snapshot."""

        details: dict[str, Any] = {"plugin": case.plugin, "steps": len(case.script)}
        if self.agent_broker is None:
            return False, {**details, "error": "agent eval requires the broker (service not wired)"}
        from .agent_eval import isolated_agent_broker

        async def run_once(broker) -> list[str]:
            sess = await broker.open_session(case.plugin, f"eval:{case.name}")
            outcomes: list[str] = []
            for step in case.script:
                out = await broker.call_tool(sess["id"], str(step.get("tool")), dict(step.get("args") or {}))
                outcomes.append(classify(str(out.get("outcome"))))
            await broker.finish_session(sess["id"], {"eval": case.name})
            return outcomes

        try:
            live_compiled = self.agent_broker.sc.compiled
            async with isolated_agent_broker(source_session, live_compiled, candidate or live_compiled, case) as broker:
                first = await run_once(broker)
                second = await run_once(broker) if case.expect.idempotent else None
        except Exception as exc:
            return False, {**details, "error": f"{type(exc).__name__}: {exc}"}

        if case.expect.outcomes and first != list(case.expect.outcomes):
            return False, {**details, "expected": list(case.expect.outcomes), "actual": first}
        details["outcomes"] = first

        if second is not None:
            # A refusal on replay only counts if the first write succeeded.
            details["replay"] = second
            for idx, step in enumerate(case.script):
                tool = str(step.get("tool", ""))
                if not tool.startswith("act_"):
                    continue
                if first[idx] != "ok":
                    return False, {
                        **details,
                        "error": f"step {idx} ({tool}) expected success on first run, got {first[idx]!r}",
                    }
                # An archived target is gone, and a caller-supplied create
                # key already exists. Both can stop replay before rule checks.
                if second[idx] in {"rejected", "denied", "not_found", "revision_conflict"}:
                    continue
                if second[idx] == "ok":
                    return False, {**details, "error": f"step {idx} ({tool}) executed twice"}
                return False, {
                    **details,
                    "error": f"step {idx} ({tool}) unexpected replay outcome {second[idx]!r}",
                }
        return True, details


_SUCCESS = {"ok", "executed"}
_DENIED = {"POLICY_DENIED", "denied_policy", "AGENT_TOOL_NOT_ALLOWED"}
_REJECTED = {"RULE_REJECTED", "rejected_rule"}


def classify(outcome: str) -> str:
    """Collapse a tool-call outcome to a stable class for eval assertions."""
    if outcome in _SUCCESS:
        return "ok"
    if outcome in _DENIED:
        return "denied"
    if outcome in _REJECTED:
        return "rejected"
    return outcome.lower()


def _dt_now_minus_days(days: int):
    import datetime as _dt

    return _dt.datetime.now(_dt.UTC) - _dt.timedelta(days=days)
