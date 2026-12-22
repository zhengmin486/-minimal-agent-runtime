from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class SessionNotFoundError(LookupError):
    pass


class SQLiteSessionStore:
    """SQLite persistence for independent, resumable conversation sessions."""

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        if database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    pending_state TEXT
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session_id_id
                    ON messages(session_id, id);
                """
            )
            self._migrate(connection)
            connection.commit()

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """Bring a database created by the earlier scaffold up to date."""
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "user_id" not in columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN user_id TEXT NOT NULL DEFAULT 'default'"
            )
        if "updated_at" not in columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
            )
            connection.execute(
                "UPDATE sessions SET updated_at = created_at WHERE updated_at = ''"
            )
        if "pending_state" not in columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN pending_state TEXT"
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_session(self, user_id: str = "default") -> dict[str, str]:
        session_id = str(uuid.uuid4())
        owner = (user_id or "").strip() or "default"
        now = self._now()
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO sessions (id, user_id, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (session_id, owner, now, now),
            )
            connection.commit()
        return {
            "id": session_id,
            "user_id": owner,
            "created_at": now,
            "updated_at": now,
            "pending_state": None,
        }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT id, user_id, created_at, updated_at, pending_state
                FROM sessions WHERE id = ?
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        session = dict(row)
        raw_pending = session.pop("pending_state")
        session["pending_state"] = (
            json.loads(raw_pending) if raw_pending else None
        )
        return session

    def set_pending_state(
        self,
        session_id: str,
        state: dict[str, Any] | None,
    ) -> None:
        """Persist (or clear) the paused state of a turn waiting for approval."""
        payload = json.dumps(state, ensure_ascii=False) if state is not None else None
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "UPDATE sessions SET pending_state = ?, updated_at = ? WHERE id = ?",
                (payload, self._now(), session_id),
            )
            if cursor.rowcount == 0:
                raise SessionNotFoundError(session_id)
            connection.commit()

    def list_sessions(self, user_id: str | None = None) -> list[dict[str, str]]:
        with closing(self._connect()) as connection:
            if user_id is None:
                rows = connection.execute(
                    """
                    SELECT id, user_id, created_at, updated_at
                    FROM sessions ORDER BY updated_at DESC, id ASC
                    """
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT id, user_id, created_at, updated_at
                    FROM sessions WHERE user_id = ?
                    ORDER BY updated_at DESC, id ASC
                    """,
                    (user_id,),
                ).fetchall()
        return [dict(row) for row in rows]

    def delete_session(self, session_id: str) -> bool:
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE id = ?",
                (session_id,),
            )
            connection.commit()
            return cursor.rowcount > 0

    def append_message(
        self,
        session_id: str,
        message: dict[str, Any],
    ) -> int:
        """Append one message and return its row id (used to roll back a turn)."""
        created_at = self._now()
        payload = json.dumps(message, ensure_ascii=False)
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT INTO messages (session_id, payload, created_at)
                SELECT id, ?, ? FROM sessions WHERE id = ?
                """,
                (payload, created_at, session_id),
            )
            if cursor.rowcount == 0:
                raise SessionNotFoundError(session_id)
            message_id = int(cursor.lastrowid)
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (created_at, session_id),
            )
            connection.commit()
        return message_id

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            exists = connection.execute(
                "SELECT 1 FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if exists is None:
                raise SessionNotFoundError(session_id)
            rows = connection.execute(
                """
                SELECT payload FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def delete_messages_from(self, session_id: str, first_message_id: int) -> int:
        """Remove this session's messages with id >= first_message_id.

        The runtime uses it to roll back a failed turn so no half-written
        assistant/tool records stay in the conversation.
        """
        with closing(self._connect()) as connection:
            exists = connection.execute(
                "SELECT 1 FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if exists is None:
                raise SessionNotFoundError(session_id)
            cursor = connection.execute(
                "DELETE FROM messages WHERE session_id = ? AND id >= ?",
                (session_id, first_message_id),
            )
            connection.commit()
            return cursor.rowcount
