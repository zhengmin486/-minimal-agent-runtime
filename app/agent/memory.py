from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class MemoryItem:
    id: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


class MemoryStore(Protocol):
    """Long-term memory contract; independent from session message storage."""

    def retrieve(
        self,
        query: str,
        *,
        user_id: str = "default",
        limit: int = 5,
    ) -> list[MemoryItem]:
        ...

    def save(
        self,
        content: str,
        *,
        user_id: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        ...

    def list(
        self,
        *,
        user_id: str = "default",
        limit: int = 50,
    ) -> list[MemoryItem]:
        ...


class EmptyMemoryStore:
    """Placeholder implementation used when no memory backend is configured."""

    def retrieve(
        self,
        query: str,
        *,
        user_id: str = "default",
        limit: int = 5,
    ) -> list[MemoryItem]:
        return []

    def save(
        self,
        content: str,
        *,
        user_id: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        raise NotImplementedError("Persistent memory storage is not implemented yet.")

    def list(
        self,
        *,
        user_id: str = "default",
        limit: int = 50,
    ) -> list[MemoryItem]:
        return []


_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_for_memory(text: str) -> set[str]:
    """Split text into searchable terms: latin words plus CJK bigrams.

    SQLite's built-in tokenizers do not segment Chinese text well, so CJK runs
    are indexed as overlapping bigrams (single characters when the run is one
    character long). Retrieval stays dependency-free and deterministic.
    """
    lowered = str(text or "").lower()
    tokens = set(_WORD_RE.findall(lowered))
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


class SQLiteMemoryStore:
    """SQLite-backed long-term memory with lightweight term-overlap retrieval.

    Each user owns an isolated set of memories. Retrieval ranks memories by
    how many terms they share with the query and breaks ties by recency;
    memories with no overlapping term are not returned. The interface is
    intentionally small so an embedding/FTS backend can replace the scoring
    without touching callers.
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
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    metadata TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_user
                    ON memories(user_id, created_at);
                """
            )
            connection.commit()

    def save(
        self,
        content: str,
        *,
        user_id: str = "default",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        cleaned = str(content or "").strip()
        if not cleaned:
            raise ValueError("memory content cannot be empty")
        memory_id = uuid.uuid4().hex
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO memories (id, user_id, content, metadata, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    user_id or "default",
                    cleaned,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
        return memory_id

    def list(
        self,
        *,
        user_id: str = "default",
        limit: int = 50,
    ) -> list[MemoryItem]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT id, content, metadata FROM memories
                WHERE user_id = ?
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (user_id or "default", limit),
            ).fetchall()
        return [
            MemoryItem(
                id=row["id"],
                content=row["content"],
                metadata=json.loads(row["metadata"]),
            )
            for row in rows
        ]

    def retrieve(
        self,
        query: str,
        *,
        user_id: str = "default",
        limit: int = 5,
    ) -> list[MemoryItem]:
        if limit < 1:
            return []
        query_tokens = tokenize_for_memory(query)
        if not query_tokens:
            return []
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT id, content, metadata, rowid FROM memories
                WHERE user_id = ?
                ORDER BY rowid DESC
                LIMIT 500
                """,
                (user_id or "default",),
            ).fetchall()

        scored: list[tuple[int, int, MemoryItem]] = []
        for row in rows:
            overlap = len(query_tokens & tokenize_for_memory(row["content"]))
            if overlap == 0:
                continue
            item = MemoryItem(
                id=row["id"],
                content=row["content"],
                metadata=json.loads(row["metadata"]),
            )
            scored.append((overlap, int(row["rowid"]), item))
        scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        return [entry[2] for entry in scored[:limit]]
