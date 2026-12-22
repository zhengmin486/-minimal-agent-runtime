from __future__ import annotations

import json
import time
import uuid
from typing import Any

from app.agent.approvals import (
    ApprovalNotFoundError,
    ApprovalRecord,
    ApprovalStateError,
    ApprovalStore,
    fingerprint_action,
)
from app.agent.context import ContextBuilder
from app.agent.memory import MemoryStore
from app.agent.models import AssistantTurn, RunResult, ToolCall
from app.agent.session_store import SQLiteSessionStore, SessionNotFoundError
from app.llm.base import LLMClient, LLMRequestError
from app.observability.trace import NullTrace, TraceSink
from app.tools.registry import ToolContext, ToolError, ToolRegistry


class MaxToolRoundsExceeded(RuntimeError):
    """Legacy exception type kept for import compatibility.

    The runtime now stops gracefully at the tool-round limit and reports
    ``stop_reason="max_tool_rounds"`` instead of raising.
    """


class PendingApprovalError(RuntimeError):
    """Raised when a new message is sent to a session paused for approval."""


class NoPendingApprovalError(RuntimeError):
    """Raised when resume is called on a session with nothing pending."""


def _serialize_call(call: ToolCall) -> dict[str, Any]:
    return {
        "id": call.id,
        "name": call.name,
        "arguments": call.arguments,
        "argument_error": call.argument_error,
        "raw_arguments": call.raw_arguments,
    }


def _deserialize_call(data: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=str(data["id"]),
        name=str(data["name"]),
        arguments=dict(data.get("arguments") or {}),
        argument_error=data.get("argument_error"),
        raw_arguments=data.get("raw_arguments"),
    )


