from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class MemoryItem:
    id: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


class MemoryStore(Protocol):
    """Long-term memory contract; independent from session message storage."""

    def retrieve(self, query: str, limit: int = 5) -> list[MemoryItem]:
        ...

    def save(
        self,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        ...


class EmptyMemoryStore:
    """Placeholder implementation used until a retrieval backend is selected."""

    def retrieve(self, query: str, limit: int = 5) -> list[MemoryItem]:
        return []

    def save(
        self,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        raise NotImplementedError("Persistent memory storage is not implemented yet.")
