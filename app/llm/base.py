from __future__ import annotations

from typing import Any, Protocol

from app.agent.models import AssistantTurn


class LLMConfigurationError(RuntimeError):
    pass


class LLMRequestError(RuntimeError):
    """Raised when the provider call fails or returns an unusable payload."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMClient(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AssistantTurn:
        """Return one normalized assistant turn."""
