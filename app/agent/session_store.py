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
                    created_at TEXT NOT NULL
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
            connection.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_session(self) -> dict[str, str]:
        session_id = str(uuid.uuid4())
        created_at = self._now()
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO sessions (id, created_at) VALUES (?, ?)",
                (session_id, created_at),
            )
            connection.commit()
        return {"id": session_id, "created_at": created_at}

    def get_session(self, session_id: str) -> dict[str, str] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT id, created_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return dict(row) if row else None

    def append_message(
        self,
        session_id: str,
        message: dict[str, Any],
    ) -> None:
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
            connection.commit()

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        if self.get_session(session_id) is None:
            raise SessionNotFoundError(session_id)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT payload FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]
