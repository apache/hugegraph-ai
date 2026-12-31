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

"""Small helpers for dry-run -> plan_hash -> confirm write workflows."""

import contextlib
import hashlib
import time
from typing import Any

from hugegraph_mcp.config import get_effective_config
from hugegraph_mcp.confirmation_store import (
    ConfirmationAlreadyUsedError,
    ConfirmationNotIssuedError,
    ConfirmationPlanExpiredError,
    ConfirmationPlanMismatchError,
    ConfirmationStore,
    ConfirmationStoreUnavailableError,
)
from hugegraph_mcp.envelope import ErrorType, envelope_err, envelope_ok
from hugegraph_mcp.plan_hash import PlanContext, verify_plan_hash
from hugegraph_mcp.write_plan import ApplyStatus, PlanStatus


def nonce_digest(nonce: str) -> str:
    """Return the canonical SHA-256 hex digest of a confirmation nonce."""
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def resolve_legacy_plan_for_confirm(
    *,
    plan_hash: str | None,
    nonce: str | None,
    expires_at: float | None,
    expected_tool_names: frozenset[str] | set[str] | None = None,
    mismatch_message: str = "No server-issued dry-run plan matches this confirmation.",
    expired_message: str = "The server-issued plan has expired.",
    suggestion: str = "Run dry_run again and use the returned confirmation plan.",
    source: str | None = None,
) -> tuple[dict[str, Any] | None, Any | None, dict[str, Any] | None]:
    """Resolve and pre-validate a compat legacy locator against the authoritative PlanStore.

    Returns ``(plan_record, store, error_envelope)``. When ``error_envelope`` is
    None, ``plan_record`` is an ``ISSUED`` canonical plan ready for payload/hash
    verification and delegation to ``WriteExecutor.confirm(plan_id)``.
    """
    if not nonce or not plan_hash:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={"reason": "Plan confirmation fields are incomplete."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )
    if expires_at is None:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_EXPIRED,
                details={"reason": "Plan expiry is missing."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )
    try:
        normalized_expires_at = int(expires_at)
    except (TypeError, ValueError, OverflowError):
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={"reason": "Plan expiry is invalid."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    from hugegraph_mcp.plan_store import PlanStoreUnavailableError, PlanTransitionError, plan_store_from_config

    cfg = get_effective_config()
    try:
        store = plan_store_from_config(cfg)
        record = store.find_plan_by_legacy_locator(nonce_digest=nonce_digest(nonce))
    except PlanStoreUnavailableError:
        return (
            None,
            None,
            envelope_err(
                ErrorType.SERVER_ERROR,
                "Canonical plan store is unavailable. The write was blocked before execution.",
                suggestion="Restore writable persistent plan store, then retry.",
                retryable=False,
                source=source,
                details={"reason": "Canonical plan store is unavailable."},
            ),
        )
    except Exception as exc:
        return (
            None,
            None,
            envelope_err(
                ErrorType.SERVER_ERROR,
                "Canonical plan store could not be queried safely.",
                suggestion="Restore writable persistent plan store, then retry.",
                retryable=False,
                source=source,
                details={"reason": type(exc).__name__},
            ),
        )

    now = int(time.time())
    if record is None:
        # Read-only historical fallback ONLY when a pre-v2 confirmations.sqlite3 exists on SQLite.
        if cfg.plan_store_backend == "sqlite":
            legacy_store = ConfirmationStore(cfg.state_dir)
            if legacy_store.database_path.exists():
                with contextlib.suppress(ConfirmationStoreUnavailableError):
                    if legacy_store.has_consumed(nonce):
                        operation = legacy_store.operation_for_nonce(nonce)
                        if operation and operation.get("status") in {
                            PlanStatus.EXECUTING.value,
                            PlanStatus.UNKNOWN.value,
                        }:
                            return (
                                None,
                                None,
                                envelope_err(
                                    ErrorType.WRITE_OUTCOME_UNKNOWN,
                                    "The prior write attempt has no confirmed outcome; reconcile before retrying.",
                                    suggestion="Inspect the target state and query the persisted write status.",
                                    retryable=False,
                                    source=source,
                                    details={
                                        "status": PlanStatus.UNKNOWN.value,
                                        "plan_hash": operation.get("plan_hash"),
                                        "reconciliation_required": True,
                                    },
                                ),
                            )
                        return (
                            None,
                            None,
                            plan_hash_error(
                                error_type=ErrorType.PLAN_ALREADY_USED,
                                details={
                                    "reason": (
                                        "This confirmation has already been used. "
                                        "Inspect the target state and run dry_run again."
                                    )
                                },
                                mismatch_message="This confirmation plan has already been used.",
                                suggestion="Inspect the current target state, then run dry_run again.",
                                source=source,
                            ),
                        )
        if normalized_expires_at < now:
            return (
                None,
                None,
                plan_hash_error(
                    error_type=ErrorType.PLAN_EXPIRED,
                    details={"reason": "The server-issued plan has expired."},
                    mismatch_message=mismatch_message,
                    expired_message=expired_message,
                    suggestion=suggestion,
                    source=source,
                ),
            )
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={"reason": "No server-issued dry-run plan matches this confirmation."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    plan_id = str(record["plan_id"])
    status_value = str(record["status"])

    if status_value in {PlanStatus.APPLIED.value, PlanStatus.ALREADY_APPLIED.value}:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_ALREADY_USED,
                details={
                    "plan_id": plan_id,
                    "status": status_value,
                    "reason": (
                        "This confirmation has already been used. Inspect the target state and run dry_run again."
                    ),
                },
                mismatch_message="This confirmation plan has already been used.",
                suggestion="Inspect the current target state, then run dry_run again.",
                source=source,
            ),
        )

    if status_value in {
        PlanStatus.UNKNOWN.value,
        PlanStatus.LEGACY_UNKNOWN.value,
        PlanStatus.PARTIAL.value,
    }:
        public_status = PlanStatus.UNKNOWN.value if status_value == PlanStatus.LEGACY_UNKNOWN.value else status_value
        return (
            None,
            None,
            envelope_err(
                ErrorType.WRITE_OUTCOME_UNKNOWN,
                "The prior write attempt has no confirmed outcome; reconcile before retrying.",
                suggestion=f"Call reconcile_write_tool(plan_id={plan_id!r}) and inspect target state before retrying.",
                retryable=False,
                source=source,
                details={
                    "plan_id": plan_id,
                    "status": public_status,
                    "reconciliation_required": True,
                },
                next_actions=[f"Call reconcile_write_tool(plan_id={plan_id!r})."],
            ),
        )

    if status_value == PlanStatus.EXPIRED.value:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_EXPIRED,
                details={
                    "plan_id": plan_id,
                    "status": PlanStatus.EXPIRED.value,
                    "reason": "The server-issued plan has expired or was cancelled.",
                },
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    if status_value == PlanStatus.EXECUTING.value:
        lease_expires_at = record.get("lease_expires_at")
        if lease_expires_at is None or int(lease_expires_at) <= now:
            return (
                None,
                None,
                envelope_err(
                    ErrorType.WRITE_OUTCOME_UNKNOWN,
                    "The prior write attempt has no confirmed outcome; reconcile before retrying.",
                    suggestion=(
                        f"Call reconcile_write_tool(plan_id={plan_id!r}) and inspect target state before retrying."
                    ),
                    retryable=False,
                    source=source,
                    details={
                        "plan_id": plan_id,
                        "status": PlanStatus.UNKNOWN.value,
                        "reconciliation_required": True,
                    },
                    next_actions=[f"Call reconcile_write_tool(plan_id={plan_id!r})."],
                ),
            )
        return (
            None,
            None,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                "The write plan is currently executing under an active lease.",
                suggestion=f"Wait for execution to complete or inspect get_write_status_tool(plan_id={plan_id!r}).",
                retryable=False,
                source=source,
                details={
                    "plan_id": plan_id,
                    "status": PlanStatus.EXECUTING.value,
                    "reason": "Write plan is currently EXECUTING and cannot be confirmed again.",
                },
            ),
        )

    if status_value != PlanStatus.ISSUED.value:
        return (
            None,
            None,
            envelope_err(
                ErrorType.WRITE_CONFLICT,
                f"Write plan is currently {status_value} and cannot be confirmed.",
                suggestion=f"Inspect get_write_status_tool(plan_id={plan_id!r}) and run dry_run again.",
                retryable=False,
                source=source,
                details={
                    "plan_id": plan_id,
                    "status": status_value,
                    "reason": f"Write plan is currently {status_value} and cannot be confirmed.",
                },
            ),
        )

    if normalized_expires_at < now:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_EXPIRED,
                details={"plan_id": plan_id, "reason": "The server-issued plan has expired."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    persisted_expires_at = int(record.get("expires_at") or 0)
    legacy_expires_at = record.get("legacy_expires_at")
    if now > persisted_expires_at or (legacy_expires_at is not None and now > int(legacy_expires_at)):
        with contextlib.suppress(PlanTransitionError, PlanStoreUnavailableError):
            if hasattr(store, "expire_plan"):
                store.expire_plan(plan_id)
            else:
                store.transition_plan(
                    plan_id,
                    expected=PlanStatus.ISSUED,
                    target=PlanStatus.EXPIRED,
                )
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_EXPIRED,
                details={
                    "plan_id": plan_id,
                    "status": PlanStatus.EXPIRED.value,
                    "reason": "The server-issued plan has expired.",
                },
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    if record.get("legacy_plan_hash") != plan_hash or (
        legacy_expires_at is not None and int(legacy_expires_at) != normalized_expires_at
    ):
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={"plan_id": plan_id, "reason": "The confirmation does not match the server-issued plan."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    if expected_tool_names is not None and record.get("tool_name") not in expected_tool_names:
        return (
            None,
            None,
            plan_hash_error(
                error_type=ErrorType.PLAN_HASH_MISMATCH,
                details={"plan_id": plan_id, "reason": "The confirmation belongs to a different write tool."},
                mismatch_message=mismatch_message,
                expired_message=expired_message,
                suggestion=suggestion,
                source=source,
            ),
        )

    return record, store, None


def issue_plan(
    context: PlanContext,
    plan_hash: str,
    *,
    plan_payload: Any | None = None,
) -> dict[str, Any] | None:
    """Persist a server-issued plan before its dry-run response is returned."""
    try:
        ConfirmationStore.from_config().issue(
            nonce=context.nonce,
            plan_hash=plan_hash,
            expires_at=context.expires_at,
            plan_payload=plan_payload,
        )
    except ConfirmationPlanExpiredError:
        return plan_hash_error(
            error_type=ErrorType.PLAN_EXPIRED,
            details={"reason": "The generated plan TTL is outside the allowed window."},
            mismatch_message="The generated confirmation plan is invalid.",
            expired_message="The generated confirmation plan is invalid.",
            suggestion="Run dry_run again.",
        )
    except ConfirmationPlanMismatchError:
        return plan_hash_error(
            error_type=ErrorType.PLAN_HASH_MISMATCH,
            details={"reason": "The nonce is already bound to another issued plan."},
            mismatch_message="The confirmation nonce conflicts with another plan.",
            suggestion="Run dry_run again without supplying a nonce.",
        )
    except ConfirmationStoreUnavailableError:
        return plan_hash_error(
            error_type=ErrorType.SERVER_ERROR,
            details={"reason": "Confirmation state is unavailable."},
            mismatch_message="Confirmation state could not be recorded safely.",
            suggestion="Restore writable persistent confirmation state, then retry.",
        )
    return None


def load_issued_plan(
    *, nonce: str | None, plan_hash: str | None, expires_at: float | None
) -> tuple[Any | None, dict[str, Any] | None]:
    """Load a server-issued payload without consuming its one-shot confirmation."""
    if not nonce or not plan_hash or expires_at is None:
        return None, plan_hash_error(
            error_type=ErrorType.PLAN_HASH_MISMATCH,
            details={"reason": "Plan confirmation fields are incomplete."},
            mismatch_message="No server-issued dry-run plan matches this confirmation.",
            suggestion="Run dry_run again and use all returned confirmation fields.",
        )
    try:
        normalized_expires_at = int(expires_at)
    except (TypeError, ValueError, OverflowError):
        return None, plan_hash_error(
            error_type=ErrorType.PLAN_HASH_MISMATCH,
            details={"reason": "Plan expiry is invalid."},
            mismatch_message="The confirmation plan expiry is invalid.",
            suggestion="Run dry_run again and use the returned confirmation plan.",
        )
    if normalized_expires_at < int(time.time()):
        return None, plan_hash_error(
            error_type=ErrorType.PLAN_EXPIRED,
            details={"reason": "The server-issued plan has expired."},
            mismatch_message="The server-issued plan has expired.",
            expired_message="The server-issued plan has expired.",
            suggestion="Run dry_run again and use the returned confirmation plan.",
        )
    try:
        payload = ConfirmationStore.from_config().issued_payload(
            nonce=nonce,
            plan_hash=plan_hash,
            expires_at=normalized_expires_at,
        )
    except ConfirmationNotIssuedError:
        error_type = ErrorType.PLAN_HASH_MISMATCH
        reason = "No server-issued dry-run plan matches this confirmation."
    except ConfirmationPlanMismatchError:
        error_type = ErrorType.PLAN_HASH_MISMATCH
        reason = "The confirmation does not match the server-issued plan."
    except ConfirmationPlanExpiredError:
        error_type = ErrorType.PLAN_EXPIRED
        reason = "The server-issued plan has expired."
    except ConfirmationStoreUnavailableError:
        error_type = ErrorType.SERVER_ERROR
        reason = "Confirmation state is unavailable."
    else:
        return payload, None
    return None, plan_hash_error(
        error_type=error_type,
        details={"reason": reason},
        mismatch_message="No server-issued dry-run plan matches this confirmation.",
        expired_message="The server-issued plan has expired.",
        suggestion="Run dry_run again and use the returned confirmation plan.",
    )


def replayed_plan_error(nonce: str | None, *, source: str | None = None) -> dict[str, Any] | None:
    """Return a replay error before live-state validation when already consumed."""
    try:
        store = ConfirmationStore.from_config()
        consumed = store.has_consumed(nonce)
    except ConfirmationStoreUnavailableError:
        # Unknown state is not treated as unused. Full validation continues and
        # the atomic consume remains fail-closed before the first write.
        return None
    if not consumed:
        return None
    try:
        operation = store.operation_for_nonce(nonce)
    except ConfirmationStoreUnavailableError:
        operation = None
    unresolved_statuses = {
        PlanStatus.EXECUTING.value,
        PlanStatus.UNKNOWN.value,
    }
    if operation and operation.get("status") in unresolved_statuses:
        return envelope_err(
            ErrorType.WRITE_OUTCOME_UNKNOWN,
            "The prior write attempt has no confirmed outcome; reconcile before retrying.",
            suggestion="Inspect the target state and query the persisted write status.",
            retryable=False,
            details={
                "status": PlanStatus.UNKNOWN.value,
                "plan_hash": operation.get("plan_hash"),
                "reconciliation_required": True,
            },
            source=source or "hugegraph-mcp",
        )
    return plan_hash_error(
        error_type=ErrorType.PLAN_ALREADY_USED,
        details={
            "reason": ("This confirmation has already been used. Inspect the target state and run dry_run again.")
        },
        mismatch_message="This confirmation plan has already been used.",
        suggestion="Inspect the current target state, then run dry_run again.",
        source=source,
    )


def record_write_outcome(
    *,
    plan_hash: str,
    status: PlanStatus | ApplyStatus | str,
    receipt: dict[str, Any],
) -> bool:
    """Persist an execution receipt; return False if durability is unavailable."""
    persisted_status = PlanStatus(status.value if isinstance(status, PlanStatus | ApplyStatus) else status)
    store = ConfirmationStore.from_config()
    try:
        store.record_outcome(
            plan_hash=plan_hash,
            status=persisted_status,
            receipt=receipt,
        )
    except (ConfirmationNotIssuedError, ConfirmationStoreUnavailableError):
        return False
    with contextlib.suppress(ConfirmationStoreUnavailableError):
        bound_plan_id = store.plan_id_for_plan_hash(plan_hash)
        if bound_plan_id:
            from hugegraph_mcp.plan_store import PlanStoreUnavailableError, PlanTransitionError, plan_store_from_config

            with contextlib.suppress(PlanTransitionError, PlanStoreUnavailableError):
                plan_store_from_config().transition_plan(
                    bound_plan_id,
                    expected=PlanStatus.EXECUTING,
                    target=persisted_status,
                )
    return True


def get_write_status(plan_hash: str) -> dict[str, Any]:
    """Read the durable state of a confirmed write without exposing its payload."""
    cfg = get_effective_config()
    try:
        from hugegraph_mcp.plan_store import PlanStoreUnavailableError, plan_store_from_config
        from hugegraph_mcp.write_executor import WriteExecutor, WriteExecutorRegistry

        plan_store = plan_store_from_config(cfg)
        db_path = getattr(plan_store, "database_path", None)
        record = (
            plan_store.find_plan_by_legacy_plan_hash(plan_hash=plan_hash)
            if db_path is None or db_path.exists()
            else None
        )
        if record is not None:
            return WriteExecutor(
                store=plan_store,
                registry=WriteExecutorRegistry(),
            ).status(str(record["plan_id"]))
    except (PlanStoreUnavailableError, OSError):
        if cfg.plan_store_backend != "sqlite":
            return envelope_err(
                ErrorType.SERVER_ERROR,
                "Write status storage is unavailable.",
                retryable=False,
            )

    if cfg.plan_store_backend != "sqlite":
        return envelope_err(
            ErrorType.NOT_FOUND,
            "No persisted write operation matches this plan hash.",
            retryable=False,
        )

    try:
        operation = ConfirmationStore.from_config().operation_for_plan(plan_hash)
    except ConfirmationStoreUnavailableError:
        return envelope_err(
            ErrorType.SERVER_ERROR,
            "Write status storage is unavailable.",
            retryable=False,
        )
    if operation is None:
        return envelope_err(
            ErrorType.NOT_FOUND,
            "No persisted write operation matches this plan hash.",
            retryable=False,
        )
    public = dict(operation)
    public.pop("plan", None)
    if public.get("status") == PlanStatus.EXECUTING.value:
        public["status"] = PlanStatus.UNKNOWN.value
        public["reconciliation_required"] = True
    return envelope_ok(public)


def verify_and_consume_plan(
    *,
    submitted_hash: str,
    tool_name: str,
    mode: str,
    payload_digest: str,
    schema_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
    extra_context: dict[str, Any] | None = None,
) -> tuple[bool, ErrorType | None, dict[str, Any] | None]:
    """Validate a plan without side effects, then atomically consume its nonce."""
    valid, error_type, details, _payload = verify_and_consume_issued_plan(
        submitted_hash=submitted_hash,
        tool_name=tool_name,
        mode=mode,
        payload_digest=payload_digest,
        schema_hash=schema_hash,
        nonce=nonce,
        expires_at=expires_at,
        extra_context=extra_context,
    )
    return valid, error_type, details


def verify_and_consume_issued_plan(
    *,
    submitted_hash: str,
    tool_name: str,
    mode: str,
    payload_digest: str,
    schema_hash: str | None = None,
    nonce: str | None = None,
    expires_at: float | None = None,
    extra_context: dict[str, Any] | None = None,
) -> tuple[bool, ErrorType | None, dict[str, Any] | None, Any | None]:
    """Validate, atomically consume, and return the exact persisted payload."""
    valid, error_type, details = verify_plan_hash(
        submitted_hash=submitted_hash,
        tool_name=tool_name,
        mode=mode,
        payload_digest=payload_digest,
        schema_hash=schema_hash,
        nonce=nonce,
        expires_at=expires_at,
        extra_context=extra_context,
    )
    if not valid:
        return False, error_type, details, None

    if get_effective_config().is_readonly():
        return (
            False,
            ErrorType.READONLY_VIOLATION,
            {"reason": "Write confirmation is disabled in readonly mode."},
            None,
        )

    confirmation_store = ConfirmationStore.from_config()
    bound_plan_id: str | None = None
    try:
        # Pre-validate legacy token (without consuming) before touching canonical PlanStore.
        confirmation_store.issued_payload(
            nonce=nonce or "",
            plan_hash=submitted_hash,
            expires_at=int(expires_at or 0),
        )
        bound_plan_id = confirmation_store.plan_id_for_nonce(nonce or "")
    except ConfirmationNotIssuedError:
        if confirmation_store.has_consumed(nonce):
            return (
                False,
                ErrorType.PLAN_ALREADY_USED,
                {
                    "reason": (
                        "This confirmation has already been used. Inspect the target state and run dry_run again."
                    )
                },
                None,
            )
        return (
            False,
            ErrorType.PLAN_HASH_MISMATCH,
            {"reason": "No server-issued dry-run plan matches this confirmation."},
            None,
        )
    except ConfirmationPlanMismatchError:
        return (
            False,
            ErrorType.PLAN_HASH_MISMATCH,
            {"reason": "The confirmation does not match the server-issued plan."},
            None,
        )
    except ConfirmationPlanExpiredError:
        return (
            False,
            ErrorType.PLAN_EXPIRED,
            {"reason": "The server-issued plan has expired."},
            None,
        )
    except ConfirmationStoreUnavailableError:
        return (
            False,
            ErrorType.SERVER_ERROR,
            {"reason": ("Confirmation state is unavailable. The write was blocked before execution.")},
            None,
        )

    if bound_plan_id:
        from hugegraph_mcp.plan_store import PlanStoreUnavailableError, PlanTransitionError, plan_store_from_config

        try:
            canonical_store = plan_store_from_config()
            canonical_store.transition_plan(
                bound_plan_id,
                expected=PlanStatus.ISSUED,
                target=PlanStatus.EXECUTING,
            )
        except PlanTransitionError:
            try:
                persisted = canonical_store.get_plan(bound_plan_id)
            except PlanStoreUnavailableError:
                persisted = None
            if persisted is None:
                return (
                    False,
                    ErrorType.PLAN_HASH_MISMATCH,
                    {"reason": "No server-issued write plan matches this confirmation."},
                    None,
                )
            if persisted.status is PlanStatus.EXPIRED:
                with contextlib.suppress(ConfirmationStoreUnavailableError):
                    confirmation_store.revoke_by_plan_id(bound_plan_id)
                return (
                    False,
                    ErrorType.PLAN_EXPIRED,
                    {"reason": "The server-issued plan has expired or was cancelled."},
                    None,
                )
            if persisted.status in {PlanStatus.APPLIED, PlanStatus.ALREADY_APPLIED}:
                with contextlib.suppress(ConfirmationStoreUnavailableError):
                    confirmation_store.revoke_by_plan_id(bound_plan_id)
                return (
                    False,
                    ErrorType.PLAN_ALREADY_USED,
                    {
                        "reason": (
                            "This confirmation has already been applied via plan_id. "
                            "Inspect the target state and run dry_run again."
                        )
                    },
                    None,
                )
            return (
                False,
                ErrorType.WRITE_CONFLICT,
                {"reason": f"Write plan is currently {persisted.status.value} and cannot be confirmed."},
                None,
            )
        except PlanStoreUnavailableError:
            return (
                False,
                ErrorType.SERVER_ERROR,
                {"reason": "Canonical plan store is unavailable. The write was blocked before execution."},
                None,
            )

    try:
        payload = confirmation_store.consume(
            nonce=nonce or "",
            plan_hash=submitted_hash,
            expires_at=int(expires_at or 0),
        )
    except ConfirmationAlreadyUsedError:
        return (
            False,
            ErrorType.PLAN_ALREADY_USED,
            {"reason": ("This confirmation has already been used. Inspect the target state and run dry_run again.")},
            None,
        )
    except ConfirmationNotIssuedError:
        return (
            False,
            ErrorType.PLAN_HASH_MISMATCH,
            {"reason": "No server-issued dry-run plan matches this confirmation."},
            None,
        )
    except ConfirmationPlanMismatchError:
        return (
            False,
            ErrorType.PLAN_HASH_MISMATCH,
            {"reason": "The confirmation does not match the server-issued plan."},
            None,
        )
    except ConfirmationPlanExpiredError:
        return (
            False,
            ErrorType.PLAN_EXPIRED,
            {"reason": "The server-issued plan has expired."},
            None,
        )
    except ConfirmationStoreUnavailableError:
        return (
            False,
            ErrorType.SERVER_ERROR,
            {"reason": ("Confirmation state is unavailable. The write was blocked before execution.")},
            None,
        )
    return True, None, None, payload


def mark_readonly_preview(
    payload: dict[str, Any],
    *,
    warning: str,
    next_action: str,
) -> tuple[dict[str, Any], list[str], list[str]]:
    payload["confirmable"] = False
    payload["readonly_preview_only"] = True
    return payload, [warning], [next_action]


def confirm_required_error(
    *,
    message: str,
    suggestion: str,
    source: str | None = None,
) -> dict[str, Any]:
    return envelope_err(
        ErrorType.CONFIRM_REQUIRED,
        message,
        suggestion=suggestion,
        source=source,
    )


def plan_hash_error(
    *,
    error_type: ErrorType | None,
    details: dict[str, Any],
    mismatch_message: str,
    expired_message: str | None = None,
    suggestion: str,
    source: str | None = None,
) -> dict[str, Any]:
    resolved_error_type = error_type or ErrorType.PLAN_HASH_MISMATCH
    if resolved_error_type == ErrorType.PLAN_EXPIRED and expired_message:
        message = expired_message
    elif resolved_error_type == ErrorType.PLAN_ALREADY_USED:
        message = "This confirmation plan has already been used."
        suggestion = "Inspect the current target state, then run dry_run again and use the new confirmation plan."
    elif resolved_error_type == ErrorType.SERVER_ERROR:
        message = "Confirmation state could not be recorded safely."
        suggestion = "Restore writable persistent confirmation state, then run dry_run again."
    else:
        message = mismatch_message
    return envelope_err(
        resolved_error_type,
        message,
        suggestion=suggestion,
        source=source,
        details=details,
    )
