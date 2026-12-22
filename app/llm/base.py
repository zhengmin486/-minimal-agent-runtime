from __future__ import annotations

from typing import Any, Protocol

from app.agent.models import AssistantTurn


class LLMClient(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AssistantTurn:
        """Return one normalized assistant turn."""
