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

"""Versioned SQLite persistence for immutable write plans and operations."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hugegraph_mcp.write_plan import (
    ApplyReceipt,
    ApplyStatus,
    GraphTarget,
    OperationPlan,
    PlanStatus,
    WritePlan,
    aggregate_plan_status,
    can_transition,
    canonical_plan_json,
)

SCHEMA_VERSION = 3


class PlanTransitionError(Exception):
    """The requested plan transition does not match durable state."""


class LegacyNonceConflictError(PlanTransitionError):
    """The legacy confirmation nonce is already bound to another persisted write plan."""


class PlanStoreUnavailableError(Exception):
    """The configured durable plan store cannot safely serve writes."""


@runtime_checkable
class PlanStore(Protocol):
    def prepare(self) -> None: ...

    def save_plan(
        self,
        plan: WritePlan,
        *,
        legacy_nonce_digest: str | None = None,
        legacy_plan_hash: str | None = None,
        legacy_expires_at: int | None = None,
    ) -> None: ...

    def get_plan(self, plan_id: str) -> WritePlan | None: ...

    def get_plan_record(self, plan_id: str) -> dict[str, Any] | None: ...

    def find_plan_by_legacy_locator(self, *, nonce_digest: str) -> dict[str, Any] | None: ...

    def find_plan_by_legacy_plan_hash(self, *, plan_hash: str) -> dict[str, Any] | None: ...

    def transition_plan(
        self,
        plan_id: str,
        *,
        expected: PlanStatus,
        target: PlanStatus,
    ) -> WritePlan: ...

    def record_receipt(
        self,
        receipt: ApplyReceipt,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
    ) -> None: ...

    def claim_plan(
        self,
        plan_id: str,
        *,
        owner_token: str | None = None,
        lease_seconds: int = 30,
        resume: bool = False,
    ) -> tuple[WritePlan, bool]: ...

    def claim_operation(
        self,
        plan_id: str,
        operation_id: str,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
        lease_seconds: int = 30,
    ) -> int: ...

    def begin_reconcile(self, plan_id: str) -> WritePlan: ...

    def record_reconciliation_receipt(self, receipt: ApplyReceipt) -> None: ...


class SQLitePlanStore:
    DATABASE_NAME = "write_plans.sqlite3"
    LEGACY_DATABASE_NAME = "confirmations.sqlite3"

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.database_path = self.state_dir / self.DATABASE_NAME
        self.legacy_database_path = self.state_dir / self.LEGACY_DATABASE_NAME

    @classmethod
    def from_config(cls, cfg=None) -> SQLitePlanStore:
        if cfg is None:
            from hugegraph_mcp.config import get_effective_config

            cfg = get_effective_config()
        return cls(cfg.state_dir)

    @staticmethod
    def legacy_plan_id(plan_hash: str) -> str:
        return f"wp_legacy_{plan_hash}"

    @staticmethod
    def legacy_operation_id(plan_hash: str) -> str:
        return f"op_legacy_{plan_hash}"

    def prepare(self) -> None:
        self._prepare_storage()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise PlanStoreUnavailableError(
                    f"write plan database schema {version} is newer than supported {SCHEMA_VERSION}"
                )
            self._migrate_schema(connection, version)
            plan_columns = {row[1] for row in connection.execute("PRAGMA table_info(write_plans)")}
            if "owner_principal" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN owner_principal TEXT NOT NULL DEFAULT ''")
            if "legacy_nonce_digest" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN legacy_nonce_digest TEXT")
            if "legacy_plan_hash" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN legacy_plan_hash TEXT")
            if "legacy_expires_at" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN legacy_expires_at INTEGER")
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_write_plans_legacy_nonce_digest
                ON write_plans (legacy_nonce_digest)
                WHERE legacy_nonce_digest IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_write_plans_legacy_plan_hash
                ON write_plans (legacy_plan_hash)
                WHERE legacy_plan_hash IS NOT NULL
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS plan_store_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._migrate_legacy(connection)
            connection.commit()

    def save_plan(
        self,
        plan: WritePlan,
        *,
        owner_principal: str | None = None,
        legacy_nonce_digest: str | None = None,
        legacy_plan_hash: str | None = None,
        legacy_expires_at: int | None = None,
    ) -> None:
        """Persist one immutable plan, optional legacy locator, and its ordered operations atomically."""
        self.prepare()
        payload_json = canonical_plan_json(plan)
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            if legacy_nonce_digest is not None:
                existing = connection.execute(
                    "SELECT 1 FROM write_plans WHERE legacy_nonce_digest = ? LIMIT 1",
                    (legacy_nonce_digest,),
                ).fetchone()
                if existing is not None:
                    connection.rollback()
                    raise LegacyNonceConflictError(
                        "The legacy confirmation nonce is already bound to an existing write plan."
                    )
            try:
                connection.execute(
                    """
                    INSERT INTO write_plans (
                        plan_id, tool_name, graph_target_json, principal, owner_principal,
                        payload_json, payload_digest, schema_fingerprint, status,
                        created_at, expires_at, confirmed_at,
                        legacy_nonce_digest, legacy_plan_hash, legacy_expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    """,
                    (
                        plan.plan_id,
                        plan.tool_name,
                        self._canonical_json(plan.graph_target.to_dict()),
                        plan.principal,
                        owner_principal or "",
                        payload_json,
                        plan.payload_digest,
                        plan.schema_fingerprint,
                        plan.status.value,
                        plan.created_at,
                        plan.expires_at,
                        legacy_nonce_digest,
                        legacy_plan_hash,
                        int(legacy_expires_at) if legacy_expires_at is not None else None,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                if legacy_nonce_digest is not None:
                    collided = connection.execute(
                        "SELECT 1 FROM write_plans WHERE legacy_nonce_digest = ? LIMIT 1",
                        (legacy_nonce_digest,),
                    ).fetchone()
                    if collided is not None:
                        connection.rollback()
                        raise LegacyNonceConflictError(
                            "The legacy confirmation nonce is already bound to an existing write plan."
                        ) from exc
                connection.rollback()
                raise
            for ordinal, operation in enumerate(plan.operations):
                connection.execute(
                    """
                    INSERT INTO write_operations (
                        operation_id, plan_id, ordinal, kind, payload_json,
                        status, attempt, receipt_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?)
                    """,
                    (
                        operation.operation_id,
                        plan.plan_id,
                        ordinal,
                        operation.kind,
                        self._canonical_json(operation.to_dict()),
                        PlanStatus.ISSUED.value,
                        plan.created_at,
                    ),
                )
            connection.commit()

    def get_plan(self, plan_id: str) -> WritePlan | None:
        """Rehydrate an immutable canonical plan from durable storage."""
        record = self.get_plan_record(plan_id)
        if record is None:
            return None
        # Legacy confirmation rows lack the canonical graph target and
        # operation state required for safe execution or reconciliation.
        if record["tool_name"] == "legacy":
            return None
        operations = tuple(
            OperationPlan(
                operation_id=item["payload"]["operation_id"],
                kind=item["payload"]["kind"],
                target=item["payload"]["target"],
                expected_state=item["payload"]["expected_state"],
                desired_state=item["payload"]["desired_state"],
                depends_on=tuple(item["payload"].get("depends_on") or ()),
                idempotency_key=item["payload"].get("idempotency_key"),
            )
            for item in record["operations"]
        )
        target = record["graph_target"]
        return WritePlan(
            plan_id=record["plan_id"],
            tool_name=record["tool_name"],
            graph_target=GraphTarget(
                graph_url=target["graph_url"],
                graph_name=target["graph_name"],
                graphspace=target.get("graphspace"),
            ),
            principal=record["principal"],
            operations=operations,
            payload_digest=record["payload_digest"],
            schema_fingerprint=record["schema_fingerprint"],
            status=PlanStatus(record["status"]),
            created_at=record["created_at"],
            expires_at=record["expires_at"],
        )

    def transition_plan(
        self,
        plan_id: str,
        *,
        expected: PlanStatus,
        target: PlanStatus,
    ) -> WritePlan:
        """Compare-and-set one legal plan transition in SQLite."""
        if not can_transition(expected, target):
            raise PlanTransitionError(f"illegal transition: {expected} -> {target}")
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT tool_name, status FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if existing is None or existing[1] != expected.value:
                connection.rollback()
                raise PlanTransitionError("durable plan state did not match the expected state")
            if existing[0] == "legacy":
                connection.rollback()
                raise PlanTransitionError("legacy migrated plan cannot undergo canonical transition")
            confirmed_at_sql = (
                ", confirmed_at = COALESCE(confirmed_at, strftime('%s','now'))"
                if target is PlanStatus.EXECUTING
                else ""
            )
            updated = connection.execute(
                f"""
                UPDATE write_plans SET status = ?{confirmed_at_sql}
                WHERE plan_id = ? AND status = ?
                """,
                (target.value, plan_id, expected.value),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("durable plan state did not match the expected state")
            connection.commit()
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlanTransitionError("plan disappeared after transition")
        return plan

    def expire_plan(self, plan_id: str) -> None:
        """Cancel/expire an ISSUED plan (including pre-v2 legacy migrated plans)."""
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT tool_name, status FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None or row[1] != PlanStatus.ISSUED.value:
                connection.rollback()
                raise PlanTransitionError("durable plan state did not match the expected state")
            updated = connection.execute(
                """
                UPDATE write_plans SET status = ?
                WHERE plan_id = ? AND status = ?
                """,
                (PlanStatus.EXPIRED.value, plan_id, PlanStatus.ISSUED.value),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("durable plan state did not match the expected state")
            if row[0] == "legacy":
                connection.execute(
                    """
                    UPDATE write_operations SET status = ?
                    WHERE plan_id = ? AND status = ?
                    """,
                    (PlanStatus.EXPIRED.value, plan_id, PlanStatus.ISSUED.value),
                )
            connection.commit()

    def claim_plan(
        self,
        plan_id: str,
        *,
        owner_token: str | None = None,
        lease_seconds: int = 30,
        resume: bool = False,
        check_expiry: bool = False,
    ) -> tuple[WritePlan, bool]:
        """Atomically elect one executor and persist its fencing lease."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.prepare()
        owner_token = owner_token or uuid.uuid4().hex
        now = int(time.time())
        claimed = False
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, lease_expires_at, expires_at FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PlanTransitionError("plan was not found")
            current = PlanStatus(row[0])
            claimable = {PlanStatus.ISSUED}
            if resume:
                claimable.update({PlanStatus.RETRYABLE_NOT_APPLIED, PlanStatus.PARTIAL})
            if check_expiry and current in claimable and int(row[2]) <= now:
                connection.rollback()
                raise PlanTransitionError("plan has expired")
            lease_available = row[1] is None or int(row[1]) <= now
            if current in claimable and lease_available:
                target = PlanStatus.EXECUTING if current is not PlanStatus.PARTIAL else current
                expiry_clause = "AND expires_at > ?" if check_expiry else ""
                params: tuple[Any, ...] = (
                    (
                        target.value,
                        now,
                        owner_token,
                        now + lease_seconds,
                        plan_id,
                        current.value,
                        now,
                        now,
                    )
                    if check_expiry
                    else (
                        target.value,
                        now,
                        owner_token,
                        now + lease_seconds,
                        plan_id,
                        current.value,
                        now,
                    )
                )
                updated = connection.execute(
                    f"""
                    UPDATE write_plans
                    SET status = ?, confirmed_at = COALESCE(confirmed_at, ?),
                        lease_owner = ?, lease_expires_at = ?
                    WHERE plan_id = ? AND status = ?
                      {expiry_clause}
                      AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                    """,
                    params,
                )
                claimed = updated.rowcount == 1
            connection.commit()
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlanTransitionError("plan disappeared after claim")
        return plan, claimed

    def finish_plan(
        self,
        plan_id: str,
        *,
        owner_token: str,
        target: PlanStatus,
    ) -> WritePlan:
        """Atomically complete an actively leased plan and clear its lease."""
        self.prepare()
        now = int(time.time())
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, lease_owner, lease_expires_at
                FROM write_plans
                WHERE plan_id = ?
                """,
                (plan_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PlanTransitionError("plan was not found")
            current = PlanStatus(row[0])
            if (
                current not in {PlanStatus.EXECUTING, PlanStatus.PARTIAL}
                or row[1] != owner_token
                or row[2] is None
                or int(row[2]) <= now
            ):
                connection.rollback()
                raise PlanTransitionError("executor lease is absent, fenced out, or expired")
            if current is not target and not can_transition(current, target):
                connection.rollback()
                raise PlanTransitionError(f"illegal transition: {current} -> {target}")
            updated = connection.execute(
                """
                UPDATE write_plans
                SET status = ?, lease_owner = NULL, lease_expires_at = NULL
                WHERE plan_id = ?
                  AND status = ?
                  AND lease_owner = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > ?
                """,
                (target.value, plan_id, current.value, owner_token, now),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("executor lease is absent, fenced out, or expired")
            connection.commit()
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlanTransitionError("plan disappeared after finish")
        return plan

    def mark_uncertain_plan(self, plan_id: str) -> WritePlan:
        """Transition a non-terminal plan to UNKNOWN and clear any active lease."""
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE write_plans
                SET status = ?, lease_owner = NULL, lease_expires_at = NULL
                WHERE plan_id = ?
                  AND status IN ('ISSUED', 'EXECUTING', 'PARTIAL', 'UNKNOWN')
                """,
                (PlanStatus.UNKNOWN.value, plan_id),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("plan is missing or already in a terminal state")
            connection.commit()
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlanTransitionError("plan disappeared after mark_uncertain")
        return plan

    def renew_lease(
        self,
        plan_id: str,
        *,
        owner_token: str,
        lease_seconds: int = 30,
    ) -> int:
        """Extend an active executor lease if owner_token matches and the lease has not expired."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            new_expires_at = now + lease_seconds
            updated = connection.execute(
                """
                UPDATE write_plans
                SET lease_expires_at = ?
                WHERE plan_id = ?
                  AND status IN ('EXECUTING', 'PARTIAL')
                  AND lease_owner = ?
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > ?
                """,
                (new_expires_at, plan_id, owner_token, now),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("executor lease is absent, fenced out, or expired")
            connection.commit()
        return new_expires_at

    def claim_operation(
        self,
        plan_id: str,
        operation_id: str,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
        lease_seconds: int = 30,
    ) -> int:
        """Atomically claim one not-yet-applied operation and increment attempt."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.prepare()
        claimable = {
            PlanStatus.ISSUED.value,
            PlanStatus.RETRYABLE_NOT_APPLIED.value,
        }
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            plan_row = connection.execute(
                "SELECT lease_owner, lease_expires_at FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            now = int(time.time())
            if plan_row is None or plan_row[1] is None or int(plan_row[1]) <= now:
                connection.rollback()
                raise PlanTransitionError("executor lease is absent or expired")
            effective_owner = owner_token or str(plan_row[0])
            if plan_row[0] != effective_owner:
                connection.rollback()
                raise PlanTransitionError("executor lease owner did not match")
            row = connection.execute(
                """
                SELECT status, attempt FROM write_operations
                WHERE plan_id = ? AND operation_id = ?
                """,
                (plan_id, operation_id),
            ).fetchone()
            if row is None or row[0] not in claimable:
                connection.rollback()
                raise PlanTransitionError("operation is not claimable")
            attempt = int(row[1]) + 1
            attempt_token = attempt_token or uuid.uuid4().hex
            connection.execute(
                """
                UPDATE write_operations
                SET status = ?, attempt = ?, attempt_token = ?, reconciled = 0,
                    updated_at = ?
                WHERE plan_id = ? AND operation_id = ?
                """,
                (
                    PlanStatus.EXECUTING.value,
                    attempt,
                    attempt_token,
                    now,
                    plan_id,
                    operation_id,
                ),
            )
            renewed = connection.execute(
                """UPDATE write_plans SET lease_expires_at = ?
                   WHERE plan_id = ? AND lease_owner = ? AND lease_expires_at > ?""",
                (now + lease_seconds, plan_id, effective_owner, now),
            )
            if renewed.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("executor lease could not be renewed")
            connection.commit()
        return attempt

    def record_receipt(
        self,
        receipt: ApplyReceipt,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
    ) -> None:
        """Persist one operation receipt and recompute the aggregate plan state."""
        if not receipt.plan_id or not receipt.operation_id:
            raise ValueError("canonical receipt requires plan_id and operation_id")
        self.prepare()
        operation_status = PlanStatus(receipt.status.value)
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            operation_row = connection.execute(
                """
                SELECT o.status, o.attempt, o.attempt_token, p.lease_owner,
                       p.lease_expires_at
                FROM write_operations o JOIN write_plans p ON p.plan_id = o.plan_id
                WHERE o.plan_id = ? AND o.operation_id = ?
                """,
                (receipt.plan_id, receipt.operation_id),
            ).fetchone()
            if operation_row is None:
                connection.rollback()
                raise PlanTransitionError("operation receipt target was not found")
            effective_owner = owner_token or operation_row[3]
            effective_attempt_token = attempt_token or receipt.attempt_token or operation_row[2]
            if (
                operation_row[0] != PlanStatus.EXECUTING.value
                or int(operation_row[1]) != receipt.attempt
                or not effective_attempt_token
                or operation_row[2] != effective_attempt_token
                or operation_row[3] != effective_owner
                or operation_row[4] is None
                or int(operation_row[4]) <= int(time.time())
            ):
                connection.rollback()
                raise PlanTransitionError("stale or unfenced operation receipt")
            updated = connection.execute(
                """
                UPDATE write_operations
                SET status = ?, attempt = ?, receipt_json = ?, updated_at = ?
                WHERE plan_id = ? AND operation_id = ? AND status = ?
                    AND attempt = ? AND attempt_token = ?
                """,
                (
                    operation_status.value,
                    receipt.attempt,
                    self._canonical_json(receipt.to_dict()),
                    receipt.committed_at or 0,
                    receipt.plan_id,
                    receipt.operation_id,
                    PlanStatus.EXECUTING.value,
                    receipt.attempt,
                    effective_attempt_token,
                ),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("operation receipt target was not found")
            rows = connection.execute(
                "SELECT status FROM write_operations WHERE plan_id = ? ORDER BY ordinal",
                (receipt.plan_id,),
            ).fetchall()
            aggregate = self._aggregate_persisted_statuses([str(row[0]) for row in rows])
            current_row = connection.execute(
                "SELECT status FROM write_plans WHERE plan_id = ?",
                (receipt.plan_id,),
            ).fetchone()
            if current_row is None:
                connection.rollback()
                raise PlanTransitionError("receipt plan was not found")
            current = PlanStatus(current_row[0])
            if current is not aggregate and not can_transition(current, aggregate):
                connection.rollback()
                raise PlanTransitionError(f"illegal receipt transition: {current} -> {aggregate}")
            keep_lease = receipt.status in {
                ApplyStatus.APPLIED,
                ApplyStatus.ALREADY_APPLIED,
            } and aggregate in {PlanStatus.EXECUTING, PlanStatus.PARTIAL}
            connection.execute(
                """UPDATE write_plans SET status = ?,
                       lease_owner = CASE WHEN ? THEN lease_owner ELSE NULL END,
                       lease_expires_at = CASE WHEN ? THEN lease_expires_at ELSE NULL END
                   WHERE plan_id = ?""",
                (aggregate.value, keep_lease, keep_lease, receipt.plan_id),
            )
            connection.commit()

    def begin_reconcile(self, plan_id: str) -> WritePlan:
        """Fence an expired executor before any read-only reconciliation."""
        self.prepare()
        now = int(time.time())
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status, lease_expires_at FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise PlanTransitionError("plan was not found")
            status = PlanStatus(row[0])
            if row[1] is not None and int(row[1]) > now:
                connection.rollback()
                raise PlanTransitionError("execution lease is still active")
            if status is PlanStatus.EXECUTING:
                connection.execute(
                    """UPDATE write_plans SET status = ?, lease_owner = NULL,
                           lease_expires_at = NULL
                       WHERE plan_id = ? AND status = ? AND
                           (lease_expires_at IS NULL OR lease_expires_at <= ?)""",
                    (
                        PlanStatus.UNKNOWN.value,
                        plan_id,
                        PlanStatus.EXECUTING.value,
                        now,
                    ),
                )
            elif status in {
                PlanStatus.UNKNOWN,
                PlanStatus.LEGACY_UNKNOWN,
                PlanStatus.PARTIAL,
            }:
                connection.execute(
                    "UPDATE write_plans SET lease_owner = NULL, lease_expires_at = NULL WHERE plan_id = ?",
                    (plan_id,),
                )
            connection.commit()
        plan = self.get_plan(plan_id)
        if plan is None:
            raise PlanTransitionError("plan is not canonically rehydratable")
        return plan

    def record_reconciliation_receipt(self, receipt: ApplyReceipt) -> None:
        """Persist evidence only after the executor has been fenced."""
        if not receipt.plan_id or not receipt.operation_id:
            raise ValueError("canonical receipt requires plan_id and operation_id")
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            plan_row = connection.execute(
                "SELECT lease_owner FROM write_plans WHERE plan_id = ?",
                (receipt.plan_id,),
            ).fetchone()
            if plan_row is None or plan_row[0] is not None:
                connection.rollback()
                raise PlanTransitionError("reconciliation requires a fenced executor")
            updated = connection.execute(
                """UPDATE write_operations SET status = ?, receipt_json = ?,
                       updated_at = ?, reconciled = 1
                   WHERE plan_id = ? AND operation_id = ?
                     AND status IN ('ISSUED','EXECUTING','UNKNOWN','LEGACY_UNKNOWN')""",
                (
                    receipt.status.value,
                    self._canonical_json(receipt.to_dict()),
                    receipt.committed_at or int(time.time()),
                    receipt.plan_id,
                    receipt.operation_id,
                ),
            )
            if updated.rowcount != 1:
                connection.rollback()
                raise PlanTransitionError("operation is not reconcilable")
            statuses = [
                str(row[0])
                for row in connection.execute(
                    "SELECT status FROM write_operations WHERE plan_id = ? ORDER BY ordinal",
                    (receipt.plan_id,),
                )
            ]
            aggregate = self._aggregate_persisted_statuses(statuses)
            connection.execute(
                "UPDATE write_plans SET status = ? WHERE plan_id = ?",
                (aggregate.value, receipt.plan_id),
            )
            connection.commit()

    @staticmethod
    def _aggregate_persisted_statuses(statuses: list[str]) -> PlanStatus:
        completed: list[ApplyStatus] = []
        pending = False
        for status in statuses:
            try:
                completed.append(ApplyStatus(status))
            except ValueError:
                pending = True
        if pending:
            if any(status in {ApplyStatus.APPLIED, ApplyStatus.ALREADY_APPLIED} for status in completed):
                return PlanStatus.PARTIAL
            if ApplyStatus.UNKNOWN in completed:
                return PlanStatus.UNKNOWN
            if ApplyStatus.CONFLICT in completed:
                return PlanStatus.CONFLICT
            if ApplyStatus.RETRYABLE_NOT_APPLIED in completed:
                return PlanStatus.RETRYABLE_NOT_APPLIED
            if completed and all(status is ApplyStatus.REJECTED for status in completed):
                return PlanStatus.REJECTED
            return PlanStatus.EXECUTING
        return aggregate_plan_status(completed)

    def get_plan_record(self, plan_id: str) -> dict[str, Any] | None:
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.row_factory = sqlite3.Row
            plan = connection.execute(
                "SELECT * FROM write_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if plan is None:
                return None
            operations = connection.execute(
                """
                SELECT * FROM write_operations
                WHERE plan_id = ? ORDER BY ordinal
                """,
                (plan_id,),
            ).fetchall()
        return {
            "plan_id": plan["plan_id"],
            "tool_name": plan["tool_name"],
            "graph_target": json.loads(plan["graph_target_json"]),
            "principal": plan["principal"],
            "owner_principal": plan["owner_principal"] if "owner_principal" in plan.keys() else "",  # noqa: SIM118
            "payload": json.loads(plan["payload_json"]),
            "payload_digest": plan["payload_digest"],
            "schema_fingerprint": plan["schema_fingerprint"],
            "status": plan["status"],
            "created_at": plan["created_at"],
            "expires_at": plan["expires_at"],
            "confirmed_at": plan["confirmed_at"],
            "lease_owner": plan["lease_owner"],
            "lease_expires_at": plan["lease_expires_at"],
            "legacy_nonce_digest": (
                plan["legacy_nonce_digest"] if "legacy_nonce_digest" in plan.keys() else None  # noqa: SIM118
            ),
            "legacy_plan_hash": (
                plan["legacy_plan_hash"] if "legacy_plan_hash" in plan.keys() else None  # noqa: SIM118
            ),
            "legacy_expires_at": (
                plan["legacy_expires_at"] if "legacy_expires_at" in plan.keys() else None  # noqa: SIM118
            ),
            "operations": [
                {
                    "operation_id": operation["operation_id"],
                    "ordinal": operation["ordinal"],
                    "kind": operation["kind"],
                    "payload": json.loads(operation["payload_json"]),
                    "status": operation["status"],
                    "attempt": operation["attempt"],
                    "attempt_token": operation["attempt_token"],
                    "reconciled": bool(operation["reconciled"]),
                    "receipt": (json.loads(operation["receipt_json"]) if operation["receipt_json"] else None),
                    "updated_at": operation["updated_at"],
                }
                for operation in operations
            ],
        }

    def find_plan_by_legacy_locator(self, *, nonce_digest: str) -> dict[str, Any] | None:
        """Look up a persisted canonical plan by its SHA-256 legacy nonce digest."""
        if not nonce_digest:
            return None
        self.prepare()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            row = connection.execute(
                "SELECT plan_id FROM write_plans WHERE legacy_nonce_digest = ? LIMIT 1",
                (nonce_digest,),
            ).fetchone()
        if row is None:
            return None
        return self.get_plan_record(str(row[0]))

    def find_plan_by_legacy_plan_hash(
        self,
        *,
        plan_hash: str,
        owner_principals: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Look up the latest persisted canonical plan matching a legacy plan_hash."""
        if not plan_hash:
            return None
        self.prepare()
        clauses = ["legacy_plan_hash = ?"]
        params: list[Any] = [plan_hash]
        if owner_principals is not None:
            if not owner_principals:
                return None
            placeholders = ", ".join("?" for _ in owner_principals)
            clauses.append(f"owner_principal IN ({placeholders})")
            params.extend(owner_principals)
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            row = connection.execute(
                f"""
                SELECT plan_id FROM write_plans
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, plan_id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
        if row is None:
            return None
        return self.get_plan_record(str(row[0]))

    def list_plans(
        self,
        *,
        status: str | None = None,
        limit: int = 20,
        owner_principals: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        self.prepare()
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if owner_principals is not None:
            if not owner_principals:
                return []
            placeholders = ", ".join("?" for _ in owner_principals)
            clauses.append(f"owner_principal IN ({placeholders})")
            params.extend(owner_principals)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"""
                SELECT plan_id, tool_name, status, graph_target_json,
                       created_at, expires_at, confirmed_at
                FROM write_plans
                {where_sql}
                ORDER BY created_at DESC, plan_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            target = json.loads(row["graph_target_json"])
            items.append(
                {
                    "plan_id": row["plan_id"],
                    "tool_name": row["tool_name"],
                    "status": row["status"],
                    "graphspace": target.get("graphspace") or "DEFAULT",
                    "graph": target.get("graph_name") or target.get("graph") or "",
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                    "confirmed_at": row["confirmed_at"],
                }
            )
        return items

    def _migrate_schema(self, connection: sqlite3.Connection, version: int) -> None:
        """Apply additive schema steps in order; never silently downgrade."""
        if version < 1:
            self._ensure_v1_schema(connection)
            connection.execute("PRAGMA user_version = 1")
            version = 1
        if version < 2:
            plan_columns = {row[1] for row in connection.execute("PRAGMA table_info(write_plans)")}
            operation_columns = {row[1] for row in connection.execute("PRAGMA table_info(write_operations)")}
            if "lease_owner" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN lease_owner TEXT")
            if "lease_expires_at" not in plan_columns:
                connection.execute("ALTER TABLE write_plans ADD COLUMN lease_expires_at INTEGER")
            if "attempt_token" not in operation_columns:
                connection.execute("ALTER TABLE write_operations ADD COLUMN attempt_token TEXT")
            connection.execute("PRAGMA user_version = 2")
            version = 2
        if version < 3:
            operation_columns = {row[1] for row in connection.execute("PRAGMA table_info(write_operations)")}
            if "reconciled" not in operation_columns:
                connection.execute("ALTER TABLE write_operations ADD COLUMN reconciled INTEGER NOT NULL DEFAULT 0")
            connection.execute("PRAGMA user_version = 3")

    def _ensure_v1_schema(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS write_plans (
                plan_id TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                graph_target_json TEXT NOT NULL,
                principal TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                schema_fingerprint TEXT,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                confirmed_at INTEGER
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS write_operations (
                operation_id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt INTEGER NOT NULL DEFAULT 0,
                receipt_json TEXT,
                updated_at INTEGER NOT NULL,
                UNIQUE(plan_id, ordinal),
                FOREIGN KEY(plan_id) REFERENCES write_plans(plan_id)
            )
            """
        )

    def _migrate_legacy(self, connection: sqlite3.Connection) -> None:
        done = connection.execute("SELECT 1 FROM plan_store_meta WHERE key = 'legacy_migration_done'").fetchone()
        backfill_done = connection.execute(
            "SELECT 1 FROM plan_store_meta WHERE key = 'legacy_linked_locator_backfill_done' AND value = '2'"
        ).fetchone()
        if done is not None and backfill_done is not None:
            return
        if not self.legacy_database_path.exists():
            connection.execute(
                "INSERT OR IGNORE INTO plan_store_meta (key, value) VALUES ('legacy_migration_done', '1')"
            )
            connection.execute(
                "INSERT OR REPLACE INTO plan_store_meta (key, value) "
                "VALUES ('legacy_linked_locator_backfill_done', '2')"
            )
            return
        with closing(sqlite3.connect(self.legacy_database_path, timeout=30)) as legacy, legacy:
            legacy.row_factory = sqlite3.Row
            issued = self._legacy_rows(legacy, "issued_confirmations", "plan_hash")
            consumed = self._legacy_rows(legacy, "consumed_confirmations", "plan_hash")
            operations = self._legacy_rows(legacy, "write_operations", "plan_hash")

        for plan_hash in sorted(set(issued) | set(consumed) | set(operations)):
            issued_row = issued.get(plan_hash)
            consumed_row = consumed.get(plan_hash)
            operation_row = operations.get(plan_hash)
            linked_plan_id = self._row_value(issued_row, "plan_id") or self._row_value(operation_row, "plan_id")
            if linked_plan_id is not None:
                if backfill_done is None:
                    self._backfill_linked_legacy_locator(
                        connection,
                        linked_plan_id=str(linked_plan_id),
                        plan_hash=plan_hash,
                        issued=issued_row,
                        consumed=consumed_row,
                        operation=operation_row,
                    )
                continue
            if done is not None:
                continue
            if (
                connection.execute(
                    "SELECT 1 FROM write_plans WHERE legacy_plan_hash = ? LIMIT 1",
                    (plan_hash,),
                ).fetchone()
                is not None
            ):
                continue
            legacy_nonce = (
                self._row_value(issued_row, "nonce_digest")
                or self._row_value(consumed_row, "nonce_digest")
                or self._row_value(operation_row, "nonce_digest")
            )
            if (
                legacy_nonce is not None
                and connection.execute(
                    "SELECT 1 FROM write_plans WHERE legacy_nonce_digest = ? LIMIT 1",
                    (str(legacy_nonce),),
                ).fetchone()
                is not None
            ):
                continue
            self._migrate_legacy_plan(
                connection,
                plan_hash=plan_hash,
                issued=issued_row,
                consumed=consumed_row,
                operation=operation_row,
            )
        connection.execute("INSERT OR IGNORE INTO plan_store_meta (key, value) VALUES ('legacy_migration_done', '1')")
        connection.execute(
            "INSERT OR REPLACE INTO plan_store_meta (key, value) VALUES ('legacy_linked_locator_backfill_done', '2')"
        )

    def _backfill_linked_legacy_locator(
        self,
        connection: sqlite3.Connection,
        *,
        linked_plan_id: str,
        plan_hash: str,
        issued: sqlite3.Row | None,
        consumed: sqlite3.Row | None,
        operation: sqlite3.Row | None,
    ) -> None:
        """Backfill legacy confirmation locator columns onto an already-linked canonical plan.

        Preserves canonical payload, status, expiry, and receipts; rejects ownership or
        locator conflicts; and never makes a consumed legacy confirmation executable again.
        """
        if issued is None or consumed is not None:
            return
        issued_plan_id = self._row_value(issued, "plan_id")
        operation_plan_id = self._row_value(operation, "plan_id")
        if (
            issued_plan_id is not None
            and operation_plan_id is not None
            and str(issued_plan_id) != str(operation_plan_id)
        ):
            return
        nonce_digest = self._row_value(issued, "nonce_digest")
        raw_expires_at = self._row_value(issued, "expires_at")
        if not isinstance(nonce_digest, str) or not nonce_digest or raw_expires_at is None:
            return
        try:
            legacy_expires_at = int(raw_expires_at)
        except (TypeError, ValueError):
            return

        canonical = connection.execute(
            """
            SELECT plan_id, owner_principal, status, legacy_nonce_digest, legacy_plan_hash, legacy_expires_at
            FROM write_plans
            WHERE plan_id = ?
            """,
            (linked_plan_id,),
        ).fetchone()
        if canonical is None:
            return

        # Never make a legacy operation already past ISSUED executable via a canonical ISSUED row.
        op_status = self._row_value(operation, "status")
        if (
            op_status is not None
            and str(op_status) != PlanStatus.ISSUED.value
            and canonical[2] == PlanStatus.ISSUED.value
        ):
            return

        # Verify actor ownership consistency against write_plans.owner_principal, preserving
        # the existing rule that older ownerless ("") rows belong exclusively to local-stdio.
        from hugegraph_mcp.stores.base import default_stdio_actor

        issued_owner = str(self._row_value(issued, "owner_principal") or "").strip()
        canonical_owner = str(canonical[1] or "").strip()
        stdio_owner = default_stdio_actor().principal_key
        if issued_owner != canonical_owner and not (
            issued_owner in {"", stdio_owner} and canonical_owner in {"", stdio_owner}
        ):
            return

        # Reject conflicts if the canonical row already has any legacy locator columns set.
        if canonical[3] is not None or canonical[4] is not None or canonical[5] is not None:
            return

        # Reject conflicts if another plan already claims this nonce digest.
        if (
            connection.execute(
                "SELECT 1 FROM write_plans WHERE legacy_nonce_digest = ? LIMIT 1",
                (nonce_digest,),
            ).fetchone()
            is not None
        ):
            return

        try:
            connection.execute(
                """
                UPDATE write_plans
                SET legacy_nonce_digest = ?,
                    legacy_plan_hash = ?,
                    legacy_expires_at = ?
                WHERE plan_id = ?
                  AND legacy_nonce_digest IS NULL
                  AND legacy_plan_hash IS NULL
                  AND legacy_expires_at IS NULL
                """,
                (nonce_digest, plan_hash, legacy_expires_at, linked_plan_id),
            )
        except sqlite3.IntegrityError:
            return

    def _migrate_legacy_plan(
        self,
        connection: sqlite3.Connection,
        *,
        plan_hash: str,
        issued: sqlite3.Row | None,
        consumed: sqlite3.Row | None,
        operation: sqlite3.Row | None,
    ) -> None:
        payload_text = self._row_value(operation, "plan_payload_json")
        if payload_text is None:
            payload_text = self._row_value(issued, "plan_payload_json")
        payload, payload_valid = self._safe_json(payload_text)

        receipt_text = self._row_value(operation, "receipt_json")
        receipt, receipt_valid = self._safe_json(receipt_text)
        status = self._legacy_status(
            operation=operation,
            consumed=consumed,
            payload_valid=payload_valid,
            receipt_valid=receipt_valid,
        )
        if not payload_valid or not receipt_valid:
            receipt = {"reason_code": "CORRUPT_LEGACY_STATE"}

        created_at = int(
            self._row_value(issued, "issued_at")
            or self._row_value(consumed, "consumed_at")
            or self._row_value(operation, "updated_at")
            or 0
        )
        expires_at = int(self._row_value(issued, "expires_at") or self._row_value(consumed, "expires_at") or created_at)
        confirmed_at = int(self._row_value(consumed, "consumed_at")) if consumed else None
        plan_id = self.legacy_plan_id(plan_hash)
        payload_json = self._canonical_json(payload)
        receipt_json = self._canonical_json(receipt) if receipt is not None else None

        connection.execute(
            """
            INSERT OR IGNORE INTO write_plans (
                plan_id, tool_name, graph_target_json, principal, payload_json,
                payload_digest, schema_fingerprint, status, created_at,
                expires_at, confirmed_at
            ) VALUES (?, 'legacy', '{}', 'legacy', ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                plan_id,
                payload_json,
                plan_hash,
                status.value,
                created_at,
                expires_at,
                confirmed_at,
            ),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO write_operations (
                operation_id, plan_id, ordinal, kind, payload_json, status,
                attempt, receipt_json, updated_at
            ) VALUES (?, ?, 0, 'LEGACY_CONFIRMATION', ?, ?, ?, ?, ?)
            """,
            (
                self.legacy_operation_id(plan_hash),
                plan_id,
                payload_json,
                status.value,
                1 if consumed else 0,
                receipt_json,
                int(self._row_value(operation, "updated_at") or created_at),
            ),
        )

    @staticmethod
    def _legacy_status(
        *,
        operation: sqlite3.Row | None,
        consumed: sqlite3.Row | None,
        payload_valid: bool,
        receipt_valid: bool,
    ) -> PlanStatus:
        if not payload_valid or not receipt_valid:
            return PlanStatus.LEGACY_UNKNOWN
        raw_status = SQLitePlanStore._row_value(operation, "status")
        if raw_status is not None:
            try:
                return PlanStatus(raw_status)
            except ValueError:
                return PlanStatus.LEGACY_UNKNOWN
        if consumed is not None:
            return PlanStatus.LEGACY_UNKNOWN
        return PlanStatus.ISSUED

    @staticmethod
    def _legacy_rows(
        connection: sqlite3.Connection,
        table: str,
        key: str,
    ) -> dict[str, sqlite3.Row]:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return {}
        return {str(row[key]): row for row in connection.execute(f"SELECT * FROM {table}")}

    @staticmethod
    def _row_value(row: sqlite3.Row | None, key: str) -> Any:
        if row is None or key not in set(row.keys()):
            return None
        return row[key]

    @staticmethod
    def _safe_json(value: str | None) -> tuple[Any, bool]:
        if value is None:
            return None, True
        try:
            return json.loads(value), True
        except (TypeError, json.JSONDecodeError):
            return None, False

    @staticmethod
    def _canonical_json(value: Any) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    def _prepare_storage(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state_dir.chmod(0o700)
        descriptor = os.open(
            self.database_path,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY,
            0o600,
        )
        os.close(descriptor)
        self.database_path.chmod(0o600)


def plan_store_from_config(cfg=None) -> PlanStore:
    from hugegraph_mcp.runtime import get_current_actor, get_current_runtime

    rt = get_current_runtime()
    if cfg is None:
        if rt is not None:
            cfg = rt.config
        else:
            from hugegraph_mcp.config import get_effective_config

            cfg = get_effective_config()
    if not cfg.has_safe_write_store():
        raise PlanStoreUnavailableError("The configured plan store is not safe for this write topology")
    if cfg.plan_store_backend == "postgres":
        from hugegraph_mcp.stores.postgres import PostgresPlanStore, PostgresSyncPlanStore

        actor = get_current_actor()
        if rt is not None and isinstance(rt.plan_store, PostgresPlanStore):
            return PostgresSyncPlanStore(rt.plan_store, actor=actor, loop=rt._loop)
        if not cfg.plan_store_dsn:
            raise PlanStoreUnavailableError("PostgreSQL plan store requires plan_store_dsn")
        return PostgresSyncPlanStore(
            PostgresPlanStore(cfg.plan_store_dsn, deployment_id=cfg.deployment_id),
            actor=actor,
            loop=None,
        )
    if cfg.plan_store_backend != "sqlite":
        raise PlanStoreUnavailableError(f"Unsupported plan_store_backend: {cfg.plan_store_backend!r}")
    from hugegraph_mcp.runtime import get_current_actor

    return ActorScopedSQLitePlanStore(SQLitePlanStore(cfg.state_dir), actor=get_current_actor())


class ActorScopedSQLitePlanStore(SQLitePlanStore):
    """Actor-scoped sync wrapper around SQLitePlanStore enforcing plan ownership."""

    def __init__(self, base: SQLitePlanStore, *, actor: Any) -> None:
        super().__init__(base.state_dir)
        self._base = base
        self._actor = actor

    def _is_owner_record(self, record: dict[str, Any] | None) -> bool:
        if record is None:
            return False
        owner = str(record.get("owner_principal") or "")
        if getattr(self._actor, "issuer", "") == "local-stdio":
            return owner in {"", self._actor.principal_key}
        return owner == self._actor.principal_key

    def _require_owner(self, plan_id: str) -> None:
        record = self._base.get_plan_record(plan_id)
        if not self._is_owner_record(record):
            raise PlanTransitionError(f"plan {plan_id!r} was not found")

    def save_plan(
        self,
        plan: WritePlan,
        *,
        owner_principal: str | None = None,
        legacy_nonce_digest: str | None = None,
        legacy_plan_hash: str | None = None,
        legacy_expires_at: int | None = None,
    ) -> None:
        self._base.save_plan(
            plan,
            owner_principal=owner_principal or self._actor.principal_key,
            legacy_nonce_digest=legacy_nonce_digest,
            legacy_plan_hash=legacy_plan_hash,
            legacy_expires_at=legacy_expires_at,
        )

    def get_plan(self, plan_id: str) -> WritePlan | None:
        record = self._base.get_plan_record(plan_id)
        if not self._is_owner_record(record):
            return None
        return self._base.get_plan(plan_id)

    def get_plan_record(self, plan_id: str) -> dict[str, Any] | None:
        record = self._base.get_plan_record(plan_id)
        if not self._is_owner_record(record):
            return None
        return record

    def find_plan_by_legacy_locator(self, *, nonce_digest: str) -> dict[str, Any] | None:
        record = self._base.find_plan_by_legacy_locator(nonce_digest=nonce_digest)
        if not self._is_owner_record(record):
            return None
        return record

    def find_plan_by_legacy_plan_hash(self, *, plan_hash: str) -> dict[str, Any] | None:
        if getattr(self._actor, "issuer", "") == "local-stdio":
            owners: tuple[str, ...] = ("", self._actor.principal_key)
        else:
            owners = (self._actor.principal_key,)
        return self._base.find_plan_by_legacy_plan_hash(plan_hash=plan_hash, owner_principals=owners)

    def transition_plan(
        self,
        plan_id: str,
        *,
        expected: PlanStatus,
        target: PlanStatus,
    ) -> WritePlan:
        self._require_owner(plan_id)
        return self._base.transition_plan(plan_id, expected=expected, target=target)

    def expire_plan(self, plan_id: str) -> None:
        self._require_owner(plan_id)
        self._base.expire_plan(plan_id)

    def claim_plan(
        self,
        plan_id: str,
        *,
        owner_token: str | None = None,
        lease_seconds: int = 30,
        resume: bool = False,
        check_expiry: bool = False,
    ) -> tuple[WritePlan, bool]:
        self._require_owner(plan_id)
        return self._base.claim_plan(
            plan_id,
            owner_token=owner_token,
            lease_seconds=lease_seconds,
            resume=resume,
            check_expiry=check_expiry,
        )

    def renew_lease(
        self,
        plan_id: str,
        *,
        owner_token: str,
        lease_seconds: int = 30,
    ) -> int:
        self._require_owner(plan_id)
        return self._base.renew_lease(
            plan_id,
            owner_token=owner_token,
            lease_seconds=lease_seconds,
        )

    def finish_plan(
        self,
        plan_id: str,
        *,
        owner_token: str,
        target: PlanStatus,
    ) -> WritePlan:
        self._require_owner(plan_id)
        return self._base.finish_plan(plan_id, owner_token=owner_token, target=target)

    def mark_uncertain_plan(self, plan_id: str) -> WritePlan:
        self._require_owner(plan_id)
        return self._base.mark_uncertain_plan(plan_id)

    def claim_operation(
        self,
        plan_id: str,
        operation_id: str,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
        lease_seconds: int = 30,
    ) -> int:
        self._require_owner(plan_id)
        return self._base.claim_operation(
            plan_id,
            operation_id,
            owner_token=owner_token,
            attempt_token=attempt_token,
            lease_seconds=lease_seconds,
        )

    def record_receipt(
        self,
        receipt: ApplyReceipt,
        *,
        owner_token: str | None = None,
        attempt_token: str | None = None,
    ) -> None:
        self._require_owner(receipt.plan_id)
        self._base.record_receipt(receipt, owner_token=owner_token, attempt_token=attempt_token)

    def begin_reconcile(self, plan_id: str) -> WritePlan:
        self._require_owner(plan_id)
        return self._base.begin_reconcile(plan_id)

    def record_reconciliation_receipt(self, receipt: ApplyReceipt) -> None:
        self._require_owner(receipt.plan_id)
        self._base.record_reconciliation_receipt(receipt)

    def list_plans(self, *, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if getattr(self._actor, "issuer", "") == "local-stdio":
            owners: tuple[str, ...] = ("", self._actor.principal_key)
        else:
            owners = (self._actor.principal_key,)
        return self._base.list_plans(status=status, limit=limit, owner_principals=owners)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)
