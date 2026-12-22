from __future__ import annotations

import pytest

from app.agent.approvals import ApprovalStateError, ApprovalStore
from app.agent.models import AssistantTurn, ToolCall
from app.agent.runtime import (
    AgentRuntime,
    NoPendingApprovalError,
    PendingApprovalError,
)
from app.agent.session_store import SQLiteSessionStore
from app.observability.trace import SQLiteTraceStore
from app.tools.builtin import create_default_registry
from helpers import ScriptedLLM


def build_approval_runtime(tmp_path, llm, **kwargs):
    database = str(tmp_path / "agent.db")
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    sessions = SQLiteSessionStore(database)
    approvals = ApprovalStore(database)
    trace_store = SQLiteTraceStore(database)
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(
            database_path=database,
            workspace_root=str(workspace),
        ),
        trace=trace_store,
        approvals=approvals,
        **kwargs,
    )
    return sessions, approvals, trace_store, runtime, workspace


def write_call(call_id="call-1", path="notes.txt", content="hello"):
    return ToolCall(
        id=call_id,
        name="fs_write",
        arguments={"path": path, "content": content},
    )


def test_approval_store_is_required_for_gated_tools(tmp_path):
    sessions = SQLiteSessionStore(str(tmp_path / "a.db"))

    with pytest.raises(ValueError, match="approval store"):
        AgentRuntime(
            llm=ScriptedLLM([]),
            sessions=sessions,
            tools=create_default_registry(workspace_root=str(tmp_path / "ws")),
        )


def test_run_pauses_for_approval_then_resume_executes(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(tool_calls=[write_call()]),
            AssistantTurn(content="File written."),
        ]
    )
    sessions, approvals, trace_store, runtime, workspace = build_approval_runtime(
        tmp_path, llm
    )
    session = sessions.create_session()

    paused = runtime.run(session["id"], "write a note")

    assert paused.stop_reason == "waiting_approval"
    assert paused.approval_id
    assert paused.reply == ""
    assert not (workspace / "notes.txt").exists()
    pending = sessions.get_session(session["id"])["pending_state"]
    assert pending["approval_id"] == paused.approval_id
    assert pending["remaining_calls"][0]["name"] == "fs_write"
    assert len(llm.calls) == 1
    assert approvals.get(paused.approval_id).status == "pending"

    approvals.decide(paused.approval_id, approved=True, approver="alice")
    resumed = runtime.resume(session["id"])

    assert resumed.stop_reason == "completed"
    assert resumed.reply == "File written."
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "hello"
    assert approvals.get(paused.approval_id).status == "consumed"
    assert sessions.get_session(session["id"])["pending_state"] is None
    roles = [m["role"] for m in sessions.get_messages(session["id"])]
    assert roles == ["user", "assistant", "tool", "assistant"]
    events = [e["event"] for e in trace_store.list_events(session_id=session["id"])]
    assert "approval.requested" in events
    assert "agent.resumed" in events
    assert "approval.consumed" in events
    assert events[-1] == "agent.completed"
    assert len(llm.calls) == 2


def test_rejected_approval_turns_into_tool_error_and_continues(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(tool_calls=[write_call()]),
            AssistantTurn(content="Understood, I will not write the file."),
        ]
    )
    sessions, approvals, trace_store, runtime, workspace = build_approval_runtime(
        tmp_path, llm
    )
    session = sessions.create_session()

    paused = runtime.run(session["id"], "write a note")
    approvals.decide(paused.approval_id, approved=False, approver="alice")
    resumed = runtime.resume(session["id"])

    assert resumed.stop_reason == "completed"
    assert not (workspace / "notes.txt").exists()
    assert approvals.get(paused.approval_id).status == "rejected"
    tool_message = [
        m for m in sessions.get_messages(session["id"]) if m["role"] == "tool"
    ][0]
    assert "rejected by approver" in tool_message["content"]
    events = [e["event"] for e in trace_store.list_events(session_id=session["id"])]
    assert "tool.rejected" in events


def test_resume_requires_a_decision(tmp_path):
    llm = ScriptedLLM([AssistantTurn(tool_calls=[write_call()])])
    sessions, approvals, _, runtime, _ = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()
    runtime.run(session["id"], "write a note")

    with pytest.raises(ApprovalStateError, match="still pending"):
        runtime.resume(session["id"])


def test_new_message_is_rejected_while_waiting_for_approval(tmp_path):
    llm = ScriptedLLM([AssistantTurn(tool_calls=[write_call()])])
    sessions, approvals, _, runtime, _ = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()
    runtime.run(session["id"], "write a note")

    with pytest.raises(PendingApprovalError):
        runtime.run(session["id"], "another message")


