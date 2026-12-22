from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from app.agent.memory import MemoryItem


_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_MESSAGE_OVERHEAD_TOKENS = 4


def estimate_tokens(text: str) -> int:
    """Approximate token count without a tokenizer dependency.

    CJK characters count as one token each; every four remaining characters
    count as one token. It is deliberately simple and only used for budgeting,
    not as an exact provider tokenizer.
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _clip(text: str, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 3:
        return collapsed[:limit]
    return collapsed[: limit - 3] + "..."


def _strip_reasoning(message: dict[str, Any]) -> dict[str, Any]:
    """Return a copy without provider-specific thinking fields.

    Reasoning is persisted for debugging, but it is not sent back to the model:
    the chat-completions schema has no such field and it would waste context.
    """
    return {key: value for key, value in message.items() if key != "reasoning"}


@dataclass(frozen=True)
class ContextStats:
    message_count: int
    history_count: int
    dropped_messages: int
    summarized_turns: int
    truncated_messages: int
    memory_items: int
    token_estimate: int
    compressed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "message_count": self.message_count,
            "history_count": self.history_count,
            "dropped_messages": self.dropped_messages,
            "summarized_turns": self.summarized_turns,
            "truncated_messages": self.truncated_messages,
            "memory_items": self.memory_items,
            "token_estimate": self.token_estimate,
            "compressed": self.compressed,
        }


@dataclass(frozen=True)
class BuiltContext:
    messages: list[dict[str, Any]]
    stats: ContextStats


class ContextBuilder:
    """Build model context without mutating persisted conversation history.

    Policy, in order:
    1. History is grouped into turns starting at each user message, so an
       assistant tool-call message is never separated from its tool results.
    2. Turns are kept from newest to oldest until either ``max_messages``
       history messages or ``max_tokens`` would be exceeded. The newest turn
       is always kept, even if it alone exceeds the budget.
    3. Older turns are replaced by a compact rule-based summary (one line per
       turn) instead of being sent verbatim.
    4. Oversized tool results inside the kept turns are truncated.
    5. Retrieved memory items are inserted as a delimited system block right
       after the system prompt, never merged into the user's message.
    6. ``reasoning`` fields are stripped before the messages reach the model.
    """

    def __init__(
        self,
        max_messages: int = 20,
        max_tokens: int = 3000,
        max_tool_content_chars: int = 1200,
        summary_max_chars: int = 1200,
    ) -> None:
        if max_messages < 1:
            raise ValueError("max_messages must be greater than zero")
        if max_tokens < 1:
            raise ValueError("max_tokens must be greater than zero")
        self.max_messages = max_messages
        self.max_tokens = max_tokens
        self.max_tool_content_chars = max_tool_content_chars
        self.summary_max_chars = summary_max_chars

    @staticmethod
    def _group_turns(history: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        turns: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for message in history:
            if message.get("role") == "user":
                if current:
                    turns.append(current)
                current = [message]
            elif current:
                current.append(message)
        if current:
            turns.append(current)
        return turns

    @staticmethod
    def _message_tokens(message: dict[str, Any]) -> int:
        parts = [str(message.get("content") or "")]
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            parts.append(str(function.get("name", "")))
            parts.append(str(function.get("arguments", "")))
        return estimate_tokens("\n".join(parts)) + _MESSAGE_OVERHEAD_TOKENS

    @staticmethod
    def _format_memory_block(items: list[MemoryItem]) -> str | None:
        if not items:
            return None
        lines = [
            f"- [{item.id[:8]}] {_clip(item.content, 300)}" for item in items
        ]
        return (
            "<memory>\n"
            "Relevant long-term memories retrieved for this user:\n"
            + "\n".join(lines)
            + "\n</memory>"
        )

    def _truncate_tool_content(
        self,
        messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        truncated = 0
        result: list[dict[str, Any]] = []
        for message in messages:
            if message.get("role") == "tool":
                content = str(message.get("content") or "")
                if len(content) > self.max_tool_content_chars:
                    trimmed = dict(message)
                    trimmed["content"] = (
                        content[: self.max_tool_content_chars] + "... [truncated]"
                    )
                    result.append(trimmed)
                    truncated += 1
                    continue
            result.append(message)
        return result, truncated

    def _summarize_turns(
        self,
        turns: list[list[dict[str, Any]]],
    ) -> str | None:
        lines: list[str] = []
        for turn in turns:
            user_text = ""
            assistant_text = ""
            tool_notes: list[str] = []
            for message in turn:
                role = message.get("role")
                content = str(message.get("content") or "")
                if role == "user":
                    user_text = _clip(content, 120)
                elif role == "assistant":
                    for call in message.get("tool_calls") or []:
                        function = call.get("function", {})
                        tool_notes.append(
                            f"{function.get('name')}"
                            f"({_clip(str(function.get('arguments') or ''), 60)})"
                        )
                    if content.strip():
                        assistant_text = _clip(content, 140)
                elif role == "tool":
                    tool_notes.append(f"result: {_clip(content, 100)}")
            parts: list[str] = []
            if user_text:
                parts.append(f"User: {user_text}")
            if assistant_text:
                parts.append(f"Assistant: {assistant_text}")
            if tool_notes:
                parts.append("Tools: " + "; ".join(tool_notes))
            if parts:
                lines.append("- " + " | ".join(parts))
        if not lines:
            return None

        header = (
            "Compressed summary of earlier turns (older messages were dropped "
            "to stay within the context budget):"
        )
        budget = max(self.summary_max_chars - len(header) - 2, 0)
        kept: list[str] = []
        clipped = False
        for line in reversed(lines):
            if len(line) + 1 > budget:
                # Keep a clipped version of the most recent old turn instead
                # of dropping it entirely when the budget is very small.
                if not kept and budget > 8:
                    kept.append(line[: budget - 4] + "...")
                    clipped = True
                break
            kept.append(line)
            budget -= len(line) + 1
        kept.reverse()
        if not clipped and len(kept) < len(lines):
            kept.insert(0, "- ...")
        return header + "\n" + "\n".join(kept)

    def build(
        self,
        system_prompt: str,
        history: list[dict[str, Any]],
        memory_items: Iterable[MemoryItem] | None = None,
    ) -> BuiltContext:
        items = list(memory_items or [])
        memory_block = self._format_memory_block(items)

        cleaned_history = [_strip_reasoning(message) for message in history]
        turns = self._group_turns(cleaned_history)

        fixed_tokens = estimate_tokens(system_prompt) + _MESSAGE_OVERHEAD_TOKENS
        if memory_block:
            fixed_tokens += estimate_tokens(memory_block) + _MESSAGE_OVERHEAD_TOKENS
        history_budget = max(self.max_tokens - fixed_tokens, 0)

        selected_turns: list[list[dict[str, Any]]] = []
        selected_count = 0
        selected_tokens = 0
        older_turns: list[list[dict[str, Any]]] = []

        for index in range(len(turns) - 1, -1, -1):
            turn = turns[index]
            is_newest = index == len(turns) - 1
            turn_count = len(turn)
            turn_tokens = sum(self._message_tokens(message) for message in turn)
            fits_messages = selected_count + turn_count <= self.max_messages
            fits_tokens = selected_tokens + turn_tokens <= history_budget
            if not is_newest and (not fits_messages or not fits_tokens):
                older_turns = turns[: index + 1]
                break
            selected_turns.append(turn)
            selected_count += turn_count
            selected_tokens += turn_tokens

        selected_turns.reverse()

        summary = self._summarize_turns(older_turns) if older_turns else None
        dropped_messages = sum(len(turn) for turn in older_turns)

        selected_messages = [
            message for turn in selected_turns for message in turn
        ]
        selected_messages, truncated = self._truncate_tool_content(
            selected_messages
        )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt}
        ]
        if memory_block:
            messages.append({"role": "system", "content": memory_block})
        if summary:
            messages.append({"role": "system", "content": summary})
        messages.extend(selected_messages)

        token_estimate = sum(
            self._message_tokens(message) for message in messages
        )
        stats = ContextStats(
            message_count=len(messages),
            history_count=len(selected_messages),
            dropped_messages=dropped_messages,
            summarized_turns=len(older_turns),
            truncated_messages=truncated,
            memory_items=len(items),
            token_estimate=token_estimate,
            compressed=bool(older_turns) or truncated > 0,
        )
        return BuiltContext(messages=messages, stats=stats)
