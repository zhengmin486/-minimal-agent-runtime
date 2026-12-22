from __future__ import annotations

from typing import Any


class ContextBuilder:
    """Build model context without changing persisted conversation history.

    History is grouped by user turn so an assistant tool-call message is not
    separated from its corresponding tool result when older turns are pruned.
    The newest turn is retained even when it alone exceeds the limit.
    """

    def __init__(self, max_messages: int = 20) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be greater than zero")
        self.max_messages = max_messages

    def build(
        self,
        system_prompt: str,
        history: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        groups: list[list[dict[str, Any]]] = []
        current_group: list[dict[str, Any]] = []

        for message in history:
            if message.get("role") == "user":
                if current_group:
                    groups.append(current_group)
                current_group = [message]
            elif current_group:
                current_group.append(message)

        if current_group:
            groups.append(current_group)

        selected_groups: list[list[dict[str, Any]]] = []
        selected_count = 0
        for group in reversed(groups):
            if selected_groups and selected_count + len(group) > self.max_messages:
                break
            selected_groups.append(group)
            selected_count += len(group)

        selected_history = [
            message
            for group in reversed(selected_groups)
            for message in group
        ]
        return [
            {"role": "system", "content": system_prompt},
            *selected_history,
        ]
