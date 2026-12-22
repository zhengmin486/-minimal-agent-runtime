from __future__ import annotations

from typing import Any

from app.agent.models import AssistantTurn


class ScriptedLLM:
    """Deterministic fake model: returns scripted turns and records each call."""

    def __init__(
        self,
        turns: list[AssistantTurn] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.turns = list(turns or [])
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages, tools):
        self.calls.append({"messages": list(messages), "tools": list(tools)})
        if self.error is not None:
            raise self.error
        if not self.turns:
            raise AssertionError("ScriptedLLM ran out of scripted turns")
        return self.turns.pop(0)
