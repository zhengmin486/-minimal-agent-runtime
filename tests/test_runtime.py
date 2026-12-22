from __future__ import annotations

import pytest

from app.agent.memory import SQLiteMemoryStore
from app.agent.models import AssistantTurn, ToolCall
from app.agent.runtime import AgentRuntime
from app.agent.session_store import SQLiteSessionStore, SessionNotFoundError
from app.llm.base import LLMRequestError
from app.observability.trace import SQLiteTraceStore
from app.tools.builtin import create_default_registry
from helpers import ScriptedLLM


def build_runtime(tmp_path, llm, **kwargs):
    sessions = SQLiteSessionStore(str(tmp_path / "agent.db"))
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(),
        **kwargs,
    )
    return sessions, runtime


def test_plain_text_answer_does_not_call_tools(tmp_path):
    llm = ScriptedLLM([AssistantTurn(content="hello there")])
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "hi")

    assert result.reply == "hello there"
    assert result.stop_reason == "completed"
    assert result.tool_rounds == 0
    assert result.trace_id
    assert llm.calls[0]["tools"]  # tool schemas were offered to the model
    messages = sessions.get_messages(session["id"])
    assert [message["role"] for message in messages] == ["user", "assistant"]


def test_single_tool_call_round(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "20 + 22"},
                    )
                ]
            ),
            AssistantTurn(content="The result is 42."),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "What is 20 + 22?")

    assert result.reply == "The result is 42."
    assert result.tool_rounds == 1
    assert len(llm.calls) == 2
    messages = sessions.get_messages(session["id"])
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert '"result": 42' in messages[2]["content"]


def test_multiple_tool_rounds(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "2 * 3"},
                    )
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-2",
                        name="todo",
                        arguments={"action": "add", "item": "buy milk"},
                    )
                ]
            ),
            AssistantTurn(content="Done: 6, and the todo was added."),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "compute and remember")

    assert result.tool_rounds == 2
    assert result.stop_reason == "completed"
    messages = sessions.get_messages(session["id"])
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]
    assert '"items": ["buy milk"]' in messages[4]["content"]


def test_parallel_tool_calls_in_one_round(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    ),
                    ToolCall(
                        id="call-2",
                        name="search",
                        arguments={"query": "session"},
                    ),
                ]
            ),
            AssistantTurn(content="both done"),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "do both")

    assert result.tool_rounds == 1
    tool_messages = [
        message
        for message in sessions.get_messages(session["id"])
        if message["role"] == "tool"
    ]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "call-1",
        "call-2",
    ]
    assert '"result": 2' in tool_messages[0]["content"]
    assert "Session Store" in tool_messages[1]["content"]


def test_tool_errors_become_tool_results_and_loop_continues(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(id="call-1", name="no_such_tool", arguments={})
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-2",
                        name="calculator",
                        arguments={"expression": "1 +"},
                    )
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-3",
                        name="calculator",
                        arguments={"expression": "1 / 0"},
                    )
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-4",
                        name="calculator",
                        arguments={"expression": "1 + 1", "extra": 1},
                    )
                ]
            ),
            AssistantTurn(content="sorry, tools failed"),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "break things")

    assert result.reply == "sorry, tools failed"
    assert result.tool_rounds == 4
    tool_messages = [
        message
        for message in sessions.get_messages(session["id"])
        if message["role"] == "tool"
    ]
    assert "Unknown tool" in tool_messages[0]["content"]
    assert "error" in tool_messages[1]["content"]
    assert "ZeroDivisionError" in tool_messages[2]["content"]
    assert "Unknown argument" in tool_messages[3]["content"]


def test_malformed_tool_arguments_are_reported_to_model(tmp_path):
    raw = '{"expression": '
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={},
                        argument_error="Invalid JSON arguments: Expecting value",
                        raw_arguments=raw,
                    )
                ]
            ),
            AssistantTurn(content="fixed"),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "calc")

    assert result.reply == "fixed"
    messages = sessions.get_messages(session["id"])
    tool_message = [m for m in messages if m["role"] == "tool"][0]
    assert "Invalid JSON arguments" in tool_message["content"]
    # the raw (broken) argument string is preserved on the stored message
    assistant_call = [m for m in messages if m["role"] == "assistant"][0]
    assert assistant_call["tool_calls"][0]["function"]["arguments"] == raw


def test_max_tool_rounds_stops_gracefully(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    )
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-2",
                        name="calculator",
                        arguments={"expression": "2 + 2"},
                    )
                ]
            ),
            AssistantTurn(content="wrap up answer"),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm, max_tool_rounds=1)
    session = sessions.create_session()

    result = runtime.run(session["id"], "keep calculating")

    assert result.stop_reason == "max_tool_rounds"
    assert result.tool_rounds == 1
    assert result.reply == "wrap up answer"
    assert len(llm.calls) == 3
    assert llm.calls[-1]["tools"] == []  # wrap-up call offers no tools
    messages = sessions.get_messages(session["id"])
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


def test_max_tool_rounds_falls_back_when_wrap_up_fails(tmp_path):
    class FailingWrapUpLLM(ScriptedLLM):
        def complete(self, messages, tools):
            if not tools:
                self.calls.append({"messages": list(messages), "tools": []})
                raise LLMRequestError("provider down")
            return super().complete(messages, tools)

    llm = FailingWrapUpLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    )
                ]
            ),
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-2",
                        name="calculator",
                        arguments={"expression": "2 + 2"},
                    )
                ]
            ),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm, max_tool_rounds=1)
    session = sessions.create_session()

    result = runtime.run(session["id"], "keep calculating")

    assert result.stop_reason == "max_tool_rounds"
    assert "stopped after reaching the limit of 1 tool-call rounds" in result.reply
    assert sessions.get_messages(session["id"])[-1]["role"] == "assistant"


