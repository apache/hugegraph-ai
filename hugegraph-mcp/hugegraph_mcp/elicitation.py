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

"""Interactive MCP stdio elicitation gate before write execution."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import threading
import time
from typing import Any

from hugegraph_mcp.approvals import (
    ApprovalRecord,
    InMemoryApprovalStore,
    build_approval_record,
    get_default_approval_store,
)
from hugegraph_mcp.config import MCPConfig, get_effective_config
from hugegraph_mcp.envelope import ErrorType, envelope_err
from hugegraph_mcp.plan_store import plan_store_from_config
from hugegraph_mcp.runtime import get_current_actor
from hugegraph_mcp.stores.base import Actor, default_stdio_actor
from hugegraph_mcp.target_context import resolve_target_from_config, target_mismatch_details
from hugegraph_mcp.write_plan import PlanStatus

_CONFIRM_INPUT_KEY = "confirm"
_CHALLENGE_LOCK = threading.Lock()
_PENDING_CHALLENGES: dict[str, dict[str, Any]] = {}
_MAX_PENDING_CHALLENGES = 1024


def _prune_expired_challenges_locked(now_mono: float) -> None:
    expired = [cid for cid, item in _PENDING_CHALLENGES.items() if item["deadline_mono"] <= now_mono]
    for cid in expired:
        _PENDING_CHALLENGES.pop(cid, None)
    while len(_PENDING_CHALLENGES) >= _MAX_PENDING_CHALLENGES:
        oldest_key = next(iter(_PENDING_CHALLENGES))
        _PENDING_CHALLENGES.pop(oldest_key, None)


def _issue_challenge(
    *,
    plan_id: str,
    payload_digest: str,
    actor_key: str,
    target: tuple[str, str, str, str],
    expires_at: int,
    timeout_seconds: float,
) -> tuple[str, float]:
    now_wall = time.time()
    now_mono = time.monotonic()
    challenge_id = secrets.token_urlsafe(24)
    with _CHALLENGE_LOCK:
        _prune_expired_challenges_locked(now_mono)
        _PENDING_CHALLENGES[challenge_id] = {
            "plan_id": plan_id,
            "payload_digest": payload_digest,
            "actor_key": actor_key,
            "target": list(target),
            "expires_at": expires_at,
            "requested_at": now_wall,
            "deadline_mono": now_mono + max(0.0, float(timeout_seconds)),
        }
    return challenge_id, now_wall


def _consume_challenge(challenge_id: str) -> dict[str, Any] | None:
    now_mono = time.monotonic()
    with _CHALLENGE_LOCK:
        entry = _PENDING_CHALLENGES.pop(challenge_id, None)
        _prune_expired_challenges_locked(now_mono)
    return entry


def _is_modern_protocol_context(ctx: Any) -> bool:
    checker = getattr(ctx, "_is_modern_protocol", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return False


def _client_supports_elicitation(ctx: Any) -> bool:
    """Return False when the active MCP session explicitly lacks elicitation capability."""
    session = getattr(ctx, "session", None)
    if session is None or not hasattr(session, "check_client_capability"):
        return True
    try:
        import mcp.types as mcp_types

        return bool(
            session.check_client_capability(mcp_types.ClientCapabilities(elicitation=mcp_types.ElicitationCapability()))
        )
    except Exception:
        return True


def _build_request_state(
    *,
    challenge_id: str,
    plan_id: str,
    payload_digest: str,
    actor_key: str,
    target: tuple[str, str, str, str],
    expires_at: int,
    requested_at: float,
) -> str:
    return json.dumps(
        {
            "challenge_id": challenge_id,
            "plan_id": plan_id,
            "payload_digest": payload_digest,
            "actor_key": actor_key,
            "target": list(target),
            "expires_at": expires_at,
            "requested_at": requested_at,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _decode_modern_elicit_response(raw_response: Any) -> tuple[str | None, Any]:
    action = getattr(raw_response, "action", None)
    if action != "accept":
        return action, False
    if hasattr(raw_response, "data"):
        return action, raw_response.data
    content = getattr(raw_response, "content", None)
    try:
        from fastmcp.server.elicitation import handle_elicit_accept, parse_elicit_response_type

        accepted = handle_elicit_accept(parse_elicit_response_type(bool), content)
        return action, accepted.data
    except Exception:
        if isinstance(content, dict) and "value" in content:
            return action, content["value"]
        return action, False


def _format_elicitation_message(plan: Any) -> str:
    op_kinds = ", ".join(op.kind for op in plan.operations)
    return (
        f"Confirm HugeGraph write plan {plan.plan_id}?\n"
        f"- Target: {plan.graph_target.graph_url} ({plan.graph_target.graphspace}/{plan.graph_target.graph_name})\n"
        f"- Operations: {op_kinds}\n"
        f"- Digest: {plan.payload_digest}\n"
        f"- Expires at: {plan.expires_at}\n"
        "This mutation may be irreversible."
    )


async def confirm_plan_via_elicitation(
    ctx: Any,
    plan_id: str,
    *,
    cfg: MCPConfig | None = None,
    actor: Actor | None = None,
    approval_store: InMemoryApprovalStore | None = None,
    timeout_seconds: float = 60.0,
) -> tuple[bool, Any, ApprovalRecord | None]:
    """Request explicit user confirmation via MCP elicitation without holding a DB lease.

    Supports both handshake-era imperative ``ctx.elicit()`` and 2026-07-28
    multi-round-trip ``InputRequiredResult`` sessions.

    Returns ``(approved, error_envelope_or_input_required, approval_record)``.
    """

    effective_cfg = cfg or get_effective_config()
    effective_actor = actor or get_current_actor() or default_stdio_actor()
    store = plan_store_from_config(effective_cfg)
    plan = await asyncio.to_thread(store.get_plan, plan_id)
    if plan is None:
        return (
            False,
            envelope_err(
                ErrorType.NOT_FOUND,
                "No server-issued write plan matches this plan_id.",
                retryable=False,
                source="confirm_write_tool",
            ),
            None,
        )

    # Terminal or non-ISSUED plans are handled idempotently by WriteExecutor.confirm.
    if plan.status is not PlanStatus.ISSUED:
        return True, None, None

    resolved = resolve_target_from_config(effective_cfg)
    mismatch = target_mismatch_details(resolved, plan)
    if mismatch is not None:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "Active HugeGraph target does not match the persisted write plan.",
                retryable=False,
                source="confirm_write_tool",
                details=mismatch,
            ),
            None,
        )

    if int(time.time()) > plan.expires_at:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "The write plan has expired before confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": "PLAN_EXPIRED"},
            ),
            None,
        )

    message = _format_elicitation_message(plan)
    if _is_modern_protocol_context(ctx):
        responses = getattr(ctx, "input_responses", None)
        if not isinstance(responses, dict) or _CONFIRM_INPUT_KEY not in responses:
            if not _client_supports_elicitation(ctx):
                return (
                    False,
                    envelope_err(
                        ErrorType.FEATURE_DISABLED,
                        "Interactive elicitation is enabled, but the MCP client does not support elicitation.",
                        suggestion=(
                            "Use a client that supports MCP elicitation or set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual."
                        ),
                        retryable=False,
                        source="confirm_write_tool",
                        details={"reason_code": "ELICITATION_UNSUPPORTED"},
                    ),
                    None,
                )
            import mcp.types as mcp_types
            from fastmcp.server.elicitation import parse_elicit_response_type

            elicit_cfg = parse_elicit_response_type(bool)
            challenge_id, requested_at = _issue_challenge(
                plan_id=plan.plan_id,
                payload_digest=plan.payload_digest,
                actor_key=effective_actor.principal_key,
                target=resolved.as_tuple(),
                expires_at=plan.expires_at,
                timeout_seconds=timeout_seconds,
            )
            state_blob = _build_request_state(
                challenge_id=challenge_id,
                plan_id=plan.plan_id,
                payload_digest=plan.payload_digest,
                actor_key=effective_actor.principal_key,
                target=resolved.as_tuple(),
                expires_at=plan.expires_at,
                requested_at=requested_at,
            )
            return (
                False,
                mcp_types.InputRequiredResult(
                    input_requests={
                        _CONFIRM_INPUT_KEY: mcp_types.ElicitRequest(
                            params=mcp_types.ElicitRequestFormParams(
                                message=message,
                                requested_schema=elicit_cfg.schema,
                            )
                        )
                    },
                    request_state=state_blob,
                ),
                None,
            )

        raw_state = getattr(ctx, "request_state", None)
        try:
            state = json.loads(raw_state) if isinstance(raw_state, str) else None
        except json.JSONDecodeError:
            state = None
        challenge_id = state.get("challenge_id") if isinstance(state, dict) else None
        challenge = _consume_challenge(challenge_id) if isinstance(challenge_id, str) and challenge_id else None
        if (
            not isinstance(state, dict)
            or challenge is None
            or state.get("plan_id") != plan.plan_id
            or state.get("payload_digest") != plan.payload_digest
            or state.get("actor_key") != effective_actor.principal_key
            or state.get("target") != list(resolved.as_tuple())
            or challenge["plan_id"] != plan.plan_id
            or challenge["payload_digest"] != plan.payload_digest
            or challenge["actor_key"] != effective_actor.principal_key
            or challenge["target"] != list(resolved.as_tuple())
        ):
            return (
                False,
                envelope_err(
                    ErrorType.WRITE_CONFLICT,
                    "Confirmation state does not match the persisted write plan or active target.",
                    retryable=False,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_STATE_MISMATCH"},
                ),
                None,
            )
        requested_at = state.get("requested_at")
        if (
            isinstance(requested_at, bool)
            or not isinstance(requested_at, int | float)
            or not math.isfinite(float(requested_at))
        ):
            return (
                False,
                envelope_err(
                    ErrorType.WRITE_CONFLICT,
                    "Confirmation state contains an invalid timestamp.",
                    retryable=False,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_STATE_MISMATCH"},
                ),
                None,
            )
        if time.monotonic() > challenge["deadline_mono"] or (time.time() - float(requested_at)) > timeout_seconds:
            return (
                False,
                envelope_err(
                    ErrorType.TIMEOUT,
                    "Interactive confirmation timed out; the write plan was not executed.",
                    retryable=True,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_TIMEOUT"},
                ),
                None,
            )
        action, data = _decode_modern_elicit_response(responses[_CONFIRM_INPUT_KEY])
    else:
        if ctx is None or not hasattr(ctx, "elicit"):
            return (
                False,
                envelope_err(
                    ErrorType.FEATURE_DISABLED,
                    "Interactive elicitation is enabled, but the MCP client context does not support elicit().",
                    suggestion=(
                        "Use a client that supports MCP elicitation or set HUGEGRAPH_MCP_CONFIRMATION_MODE=manual."
                    ),
                    retryable=False,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_UNSUPPORTED"},
                ),
                None,
            )

        try:
            response = await asyncio.wait_for(
                ctx.elicit(message, response_type=bool),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            return (
                False,
                envelope_err(
                    ErrorType.TIMEOUT,
                    "Interactive confirmation timed out; the write plan was not executed.",
                    retryable=True,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_TIMEOUT"},
                ),
                None,
            )
        except Exception as exc:
            return (
                False,
                envelope_err(
                    ErrorType.FEATURE_DISABLED,
                    f"Interactive elicitation failed or is unsupported by the client: {exc}",
                    retryable=False,
                    source="confirm_write_tool",
                    details={"reason_code": "ELICITATION_UNSUPPORTED"},
                ),
                None,
            )

        action = getattr(response, "action", None)
        data = getattr(response, "data", response)
    store_ref = approval_store or get_default_approval_store()
    if action in {"decline", "cancel"} or data is not True:
        reason = "ELICITATION_CANCELLED" if action == "cancel" else "ELICITATION_DECLINED"
        decision = "cancelled" if action == "cancel" else "declined"
        store_ref.record(
            build_approval_record(
                plan_id=plan.plan_id,
                actor_key=effective_actor.principal_key,
                payload_digest=plan.payload_digest,
                target=resolved.as_tuple(),
                expires_at=plan.expires_at,
                method="stdio_elicitation",
                decision=decision,
            )
        )
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "Write plan confirmation was declined or cancelled by the user.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": reason, "action": action},
            ),
            None,
        )

    # Re-verify latest plan, target, status, digest, and expiry after user response before allowing execution.
    latest_plan = await asyncio.to_thread(store.get_plan, plan_id)
    if latest_plan is None:
        return (
            False,
            envelope_err(
                ErrorType.NOT_FOUND,
                "The write plan no longer exists after confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": "PLAN_NOT_FOUND"},
            ),
            None,
        )
    if latest_plan.status is not PlanStatus.ISSUED:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                f"The write plan status changed to {latest_plan.status.value} while awaiting confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": "PLAN_STATE_CHANGED", "status": latest_plan.status.value},
            ),
            None,
        )
    if latest_plan.payload_digest != plan.payload_digest:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "The write plan payload changed while awaiting confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": "PLAN_DIGEST_CHANGED"},
            ),
            None,
        )
    recheck_cfg = get_effective_config() if cfg is None else cfg
    recheck_target = resolve_target_from_config(recheck_cfg)
    recheck_mismatch = target_mismatch_details(recheck_target, latest_plan)
    if recheck_mismatch is not None:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "Active HugeGraph target changed while awaiting confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details=recheck_mismatch,
            ),
            None,
        )

    if int(time.time()) > latest_plan.expires_at:
        return (
            False,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "The write plan expired while awaiting confirmation.",
                retryable=False,
                source="confirm_write_tool",
                details={"reason_code": "PLAN_EXPIRED"},
            ),
            None,
        )

    approval = build_approval_record(
        plan_id=latest_plan.plan_id,
        actor_key=effective_actor.principal_key,
        payload_digest=latest_plan.payload_digest,
        target=recheck_target.as_tuple(),
        expires_at=latest_plan.expires_at,
        method="stdio_elicitation",
        decision="accepted",
    )
    store_ref.record(approval)
    return True, None, approval
