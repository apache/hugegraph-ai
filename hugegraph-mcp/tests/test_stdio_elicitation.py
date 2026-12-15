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

import asyncio
import time

from hugegraph_mcp.approvals import InMemoryApprovalStore
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.elicitation import confirm_plan_via_elicitation
from hugegraph_mcp.plan_store import SQLitePlanStore
from hugegraph_mcp.write_plan import GraphTarget, OperationPlan, PlanStatus, WritePlan


def _save_issued_plan(tmp_path, *, expires_at: int = 4_102_444_800) -> tuple[MCPConfig, SQLitePlanStore, WritePlan]:
    cfg = MCPConfig(state_dir=tmp_path, readonly=False, confirmation_mode="elicitation", transport="stdio")
    store = SQLitePlanStore(tmp_path)
    plan = WritePlan(
        plan_id="wp-elicit-1",
        tool_name="prepare_write_tool",
        graph_target=GraphTarget("http://127.0.0.1:8080", "hugegraph", "DEFAULT"),
        principal="admin",
        operations=(
            OperationPlan(
                operation_id="op-1",
                kind="DELETE_EDGE",
                target={"id": "e-1"},
                expected_state={"exists": True},
                desired_state={"exists": False},
            ),
        ),
        payload_digest="digest-123",
        schema_fingerprint=None,
        status=PlanStatus.ISSUED,
        created_at=100,
        expires_at=expires_at,
    )
    store.save_plan(plan)
    return cfg, store, plan


def test_elicitation_decline_and_cancel_leave_plan_unclaimed(tmp_path):
    cfg, store, _plan = _save_issued_plan(tmp_path)

    class _DeclineCtx:
        async def elicit(self, message, response_type=bool):
            return type("_Resp", (), {"action": "decline", "data": False})()

    approved, err, rec = asyncio.run(confirm_plan_via_elicitation(_DeclineCtx(), "wp-elicit-1", cfg=cfg))
    assert approved is False
    assert err["error"]["details"]["reason_code"] == "ELICITATION_DECLINED"
    assert rec is None
    assert store.get_plan("wp-elicit-1").status is PlanStatus.ISSUED
    assert store.get_plan_record("wp-elicit-1")["lease_owner"] is None


def test_elicitation_unsupported_and_timeout_do_not_consume_plan(tmp_path):
    cfg, store, _plan = _save_issued_plan(tmp_path)

    approved, err, _ = asyncio.run(confirm_plan_via_elicitation(object(), "wp-elicit-1", cfg=cfg))
    assert approved is False
    assert err["error"]["details"]["reason_code"] == "ELICITATION_UNSUPPORTED"

    class _SlowCtx:
        async def elicit(self, message, response_type=bool):
            await asyncio.sleep(0.2)
            return True

    approved2, err2, _ = asyncio.run(
        confirm_plan_via_elicitation(_SlowCtx(), "wp-elicit-1", cfg=cfg, timeout_seconds=0.01)
    )
    assert approved2 is False
    assert err2["error"]["details"]["reason_code"] == "ELICITATION_TIMEOUT"
    assert store.get_plan("wp-elicit-1").status is PlanStatus.ISSUED


def test_elicitation_accept_records_approval_and_checks_expiry_during_wait(tmp_path):
    cfg, store, _plan = _save_issued_plan(tmp_path, expires_at=int(time.time()) + 5)
    approvals = InMemoryApprovalStore()

    class _AcceptCtx:
        async def elicit(self, message, response_type=bool):
            assert store.get_plan_record("wp-elicit-1")["lease_owner"] is None
            return type("_Resp", (), {"action": "accept", "data": True})()

    approved, err, rec = asyncio.run(
        confirm_plan_via_elicitation(_AcceptCtx(), "wp-elicit-1", cfg=cfg, approval_store=approvals)
    )
    assert approved is True
    assert err is None
    assert rec is not None
    assert rec.method == "stdio_elicitation"
    assert len(approvals.for_plan("wp-elicit-1")) == 1


