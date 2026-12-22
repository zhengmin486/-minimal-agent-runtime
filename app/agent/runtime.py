from __future__ import annotations

import json
from typing import Any

from app.agent.context import ContextBuilder
from app.agent.models import AssistantTurn
from app.agent.session_store import SQLiteSessionStore
from app.llm.base import LLMClient
from app.observability.trace import NullTrace, TraceSink
from app.tools.registry import ToolExecutionError, ToolRegistry


class MaxToolRoundsExceeded(RuntimeError):
    pass


class AgentRuntime:
    def __init__(
        self,
        llm: LLMClient,
        sessions: SQLiteSessionStore,
        tools: ToolRegistry,
        context_builder: ContextBuilder | None = None,
        trace: TraceSink | None = None,
        max_tool_rounds: int = 5,
        system_prompt: str = (
            "You are a helpful assistant. Use available tools when useful, "
            "and provide a concise final answer."
        ),
    ) -> None:
        if max_tool_rounds < 0:
            raise ValueError("max_tool_rounds cannot be negative")
        self.llm = llm
        self.sessions = sessions
        self.tools = tools
        self.context_builder = context_builder or ContextBuilder()
        self.trace = trace or NullTrace()
        self.max_tool_rounds = max_tool_rounds
        self.system_prompt = system_prompt

    @staticmethod
    def _tool_result_content(result: Any) -> str:
        return json.dumps(result, ensure_ascii=False, default=str)

    def run(self, session_id: str, user_text: str) -> str:
        self.sessions.append_message(
            session_id,
            {"role": "user", "content": user_text},
        )
        history = self.sessions.get_messages(session_id)
        messages = self.context_builder.build(self.system_prompt, history)
        self.trace.emit("agent.started", session_id=session_id)

        for round_index in range(self.max_tool_rounds + 1):
            turn: AssistantTurn = self.llm.complete(
                messages=messages,
                tools=self.tools.schemas(),
            )

            if not turn.tool_calls:
                final_text = turn.content or ""
                final_message = {"role": "assistant", "content": final_text}
                self.sessions.append_message(session_id, final_message)
                self.trace.emit(
                    "agent.completed",
                    session_id=session_id,
                    tool_rounds=round_index,
                )
                return final_text

            if round_index >= self.max_tool_rounds:
                self.trace.emit(
                    "agent.max_tool_rounds",
                    session_id=session_id,
                    max_tool_rounds=self.max_tool_rounds,
                )
                raise MaxToolRoundsExceeded(
                    f"Agent exceeded {self.max_tool_rounds} tool-call rounds"
                )

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": turn.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(
                                call.arguments,
                                ensure_ascii=False,
                            ),
                        },
                    }
                    for call in turn.tool_calls
                ],
            }
            self.sessions.append_message(session_id, assistant_message)
            messages.append(assistant_message)

            for call in turn.tool_calls:
                self.trace.emit(
                    "tool.started",
                    session_id=session_id,
                    tool_name=call.name,
                    tool_call_id=call.id,
                )
                try:
                    result = self.tools.execute(call.name, call.arguments)
                    self.trace.emit(
                        "tool.completed",
                        session_id=session_id,
                        tool_name=call.name,
                        tool_call_id=call.id,
                    )
                except ToolExecutionError as exc:
                    result = {"error": str(exc)}
                    self.trace.emit(
                        "tool.failed",
                        session_id=session_id,
                        tool_name=call.name,
                        tool_call_id=call.id,
                        error=str(exc),
                    )

                tool_message = {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": self._tool_result_content(result),
                }
                self.sessions.append_message(session_id, tool_message)
                messages.append(tool_message)

        raise MaxToolRoundsExceeded("Agent stopped after reaching its tool limit")
