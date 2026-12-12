# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Persistent, atomic ledger for single-use write confirmations."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from hugegraph_mcp.config import get_effective_config
from hugegraph_mcp.plan_hash import DEFAULT_PLAN_TTL_SECONDS
from hugegraph_mcp.write_plan import PlanStatus


class ConfirmationAlreadyUsedError(Exception):
    """The nonce has already authorized a write attempt."""


class ConfirmationStoreUnavailableError(Exception):
    """The durable confirmation ledger cannot safely record a write."""


class ConfirmationNotIssuedError(Exception):
    """The submitted plan was not issued by a server-side dry-run."""


class ConfirmationPlanMismatchError(Exception):
    """The submitted confirmation does not match the issued plan."""


class ConfirmationPlanExpiredError(Exception):
    """The server-issued plan is expired or exceeds the allowed TTL."""


class ConfirmationStore:
    """SQLite-backed confirmation ledger with a globally unique nonce digest."""

    DATABASE_NAME = "confirmations.sqlite3"

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.database_path = self.state_dir / self.DATABASE_NAME

    @classmethod
    def from_config(cls) -> ConfirmationStore:
        return cls(get_effective_config().state_dir)

    def has_consumed(self, nonce: str | None) -> bool:
        """Check whether a nonce was consumed without creating persistent state."""
        if not nonce or not self.database_path.exists():
            return False
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(consumed_confirmations)")}
                if not columns:
                    return False
                if "owner_principal" in columns:
                    row = connection.execute(
                        """
                        SELECT owner_principal FROM consumed_confirmations
                        WHERE nonce_digest = ? LIMIT 1
                        """,
                        (nonce_digest,),
                    ).fetchone()
                    if row is None:
                        return False
                    return self._owner_matches(str(row[0] or ""))
                row = connection.execute(
                    """
                    SELECT 1 FROM consumed_confirmations
                    WHERE nonce_digest = ? LIMIT 1
                    """,
                    (nonce_digest,),
                ).fetchone()
                if row is None:
                    return False
                return self._owner_matches("")
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def operation_for_nonce(self, nonce: str | None) -> dict[str, Any] | None:
        """Return durable execution state for a consumed nonce."""
        if not nonce or not self.database_path.exists():
            return None
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        return self._operation_row("nonce_digest", nonce_digest)

    def operation_for_plan(self, plan_hash: str | None) -> dict[str, Any] | None:
        """Return durable execution state for a plan hash."""
        if not plan_hash or not self.database_path.exists():
            return None
        return self._operation_row("plan_hash", plan_hash)

    def record_outcome(
        self,
        *,
        plan_hash: str,
        status: PlanStatus,
        receipt: dict[str, Any],
    ) -> None:
        """Persist a final or reconcilable outcome after execution."""
        try:
            receipt_json = json.dumps(
                receipt,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            self._prepare_storage()
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                connection.execute("PRAGMA synchronous = FULL")
                self._ensure_schema(connection)
                existing = connection.execute(
                    "SELECT owner_principal FROM write_operations WHERE plan_hash = ? LIMIT 1",
                    (plan_hash,),
                ).fetchone()
                if existing is None or not self._owner_matches(str(existing[0] or "")):
                    raise ConfirmationNotIssuedError
                updated = connection.execute(
                    """
                    UPDATE write_operations
                    SET status = ?, receipt_json = ?, updated_at = ?
                    WHERE plan_hash = ?
                    """,
                    (status.value, receipt_json, int(time.time()), plan_hash),
                )
                if updated.rowcount != 1:
                    raise ConfirmationNotIssuedError
                connection.commit()
        except ConfirmationNotIssuedError:
            raise
        except (OSError, sqlite3.Error, TypeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def _current_owner(self) -> tuple[str, bool]:
        from hugegraph_mcp.runtime import get_current_actor

        actor = get_current_actor()
        return actor.principal_key, actor.issuer == "local-stdio"

    def _owner_matches(self, stored_owner: str) -> bool:
        principal_key, is_stdio = self._current_owner()
        if is_stdio:
            return stored_owner in {"", principal_key}
        return stored_owner == principal_key

    def issue(
        self,
        *,
        nonce: str,
        plan_hash: str,
        expires_at: int,
        plan_payload: Any | None = None,
    ) -> None:
        """Persist a server-issued dry-run plan before returning it to the caller."""
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        issued_at = int(time.time())
        expires_at = int(expires_at)
        owner_principal, _ = self._current_owner()
        payload_json = (
            json.dumps(
                plan_payload,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            if plan_payload is not None
            else None
        )
        if expires_at <= issued_at or expires_at > issued_at + DEFAULT_PLAN_TTL_SECONDS:
            raise ConfirmationPlanExpiredError

        try:
            self._prepare_storage()
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                connection.execute("PRAGMA synchronous = FULL")
                self._ensure_schema(connection)
                self._cleanup_expired(connection, issued_at)
                connection.execute(
                    """
                    INSERT INTO issued_confirmations (
                        nonce_digest, plan_hash, expires_at, issued_at, plan_payload_json, owner_principal
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(nonce_digest) DO UPDATE SET
                        plan_hash = excluded.plan_hash,
                        expires_at = excluded.expires_at,
                        issued_at = excluded.issued_at,
                        plan_payload_json = excluded.plan_payload_json,
                        owner_principal = excluded.owner_principal
                    WHERE issued_confirmations.plan_hash = excluded.plan_hash
                    """,
                    (nonce_digest, plan_hash, expires_at, issued_at, payload_json, owner_principal),
                )
                row = connection.execute(
                    """
                    SELECT plan_hash, expires_at, plan_payload_json
                    FROM issued_confirmations
                    WHERE nonce_digest = ?
                    """,
                    (nonce_digest,),
                ).fetchone()
                if row != (plan_hash, expires_at, payload_json):
                    raise ConfirmationPlanMismatchError
        except (ConfirmationPlanExpiredError, ConfirmationPlanMismatchError):
            raise
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def issued_payload(self, *, nonce: str, plan_hash: str, expires_at: int) -> Any | None:
        """Load the immutable server-side payload bound to an issued plan."""
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        current_time = int(time.time())
        try:
            if self.state_dir.exists() and not self.state_dir.is_dir():
                raise ConfirmationStoreUnavailableError
            if not self.database_path.exists():
                raise ConfirmationNotIssuedError
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                self._ensure_schema(connection)
                row = connection.execute(
                    """
                    SELECT plan_hash, expires_at, issued_at, plan_payload_json, owner_principal
                    FROM issued_confirmations WHERE nonce_digest = ?
                    """,
                    (nonce_digest,),
                ).fetchone()
            if row is None:
                raise ConfirmationNotIssuedError
            issued_hash, issued_expires_at, issued_at, payload_json, stored_owner = row
            if not self._owner_matches(str(stored_owner or "")):
                raise ConfirmationNotIssuedError
            if issued_hash != plan_hash or issued_expires_at != int(expires_at):
                raise ConfirmationPlanMismatchError
            if current_time > issued_expires_at or issued_expires_at > issued_at + DEFAULT_PLAN_TTL_SECONDS:
                raise ConfirmationPlanExpiredError
            return json.loads(payload_json) if payload_json is not None else None
        except (
            ConfirmationNotIssuedError,
            ConfirmationPlanMismatchError,
            ConfirmationPlanExpiredError,
        ):
            raise
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def bind_plan_id(self, *, nonce: str, plan_id: str) -> None:
        """Associate a WritePlan plan_id with an issued confirmation token."""
        if not self.database_path.exists():
            return
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                self._ensure_schema(connection)
                connection.execute(
                    "UPDATE issued_confirmations SET plan_id = ? WHERE nonce_digest = ?",
                    (plan_id, nonce_digest),
                )
        except (OSError, sqlite3.Error) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def plan_id_for_nonce(self, nonce: str | None) -> str | None:
        """Return the canonical WritePlan plan_id bound to an issued nonce, if any."""
        if not nonce or not self.database_path.exists():
            return None
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                self._ensure_schema(connection)
                row = connection.execute(
                    """
                    SELECT plan_id, owner_principal FROM issued_confirmations
                    WHERE nonce_digest = ? LIMIT 1
                    """,
                    (nonce_digest,),
                ).fetchone()
                if row is None:
                    return None
                stored_plan_id, stored_owner = row
                if not self._owner_matches(str(stored_owner or "")):
                    return None
                return str(stored_plan_id) if stored_plan_id else None
        except (OSError, sqlite3.Error) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def plan_id_for_plan_hash(self, plan_hash: str | None) -> str | None:
        """Return the canonical WritePlan plan_id recorded on a write_operations row, if any."""
        if not plan_hash or not self.database_path.exists():
            return None
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                self._ensure_schema(connection)
                row = connection.execute(
                    "SELECT plan_id, owner_principal FROM write_operations WHERE plan_hash = ? LIMIT 1",
                    (plan_hash,),
                ).fetchone()
                if row is None or not self._owner_matches(str(row[1] or "")):
                    return None
                return str(row[0]) if row[0] else None
        except (OSError, sqlite3.Error) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def revoke_by_plan_id(self, plan_id: str) -> int:
        """Revoke any issued legacy confirmation token bound to plan_id."""
        if not self.database_path.exists():
            return 0
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                self._ensure_schema(connection)
                cur = connection.execute(
                    "DELETE FROM issued_confirmations WHERE plan_id = ?",
                    (plan_id,),
                )
                return int(cur.rowcount or 0)
        except (OSError, sqlite3.Error) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def consume(self, *, nonce: str, plan_hash: str, expires_at: int) -> Any | None:
        """Atomically validate and consume a server-issued dry-run plan."""
        nonce_digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        consumed_at = int(time.time())

        try:
            self._prepare_storage()
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                connection.execute("PRAGMA synchronous = FULL")
                self._ensure_schema(connection)
                try:
                    self._cleanup_expired(connection, consumed_at)
                except sqlite3.Error:
                    connection.rollback()
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    consumed = connection.execute(
                        """
                        SELECT 1 FROM consumed_confirmations
                        WHERE nonce_digest = ? LIMIT 1
                        """,
                        (nonce_digest,),
                    ).fetchone()
                    if consumed is not None:
                        raise ConfirmationAlreadyUsedError
                    issued = connection.execute(
                        """
                        SELECT plan_hash, expires_at, issued_at, plan_payload_json, owner_principal, plan_id
                        FROM issued_confirmations WHERE nonce_digest = ?
                        """,
                        (nonce_digest,),
                    ).fetchone()
                    if issued is None:
                        raise ConfirmationNotIssuedError
                    issued_hash, issued_expires_at, issued_at, payload_json, stored_owner, bound_plan_id = issued
                    if not self._owner_matches(str(stored_owner or "")):
                        raise ConfirmationNotIssuedError
                    if issued_hash != plan_hash or issued_expires_at != int(expires_at):
                        raise ConfirmationPlanMismatchError
                    if consumed_at > issued_expires_at or issued_expires_at > issued_at + DEFAULT_PLAN_TTL_SECONDS:
                        raise ConfirmationPlanExpiredError
                    owner_principal = str(stored_owner or "") or self._current_owner()[0]
                    connection.execute(
                        """
                        INSERT INTO consumed_confirmations (
                            nonce_digest, plan_hash, expires_at, consumed_at, owner_principal
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (nonce_digest, plan_hash, int(expires_at), consumed_at, owner_principal),
                    )
                    connection.execute(
                        """
                        INSERT INTO write_operations (
                            plan_hash, nonce_digest, plan_payload_json,
                            status, receipt_json, updated_at, plan_id, owner_principal
                        ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)
                        """,
                        (
                            plan_hash,
                            nonce_digest,
                            payload_json,
                            PlanStatus.EXECUTING.value,
                            consumed_at,
                            bound_plan_id,
                            owner_principal,
                        ),
                    )
                    connection.execute(
                        "DELETE FROM issued_confirmations WHERE nonce_digest = ?",
                        (nonce_digest,),
                    )
                    connection.commit()
                    return json.loads(payload_json) if payload_json is not None else None
                except sqlite3.IntegrityError as exc:
                    raise ConfirmationAlreadyUsedError from exc
        except (
            ConfirmationAlreadyUsedError,
            ConfirmationNotIssuedError,
            ConfirmationPlanMismatchError,
            ConfirmationPlanExpiredError,
        ):
            raise
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def _cleanup_expired(self, connection: sqlite3.Connection, current_time: int) -> None:
        """Best-effort cleanup that never authorizes or blocks a current plan."""
        connection.execute(
            "DELETE FROM consumed_confirmations WHERE expires_at < ?",
            (current_time,),
        )
        connection.execute(
            "DELETE FROM issued_confirmations WHERE expires_at < ?",
            (current_time,),
        )
        connection.commit()

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        """Create additive tables so existing confirmation databases remain valid."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS consumed_confirmations (
                nonce_digest TEXT PRIMARY KEY,
                plan_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                consumed_at INTEGER NOT NULL
            )
            """
        )
        consumed_columns = {row[1] for row in connection.execute("PRAGMA table_info(consumed_confirmations)")}
        if "owner_principal" not in consumed_columns:
            connection.execute("ALTER TABLE consumed_confirmations ADD COLUMN owner_principal TEXT NOT NULL DEFAULT ''")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS issued_confirmations (
                nonce_digest TEXT PRIMARY KEY,
                plan_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                issued_at INTEGER NOT NULL,
                plan_payload_json TEXT
            )
            """
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(issued_confirmations)")}
        if "plan_payload_json" not in columns:
            connection.execute("ALTER TABLE issued_confirmations ADD COLUMN plan_payload_json TEXT")
        if "owner_principal" not in columns:
            connection.execute("ALTER TABLE issued_confirmations ADD COLUMN owner_principal TEXT NOT NULL DEFAULT ''")
        if "plan_id" not in columns:
            connection.execute("ALTER TABLE issued_confirmations ADD COLUMN plan_id TEXT")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS write_operations (
                plan_hash TEXT PRIMARY KEY,
                nonce_digest TEXT NOT NULL UNIQUE,
                plan_payload_json TEXT,
                status TEXT NOT NULL,
                receipt_json TEXT,
                updated_at INTEGER NOT NULL,
                plan_id TEXT
            )
            """
        )
        op_columns = {row[1] for row in connection.execute("PRAGMA table_info(write_operations)")}
        if "plan_id" not in op_columns:
            connection.execute("ALTER TABLE write_operations ADD COLUMN plan_id TEXT")
        if "owner_principal" not in op_columns:
            connection.execute("ALTER TABLE write_operations ADD COLUMN owner_principal TEXT NOT NULL DEFAULT ''")
        connection.commit()

    def _operation_row(self, field: str, value: str) -> dict[str, Any] | None:
        if field not in {"nonce_digest", "plan_hash"}:
            raise ValueError("Unsupported operation lookup field")
        try:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(write_operations)")}
                if not columns:
                    return None
                has_owner = "owner_principal" in columns
                owner_select = ", owner_principal" if has_owner else ""
                query = (
                    f"SELECT plan_hash, status, plan_payload_json, receipt_json, updated_at{owner_select} "
                    f"FROM write_operations WHERE {field} = ?"
                )
                row = connection.execute(query, (value,)).fetchone()
            if row is None:
                return None
            stored_owner = str(row[5] or "") if has_owner else ""
            if not self._owner_matches(stored_owner):
                return None
            plan_hash, status, payload_json, receipt_json, updated_at = row[:5]
            return {
                "plan_hash": plan_hash,
                "status": status,
                "plan": json.loads(payload_json) if payload_json else None,
                "receipt": json.loads(receipt_json) if receipt_json else None,
                "updated_at": updated_at,
            }
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise ConfirmationStoreUnavailableError from exc

    def _prepare_storage(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _restrict_permissions(self.state_dir, 0o700)

        descriptor = os.open(
            self.database_path,
            os.O_CREAT | os.O_APPEND | os.O_WRONLY,
            0o600,
        )
        os.close(descriptor)
        _restrict_permissions(self.database_path, 0o600)


def _restrict_permissions(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except (NotImplementedError, OSError):
        if os.name == "posix":
            raise