def test_modern_fastmcp_client_elicitation_accept_decline_cancel_and_unsupported(tmp_path, monkeypatch):
    from fastmcp import Client
    from fastmcp.client.elicitation import ElicitResult

    from hugegraph_mcp import server

    cfg, store, _plan = _save_issued_plan(tmp_path)
    executed: list[str] = []

    def _fake_confirm_write(*, plan_id: str) -> dict:
        executed.append(plan_id)
        return {"ok": True, "data": {"plan_id": plan_id, "status": "APPLIED"}, "error": None}

    monkeypatch.setattr(server, "confirm_write", _fake_confirm_write)
    mcp_server = server.create_server(cfg, toolset="core")

    async def _run() -> None:
        # 1. Client without elicitation capability gets clean ELICITATION_UNSUPPORTED without executing.
        async with Client(mcp_server) as no_elicit_client:
            res_unsup = await no_elicit_client.call_tool("confirm_write_tool", {"plan_id": "wp-elicit-1"})
            assert res_unsup.data["ok"] is False
            assert res_unsup.data["error"]["details"]["reason_code"] == "ELICITATION_UNSUPPORTED"
            assert executed == []

        # 2. Decline leaves plan ISSUED and does not execute.
        async def _decline_handler(message, response_type, params, context):
            assert "wp-elicit-1" in message
            return ElicitResult(action="decline")

        async with Client(mcp_server, elicitation_handler=_decline_handler) as decline_client:
            res_declined = await decline_client.call_tool("confirm_write_tool", {"plan_id": "wp-elicit-1"})
            assert res_declined.data["ok"] is False
            assert res_declined.data["error"]["details"]["reason_code"] == "ELICITATION_DECLINED"
            assert executed == []

        # 3. Cancel leaves plan ISSUED and does not execute.
        async def _cancel_handler(message, response_type, params, context):
            return ElicitResult(action="cancel")

        async with Client(mcp_server, elicitation_handler=_cancel_handler) as cancel_client:
            res_cancelled = await cancel_client.call_tool("confirm_write_tool", {"plan_id": "wp-elicit-1"})
            assert res_cancelled.data["ok"] is False
            assert res_cancelled.data["error"]["details"]["reason_code"] == "ELICITATION_CANCELLED"
            assert executed == []

        # 4. Accept completes SEP-2322 InputRequiredResult round-trip and executes the write plan.
        prompts_seen: list[str] = []

        async def _accept_handler(message, response_type, params, context):
            prompts_seen.append(message)
            return True

        async with Client(mcp_server, elicitation_handler=_accept_handler) as accept_client:
            res_ok = await accept_client.call_tool("confirm_write_tool", {"plan_id": "wp-elicit-1"})
            assert res_ok.data["ok"] is True
            assert res_ok.data["data"]["status"] == "APPLIED"
            assert prompts_seen and "wp-elicit-1" in prompts_seen[0]
            assert executed == ["wp-elicit-1"]

    asyncio.run(_run())
    assert store.get_plan("wp-elicit-1").status is PlanStatus.ISSUED


def test_elicitation_mode_rejects_legacy_confirmation_paths(tmp_path, monkeypatch):
    from fastmcp import Client

    from hugegraph_mcp import server

    cfg = MCPConfig(
        state_dir=tmp_path,
        readonly=False,
        confirmation_mode="elicitation",
        transport="stdio",
        core_profile="compat",
    )
    called: list[str] = []

    def _forbid_exec(*args, **kwargs):
        called.append("executed")
        raise AssertionError("Legacy write workflow must not execute under elicitation mode")

    monkeypatch.setattr(server, "manage_schema", _forbid_exec)
    monkeypatch.setattr(server, "manage_graph_data", _forbid_exec)
    monkeypatch.setattr(server, "mutate_graph_properties", _forbid_exec)

    mcp_server = server.create_server(cfg, toolset="core")

    async def _run() -> None:
        async with Client(mcp_server) as client:
            schema_res = await client.call_tool(
                "apply_schema_tool",
                {
                    "mode": "apply",
                    "operations": [{"type": "create_property_key", "name": "age", "data_type": "INT"}],
                    "confirm": True,
                },
            )
            assert schema_res.data["ok"] is False
            assert schema_res.data["error"]["type"] == "FEATURE_DISABLED"
            assert schema_res.data["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

            delete_res = await client.call_tool(
                "delete_graph_data_tool",
                {
                    "change_plan": {"operations": [{"op": "delete_edge", "id": "e-1"}]},
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert delete_res.data["ok"] is False
            assert delete_res.data["error"]["type"] == "FEATURE_DISABLED"
            assert delete_res.data["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

            mutate_res = await client.call_tool(
                "mutate_graph_properties_tool",
                {
                    "target": "vertex",
                    "operation": "append",
                    "id": "1:alice",
                    "properties": {"age": 30},
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert mutate_res.data["ok"] is False
            assert mutate_res.data["error"]["type"] == "FEATURE_DISABLED"
            assert mutate_res.data["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

            ingest_res = await client.call_tool(
                "import_graph_data_tool",
                {
                    "mode": "ingest",
                    "graph_data": {"vertices": [], "edges": []},
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert ingest_res.data["ok"] is False
            assert ingest_res.data["error"]["type"] == "FEATURE_DISABLED"
            assert ingest_res.data["error"]["details"]["reason_code"] == "ELICITATION_REQUIRED"

    asyncio.run(_run())
    assert called == []
