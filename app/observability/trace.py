from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol


class TraceSink(Protocol):
    def emit(self, event: str, **fields: Any) -> None:
        ...


class NullTrace:
    def emit(self, event: str, **fields: Any) -> None:
        return None


class LoggingTrace:
    def __init__(self, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger("agent.trace")

    def emit(self, event: str, **fields: Any) -> None:
        self.logger.info(
            "agent event",
            extra={"trace_event": event, "trace_fields": fields},
        )


class CompositeTrace:
    """Fan out one event to several sinks, e.g. logging plus SQLite."""

    def __init__(self, *sinks: TraceSink) -> None:
        self.sinks = [sink for sink in sinks if sink is not None]

    def emit(self, event: str, **fields: Any) -> None:
        for sink in self.sinks:
            sink.emit(event, **fields)


class SQLiteTraceStore:
    """Persist trace events so an agent run can be inspected afterwards.

    ``trace_id`` and ``session_id`` are lifted into their own columns for
    filtering; every other field is stored as JSON in ``payload``.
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
                CREATE TABLE IF NOT EXISTS trace_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trace_id TEXT,
                    session_id TEXT,
                    event TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trace_events_session
                    ON trace_events(session_id, id);
                CREATE INDEX IF NOT EXISTS idx_trace_events_trace
                    ON trace_events(trace_id, id);
                """
            )
            connection.commit()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def emit(self, event: str, **fields: Any) -> None:
        trace_id = fields.pop("trace_id", None)
        session_id = fields.pop("session_id", None)
        payload = json.dumps(fields, ensure_ascii=False, default=str)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO trace_events (trace_id, session_id, event, payload, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (trace_id, session_id, event, payload, self._now()),
            )
            connection.commit()

    def list_events(
        self,
        session_id: str | None = None,
        trace_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if trace_id is not None:
            clauses.append("trace_id = ?")
            params.append(trace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT id, trace_id, session_id, event, payload, created_at
                FROM trace_events
                {where}
                ORDER BY id ASC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            events.append(item)
        return events