def test_llm_failure_rolls_back_the_whole_turn(tmp_path):
    llm = ScriptedLLM(error=LLMRequestError("provider down"))
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    with pytest.raises(LLMRequestError):
        runtime.run(session["id"], "hello")

    assert sessions.get_messages(session["id"]) == []


def test_llm_failure_after_tool_round_rolls_back_everything(tmp_path):
    class FailOnSecondCallLLM(ScriptedLLM):
        def complete(self, messages, tools):
            if len(self.calls) == 1:
                self.calls.append({"messages": list(messages), "tools": list(tools)})
                raise LLMRequestError("boom")
            return super().complete(messages, tools)

    llm = FailOnSecondCallLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    )
                ]
            )
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    with pytest.raises(LLMRequestError):
        runtime.run(session["id"], "hello")

    assert sessions.get_messages(session["id"]) == []


def test_unknown_session_raises_before_calling_the_model(tmp_path):
    llm = ScriptedLLM([])
    sessions, runtime = build_runtime(tmp_path, llm)

    with pytest.raises(SessionNotFoundError):
        runtime.run("missing", "hi")

    assert llm.calls == []


def test_reasoning_is_stored_but_not_sent_back(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(content="first answer", reasoning="internal thinking"),
            AssistantTurn(content="second answer"),
        ]
    )
    sessions, runtime = build_runtime(tmp_path, llm)
    session = sessions.create_session()

    runtime.run(session["id"], "first question")
    runtime.run(session["id"], "follow up")

    stored = sessions.get_messages(session["id"])
    assert stored[1]["reasoning"] == "internal thinking"
    second_call_messages = llm.calls[1]["messages"]
    assert all("reasoning" not in message for message in second_call_messages)


def test_memory_is_recalled_and_injected_as_system_block(tmp_path):
    database = str(tmp_path / "agent.db")
    sessions = SQLiteSessionStore(database)
    memory = SQLiteMemoryStore(database)
    memory.save("The user prefers tea over coffee.", user_id="alice")
    llm = ScriptedLLM([AssistantTurn(content="You prefer tea.")])
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(database, memory),
        memory=memory,
    )
    session = sessions.create_session(user_id="alice")

    result = runtime.run(session["id"], "What tea does the user prefer?")

    assert result.reply == "You prefer tea."
    sent = llm.calls[0]["messages"]
    assert sent[0]["role"] == "system"
    assert sent[1]["role"] == "system"
    assert "<memory>" in sent[1]["content"]
    assert "prefers tea" in sent[1]["content"]
    # the user's message stays untouched
    assert sent[2] == {
        "role": "user",
        "content": "What tea does the user prefer?",
    }


def test_remember_tool_saves_memory_used_in_later_turn(tmp_path):
    database = str(tmp_path / "agent.db")
    sessions = SQLiteSessionStore(database)
    memory = SQLiteMemoryStore(database)
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="remember",
                        arguments={"content": "User's favorite color is blue"},
                    )
                ]
            ),
            AssistantTurn(content="Noted."),
            AssistantTurn(content="Blue."),
        ]
    )
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(database, memory),
        memory=memory,
    )
    session = sessions.create_session(user_id="bob")

    runtime.run(session["id"], "Please remember my favorite color is blue")
    result = runtime.run(session["id"], "What is my favorite color?")

    assert result.reply == "Blue."
    assert [item.content for item in memory.list(user_id="bob")] == [
        "User's favorite color is blue"
    ]
    second_turn_messages = llm.calls[2]["messages"]
    assert any(
        "<memory>" in message["content"]
        and "favorite color is blue" in message["content"]
        for message in second_turn_messages
        if message["role"] == "system"
    )


def test_runtime_writes_trace_events(tmp_path):
    database = str(tmp_path / "agent.db")
    sessions = SQLiteSessionStore(database)
    trace_store = SQLiteTraceStore(database)
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    )
                ]
            ),
            AssistantTurn(content="2"),
        ]
    )
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(),
        trace=trace_store,
    )
    session = sessions.create_session()

    result = runtime.run(session["id"], "1+1")

    events = trace_store.list_events(
        session_id=session["id"],
        trace_id=result.trace_id,
    )
    assert [event["event"] for event in events] == [
        "agent.started",
        "memory.retrieved",
        "context.built",
        "llm.requested",
        "llm.completed",
        "tool.started",
        "tool.completed",
        "llm.requested",
        "llm.completed",
        "agent.completed",
    ]
    assert events[-1]["payload"]["stop_reason"] == "completed"


def test_llm_failure_is_traced(tmp_path):
    database = str(tmp_path / "agent.db")
    sessions = SQLiteSessionStore(database)
    trace_store = SQLiteTraceStore(database)
    runtime = AgentRuntime(
        llm=ScriptedLLM(error=LLMRequestError("provider down")),
        sessions=sessions,
        tools=create_default_registry(),
        trace=trace_store,
    )
    session = sessions.create_session()

    with pytest.raises(LLMRequestError):
        runtime.run(session["id"], "hello")

    names = [
        event["event"]
        for event in trace_store.list_events(session_id=session["id"])
    ]
    assert "llm.failed" in names
    assert names[-1] == "agent.failed"