class AgentRuntime:
    def __init__(
        self,
        llm: LLMClient,
        sessions: SQLiteSessionStore,
        tools: ToolRegistry,
        context_builder: ContextBuilder | None = None,
        trace: TraceSink | None = None,
        memory: MemoryStore | None = None,
        memory_top_k: int = 3,
        max_tool_rounds: int = 5,
        approvals: ApprovalStore | None = None,
        approval_ttl_seconds: int = 600,
        system_prompt: str = (
            "You are a helpful assistant. Use available tools when useful, "
            "and provide a concise final answer."
        ),
    ) -> None:
        if max_tool_rounds < 0:
            raise ValueError("max_tool_rounds cannot be negative")
        if memory_top_k < 1:
            raise ValueError("memory_top_k must be greater than zero")
        if approval_ttl_seconds < 1:
            raise ValueError("approval_ttl_seconds must be greater than zero")
        approval_tools = tools.approval_required_tools()
        if approvals is None and approval_tools:
            raise ValueError(
                "An approval store is required for approval-gated tools: "
                + ", ".join(approval_tools)
            )
        self.llm = llm
        self.sessions = sessions
        self.tools = tools
        self.context_builder = context_builder or ContextBuilder()
        self.trace = trace or NullTrace()
        self.memory = memory
        self.memory_top_k = memory_top_k
        self.max_tool_rounds = max_tool_rounds
        self.approvals = approvals
        self.approval_ttl_seconds = approval_ttl_seconds
        self.system_prompt = system_prompt

    @staticmethod
    def _tool_result_content(result: Any) -> str:
        return json.dumps(result, ensure_ascii=False, default=str)

    @staticmethod
    def _tool_message(call: ToolCall, result: Any) -> dict[str, Any]:
        return {
            "role": "tool",
            "tool_call_id": call.id,
            "name": call.name,
            "content": AgentRuntime._tool_result_content(result),
        }

    @staticmethod
    def _assistant_message(turn: AssistantTurn) -> dict[str, Any]:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": turn.content,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": (
                            call.raw_arguments
                            if call.raw_arguments is not None
                            else json.dumps(call.arguments, ensure_ascii=False)
                        ),
                    },
                }
                for call in turn.tool_calls
            ],
        }
        if turn.reasoning:
            message["reasoning"] = turn.reasoning
        return message

    def run(self, session_id: str, user_text: str) -> RunResult:
        session = self.sessions.get_session(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        if session.get("pending_state"):
            raise PendingApprovalError(
                f"Session {session_id} is waiting for an approval; "
                "decide it and resume the session first"
            )

        trace_id = uuid.uuid4().hex
        user_id = session.get("user_id") or "default"
        tool_context = ToolContext(
            session_id=session_id,
            user_id=user_id,
            memory=self.memory,
        )
        self.trace.emit(
            "agent.started",
            trace_id=trace_id,
            session_id=session_id,
            user_id=user_id,
            user_chars=len(user_text),
        )

        first_message_id = self.sessions.append_message(
            session_id,
            {"role": "user", "content": user_text},
        )
        try:
            return self._run_loop(
                session_id,
                user_text,
                user_id,
                tool_context,
                trace_id,
            )
        except Exception as exc:
            # A failed turn is rolled back as a whole: no orphaned user
            # message or half-finished tool exchange is left in the session.
            try:
                self.sessions.delete_messages_from(session_id, first_message_id)
                self.sessions.set_pending_state(session_id, None)
            except Exception:
                pass
            self.trace.emit(
                "agent.failed",
                trace_id=trace_id,
                session_id=session_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise

    def resume(self, session_id: str) -> RunResult:
        """Continue a turn that was paused for an approval-gated tool call."""
        session = self.sessions.get_session(session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        pending = session.get("pending_state")
        if not pending or not pending.get("remaining_calls"):
            raise NoPendingApprovalError(session_id)

        trace_id = str(pending["trace_id"])
        user_id = session.get("user_id") or "default"
        tool_context = ToolContext(
            session_id=session_id,
            user_id=user_id,
            memory=self.memory,
        )
        calls = [_deserialize_call(item) for item in pending["remaining_calls"]]
        approval_id = str(pending.get("approval_id") or "")
        round_index = int(pending["round_index"])
        tool_rounds = int(pending["tool_rounds"])
        user_text = str(pending["user_text"])

        self.trace.emit(
            "agent.resumed",
            trace_id=trace_id,
            session_id=session_id,
            approval_id=approval_id,
            remaining_calls=len(calls),
        )

        first = calls[0]
        approval = (
            self.approvals.get(approval_id)
            if (self.approvals is not None and approval_id)
            else None
        )
        if approval is None:
            raise ApprovalNotFoundError(approval_id)
        self._verify_approval_matches(approval, first)

        if approval.status == "pending":
            raise ApprovalStateError(
                "Approval is still pending; decide it before resuming"
            )
        if approval.status == "consumed":
            raise ApprovalStateError("Approval was already consumed")

        if approval.status == "rejected":
            self.trace.emit(
                "tool.rejected",
                trace_id=trace_id,
                session_id=session_id,
                tool_name=first.name,
                tool_call_id=first.id,
                approver=approval.decided_by,
            )
            tool_message = self._tool_message(
                first,
                {
                    "error": (
                        "Tool call rejected by approver: "
                        f"{approval.decided_by or 'user'}"
                    )
                },
            )
            self.sessions.append_message(session_id, tool_message)
        else:
            # CAS: an approved approval can be consumed exactly once, so two
            # concurrent resumes cannot both execute the tool.
            self.approvals.consume(approval.id)  # type: ignore[union-attr]
            self.trace.emit(
                "approval.consumed",
                trace_id=trace_id,
                session_id=session_id,
                approval_id=approval.id,
                tool_name=first.name,
                tool_call_id=first.id,
            )
            tool_message = self._execute_tool_call(
                session_id,
                first,
                tool_context,
                trace_id,
                round_index,
            )
            self.sessions.append_message(session_id, tool_message)

        outcome = self._execute_calls_or_suspend(
            session_id=session_id,
            calls=calls[1:],
            messages=None,
            tool_context=tool_context,
            trace_id=trace_id,
            round_index=round_index,
            tool_rounds=tool_rounds,
            user_text=user_text,
        )
        if outcome is not None:
            return outcome

        self.sessions.set_pending_state(session_id, None)
        return self._run_loop(
            session_id=session_id,
            user_text=user_text,
            user_id=user_id,
            tool_context=tool_context,
            trace_id=trace_id,
            start_round=round_index + 1,
            initial_tool_rounds=tool_rounds,
        )

    @staticmethod
    def _verify_approval_matches(
        approval: ApprovalRecord,
        call: ToolCall,
    ) -> None:
        expected = fingerprint_action(call.name, call.arguments)
        if (
            approval.tool_name != call.name
            or approval.tool_call_id != call.id
            or approval.arguments_fingerprint != expected
        ):
            raise ApprovalStateError(
                "Approval does not match the pending tool call "
                "(fingerprint mismatch)"
            )

    def _execute_calls_or_suspend(
        self,
        *,
        session_id: str,
        calls: list[ToolCall],
        messages: list[dict[str, Any]] | None,
        tool_context: ToolContext,
        trace_id: str,
        round_index: int,
        tool_rounds: int,
        user_text: str,
    ) -> RunResult | None:
        """Execute calls in order; pause at the first approval-gated one.

        Low-risk calls before the gated one are executed and persisted right
        away. The gated call and everything after it stay in ``pending_state``
        until the approval is decided and ``resume`` continues the turn.
        """
        for index, call in enumerate(calls):
            if call.argument_error is None and self.tools.requires_approval(
                call.name
            ):
                if self.approvals is None:
                    raise RuntimeError("Approval store is not configured")
                approval = self.approvals.create(
                    session_id=session_id,
                    trace_id=trace_id,
                    tool_call_id=call.id,
                    tool_name=call.name,
                    arguments=call.arguments,
                    ttl_seconds=self.approval_ttl_seconds,
                )
                self.trace.emit(
                    "approval.requested",
                    trace_id=trace_id,
                    session_id=session_id,
                    approval_id=approval.id,
                    tool_name=call.name,
                    tool_call_id=call.id,
                    expires_at=approval.expires_at,
                )
                self.sessions.set_pending_state(
                    session_id,
                    {
                        "trace_id": trace_id,
                        "round_index": round_index,
                        "tool_rounds": tool_rounds,
                        "user_text": user_text,
                        "approval_id": approval.id,
                        "remaining_calls": [
                            _serialize_call(item) for item in calls[index:]
                        ],
                    },
                )
                return RunResult(
                    reply="",
                    stop_reason="waiting_approval",
                    tool_rounds=tool_rounds,
                    trace_id=trace_id,
                    approval_id=approval.id,
                )

            tool_message = self._execute_tool_call(
                session_id,
                call,
                tool_context,
                trace_id,
                round_index,
            )
            self.sessions.append_message(session_id, tool_message)
            if messages is not None:
                messages.append(tool_message)
        return None

    def _run_loop(
        self,
        session_id: str,
        user_text: str,
        user_id: str,
        tool_context: ToolContext,
        trace_id: str,
        *,
        start_round: int = 0,
        initial_tool_rounds: int = 0,
    ) -> RunResult:
        memory_items = []
        if self.memory is not None:
            memory_items = self.memory.retrieve(
                user_text,
                user_id=user_id,
                limit=self.memory_top_k,
            )
        self.trace.emit(
            "memory.retrieved",
            trace_id=trace_id,
            session_id=session_id,
            count=len(memory_items),
            memory_ids=[item.id for item in memory_items],
        )

        history = self.sessions.get_messages(session_id)
        built = self.context_builder.build(
            self.system_prompt,
            history,
            memory_items=memory_items,
        )
        self.trace.emit(
            "context.built",
            trace_id=trace_id,
            session_id=session_id,
            **built.stats.as_dict(),
        )
        messages = built.messages

        tool_rounds = initial_tool_rounds
        for round_index in range(start_round, self.max_tool_rounds + 1):
            self.trace.emit(
                "llm.requested",
                trace_id=trace_id,
                session_id=session_id,
                round=round_index,
                message_count=len(messages),
            )
            try:
                turn = self.llm.complete(
                    messages=messages,
                    tools=self.tools.schemas(),
                )
            except LLMRequestError as exc:
                self.trace.emit(
                    "llm.failed",
                    trace_id=trace_id,
                    session_id=session_id,
                    round=round_index,
                    error=str(exc),
                )
                raise
            self.trace.emit(
                "llm.completed",
                trace_id=trace_id,
                session_id=session_id,
                round=round_index,
                has_tool_calls=bool(turn.tool_calls),
                tool_names=[call.name for call in turn.tool_calls],
                content_chars=len(turn.content or ""),
                reasoning_chars=len(turn.reasoning or ""),
            )

            if not turn.tool_calls:
                return self._finish(
                    session_id,
                    content=turn.content or "",
                    reasoning=turn.reasoning,
                    trace_id=trace_id,
                    tool_rounds=tool_rounds,
                    stop_reason="completed",
                )

            if round_index >= self.max_tool_rounds:
                self.trace.emit(
                    "agent.max_tool_rounds",
                    trace_id=trace_id,
                    session_id=session_id,
                    max_tool_rounds=self.max_tool_rounds,
                )
                return self._stop_at_limit(
                    session_id,
                    messages,
                    trace_id,
                    tool_rounds,
                )

            assistant_message = self._assistant_message(turn)
            self.sessions.append_message(session_id, assistant_message)
            messages.append(assistant_message)
            tool_rounds += 1

            outcome = self._execute_calls_or_suspend(
                session_id=session_id,
                calls=turn.tool_calls,
                messages=messages,
                tool_context=tool_context,
                trace_id=trace_id,
                round_index=round_index,
                tool_rounds=tool_rounds,
                user_text=user_text,
            )
            if outcome is not None:
                return outcome

        raise AssertionError("unreachable: loop always returns")

    def _execute_tool_call(
        self,
        session_id: str,
        call: ToolCall,
        tool_context: ToolContext,
        trace_id: str,
        round_index: int,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        self.trace.emit(
            "tool.started",
            trace_id=trace_id,
            session_id=session_id,
            round=round_index,
            tool_name=call.name,
            tool_call_id=call.id,
        )

        error: str | None = None
        error_type: str | None = None
        if call.argument_error:
            result: Any = {"error": call.argument_error}
            error = call.argument_error
            error_type = "invalid_arguments"
        else:
            try:
                result = self.tools.execute(
                    call.name,
                    call.arguments,
                    context=tool_context,
                )
            except ToolError as exc:
                result = {"error": str(exc)}
                error = str(exc)
                error_type = type(exc).__name__

        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        if error is None:
            self.trace.emit(
                "tool.completed",
                trace_id=trace_id,
                session_id=session_id,
                round=round_index,
                tool_name=call.name,
                tool_call_id=call.id,
                duration_ms=duration_ms,
            )
        else:
            self.trace.emit(
                "tool.failed",
                trace_id=trace_id,
                session_id=session_id,
                round=round_index,
                tool_name=call.name,
                tool_call_id=call.id,
                duration_ms=duration_ms,
                error=error,
                error_type=error_type,
            )

        return self._tool_message(call, result)

    def _finish(
        self,
        session_id: str,
        content: str,
        reasoning: str | None,
        trace_id: str,
        tool_rounds: int,
        stop_reason: str,
    ) -> RunResult:
        final_message: dict[str, Any] = {"role": "assistant", "content": content}
        if reasoning:
            final_message["reasoning"] = reasoning
        self.sessions.append_message(session_id, final_message)
        self.trace.emit(
            "agent.completed",
            trace_id=trace_id,
            session_id=session_id,
            stop_reason=stop_reason,
            tool_rounds=tool_rounds,
        )
        return RunResult(
            reply=content,
            stop_reason=stop_reason,
            tool_rounds=tool_rounds,
            trace_id=trace_id,
        )

    def _stop_at_limit(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        trace_id: str,
        tool_rounds: int,
    ) -> RunResult:
        # Ask the model for a final answer without offering tools. The wrap-up
        # instruction is transient: it is sent to the model but never stored.
        wrap_up_messages = [
            *messages,
            {
                "role": "system",
                "content": (
                    "The tool-call round limit has been reached. Do not request "
                    "more tools. Answer the user using the information already "
                    "gathered, and say briefly if anything is still missing."
                ),
            },
        ]
        content = ""
        try:
            turn = self.llm.complete(messages=wrap_up_messages, tools=[])
            content = (turn.content or "").strip()
        except LLMRequestError as exc:
            self.trace.emit(
                "llm.failed",
                trace_id=trace_id,
                session_id=session_id,
                round=self.max_tool_rounds,
                error=str(exc),
            )
        if not content:
            content = (
                f"I stopped after reaching the limit of {self.max_tool_rounds} "
                "tool-call rounds. Please refine the request or continue manually."
            )
        return self._finish(
            session_id,
            content=content,
            reasoning=None,
            trace_id=trace_id,
            tool_rounds=tool_rounds,
            stop_reason="max_tool_rounds",
        )
