from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class ApprovalNotFoundError(LookupError):
    pass


class ApprovalStateError(RuntimeError):
    """Raised when an approval cannot be decided or consumed in its current state."""


@dataclass(frozen=True)
class ApprovalRecord:
    id: str
    session_id: str
    trace_id: str
    tool_call_id: str
    tool_name: str
    arguments_fingerprint: str
    arguments_json: str
    status: str
    created_at: str
    expires_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    consumed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments_fingerprint": self.arguments_fingerprint,
            "arguments": json.loads(self.arguments_json),
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "decided_at": self.decided_at,
            "decided_by": self.decided_by,
            "consumed_at": self.consumed_at,
        }


def canonical_arguments(arguments: dict[str, Any]) -> str:
    """Stable JSON encoding used for the action fingerprint."""
    return json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def fingerprint_action(tool_name: str, arguments: dict[str, Any]) -> str:
    """Fingerprint the exact action (tool + normalized arguments).

    Adapted from ACC's action-fingerprint approval: an approval is bound to
    the action content, not just to a tool name, so approving one write can
    never authorize a different write.
    """
    payload = f"{tool_name}\n{canonical_arguments(arguments)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ApprovalStore:
    """SQLite store for approval-gated tool calls.

    State machine: ``pending -> approved | rejected -> consumed``.
    Decisions and consumption use conditional UPDATE statements (CAS) so a
    pending approval can be decided once and an approved one consumed once,
    even if two callers race.
    """

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        if database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    tool_call_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_fingerprint TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    consumed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_session
                    ON approvals(session_id, created_at);
                """
            )
            connection.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            id=row["id"],
            session_id=row["session_id"],
            trace_id=row["trace_id"],
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            arguments_fingerprint=row["arguments_fingerprint"],
            arguments_json=row["arguments_json"],
            status=row["status"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            consumed_at=row["consumed_at"],
        )

    def create(
        self,
        *,
        session_id: str,
        trace_id: str,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        ttl_seconds: int = 600,
    ) -> ApprovalRecord:
        approval_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        created_at = now.isoformat()
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
        arguments_json = canonical_arguments(arguments)
        fingerprint = fingerprint_action(tool_name, arguments)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO approvals (
                    id, session_id, trace_id, tool_call_id, tool_name,
                    arguments_fingerprint, arguments_json, status,
                    created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    approval_id,
                    session_id,
                    trace_id,
                    tool_call_id,
                    tool_name,
                    fingerprint,
                    arguments_json,
                    created_at,
                    expires_at,
                ),
            )
            connection.commit()
        return self.get(approval_id)  # type: ignore[return-value]

    def get(self, approval_id: str) -> ApprovalRecord | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_for_session(
        self,
        session_id: str,
        limit: int = 100,
    ) -> list[ApprovalRecord]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM approvals
                WHERE session_id = ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def decide(
        self,
        approval_id: str,
        *,
        approved: bool,
        approver: str = "user",
    ) -> ApprovalRecord:
        """Record a decision once; CAS on status='pending' and not expired."""
        now = self._now()
        status = "approved" if approved else "rejected"
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE approvals
                SET status = ?, decided_at = ?, decided_by = ?
                WHERE id = ? AND status = 'pending' AND expires_at > ?
                """,
                (status, now, approver or "user", approval_id, now),
            )
            connection.commit()
        if cursor.rowcount == 0:
            record = self.get(approval_id)
            if record is None:
                raise ApprovalNotFoundError(approval_id)
            if record.status != "pending":
                raise ApprovalStateError(f"Approval is already {record.status}")
            raise ApprovalStateError("Approval has expired")
        return self.get(approval_id)  # type: ignore[return-value]

    def consume(self, approval_id: str) -> ApprovalRecord:
        """Mark an approved, unexpired approval as consumed exactly once."""
        now = self._now()
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE approvals
                SET status = 'consumed', consumed_at = ?
                WHERE id = ? AND status = 'approved' AND expires_at > ?
                """,
                (now, approval_id, now),
            )
            connection.commit()
        if cursor.rowcount == 0:
            record = self.get(approval_id)
            if record is None:
                raise ApprovalNotFoundError(approval_id)
            if record.status == "rejected":
                raise ApprovalStateError("Approval was rejected")
            if record.status == "consumed":
                raise ApprovalStateError("Approval was already consumed")
            if record.expires_at <= now:
                raise ApprovalStateError("Approval has expired")
            if record.status == "pending":
                raise ApprovalStateError("Approval is still pending")
            raise ApprovalStateError("Approval has expired")
        return self.get(approval_id)  # type: ignore[return-value]