def test_resume_without_pending_state_fails(tmp_path):
    llm = ScriptedLLM([AssistantTurn(content="hi")])
    sessions, approvals, _, runtime, _ = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()
    runtime.run(session["id"], "hello")

    with pytest.raises(NoPendingApprovalError):
        runtime.resume(session["id"])


def test_resume_after_completion_has_nothing_to_do(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(tool_calls=[write_call()]),
            AssistantTurn(content="done"),
        ]
    )
    sessions, approvals, _, runtime, _ = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()
    paused = runtime.run(session["id"], "write")
    approvals.decide(paused.approval_id, approved=True)
    runtime.resume(session["id"])

    with pytest.raises(NoPendingApprovalError):
        runtime.resume(session["id"])


def test_tampered_pending_arguments_fail_fingerprint_check(tmp_path):
    llm = ScriptedLLM([AssistantTurn(tool_calls=[write_call()])])
    sessions, approvals, _, runtime, workspace = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()
    paused = runtime.run(session["id"], "write")
    approvals.decide(paused.approval_id, approved=True)

    pending = sessions.get_session(session["id"])["pending_state"]
    pending["remaining_calls"][0]["arguments"]["content"] = "tampered"
    sessions.set_pending_state(session["id"], pending)

    with pytest.raises(ApprovalStateError, match="fingerprint mismatch"):
        runtime.resume(session["id"])
    assert not (workspace / "notes.txt").exists()


def test_low_risk_calls_before_gated_call_run_before_pausing(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "1 + 1"},
                    ),
                    write_call(call_id="call-2"),
                ]
            ),
            AssistantTurn(content="all done"),
        ]
    )
    sessions, approvals, _, runtime, workspace = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()

    paused = runtime.run(session["id"], "calculate and write")

    assert paused.stop_reason == "waiting_approval"
    tool_messages = [
        m for m in sessions.get_messages(session["id"]) if m["role"] == "tool"
    ]
    assert [m["tool_call_id"] for m in tool_messages] == ["call-1"]
    pending = sessions.get_session(session["id"])["pending_state"]
    assert [c["id"] for c in pending["remaining_calls"]] == ["call-2"]

    approvals.decide(paused.approval_id, approved=True)
    resumed = runtime.resume(session["id"])

    assert resumed.stop_reason == "completed"
    tool_messages = [
        m for m in sessions.get_messages(session["id"]) if m["role"] == "tool"
    ]
    assert [m["tool_call_id"] for m in tool_messages] == ["call-1", "call-2"]
    assert (workspace / "notes.txt").exists()


def test_two_gated_calls_in_one_round_pause_twice(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    write_call(call_id="call-1", path="a.txt", content="first"),
                    write_call(call_id="call-2", path="b.txt", content="second"),
                ]
            ),
            AssistantTurn(content="both written"),
        ]
    )
    sessions, approvals, _, runtime, workspace = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()

    first_pause = runtime.run(session["id"], "write two files")
    assert first_pause.stop_reason == "waiting_approval"
    approvals.decide(first_pause.approval_id, approved=True)
    second_pause = runtime.resume(session["id"])

    assert second_pause.stop_reason == "waiting_approval"
    assert second_pause.approval_id != first_pause.approval_id
    assert (workspace / "a.txt").exists()
    assert not (workspace / "b.txt").exists()
    assert approvals.get(first_pause.approval_id).status == "consumed"

    approvals.decide(second_pause.approval_id, approved=True)
    final = runtime.resume(session["id"])

    assert final.stop_reason == "completed"
    assert final.tool_rounds == 1
    assert (workspace / "b.txt").exists()
    records = approvals.list_for_session(session["id"])
    assert len(records) == 2
    assert all(record.status == "consumed" for record in records)


def test_malformed_gated_call_does_not_ask_for_approval(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="fs_write",
                        arguments={},
                        argument_error="Invalid JSON arguments: Expecting value",
                        raw_arguments='{"path": ',
                    )
                ]
            ),
            AssistantTurn(content="could not parse"),
        ]
    )
    sessions, approvals, _, runtime, workspace = build_approval_runtime(tmp_path, llm)
    session = sessions.create_session()

    result = runtime.run(session["id"], "write")

    assert result.stop_reason == "completed"
    assert result.approval_id is None
    assert approvals.list_for_session(session["id"]) == []
    assert not (workspace / "notes.txt").exists()
