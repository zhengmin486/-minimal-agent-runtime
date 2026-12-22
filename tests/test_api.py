from __future__ import annotations

from fastapi.testclient import TestClient

from app.agent.models import AssistantTurn, ToolCall
from app.llm.base import LLMRequestError
from app.main import create_app
from helpers import ScriptedLLM


class FixedLLM:
    def complete(self, messages, tools):
        return AssistantTurn(content="mock reply")


def make_client(tmp_path, llm=None):
    app = create_app(
        llm_client=llm or FixedLLM(),
        database_path=str(tmp_path / "api.db"),
        workspace_root=str(tmp_path / "workspace"),
    )
    return TestClient(app)


def test_api_creates_session_and_resumes_conversation(tmp_path):
    client = make_client(tmp_path)

    created = client.post("/sessions")
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "hello"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "mock reply"
    assert body["stop_reason"] == "completed"
    assert body["tool_rounds"] == 0
    assert body["trace_id"]

    persisted = client.get(f"/sessions/{session_id}")
    assert persisted.status_code == 200
    assert [item["role"] for item in persisted.json()["messages"]] == [
        "user",
        "assistant",
    ]


def test_api_returns_404_for_unknown_session(tmp_path):
    client = make_client(tmp_path)

    response = client.post(
        "/sessions/does-not-exist/messages",
        json={"message": "hello"},
    )

    assert response.status_code == 404


def test_api_lists_and_deletes_sessions(tmp_path):
    client = make_client(tmp_path)
    created = client.post("/sessions", json={"user_id": "alice"}).json()
    session_id = created["session_id"]
    assert created["user_id"] == "alice"

    listed = client.get("/sessions", params={"user_id": "alice"}).json()["sessions"]
    assert [item["session_id"] for item in listed] == [session_id]

    deleted = client.delete(f"/sessions/{session_id}")
    assert deleted.status_code == 204
    assert client.get(f"/sessions/{session_id}").status_code == 404


def test_api_exposes_trace_events(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "2 + 2"},
                    )
                ]
            ),
            AssistantTurn(content="4"),
        ]
    )
    client = make_client(tmp_path, llm=llm)
    session_id = client.post("/sessions").json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "2+2"},
    ).json()

    traces = client.get(
        f"/sessions/{session_id}/traces",
        params={"trace_id": response["trace_id"]},
    )
    assert traces.status_code == 200
    names = [event["event"] for event in traces.json()["events"]]
    assert "tool.completed" in names
    assert names[-1] == "agent.completed"


def test_api_memory_endpoints_and_recall(tmp_path):
    llm = ScriptedLLM([AssistantTurn(content="You like tea.")])
    client = make_client(tmp_path, llm=llm)

    created = client.post(
        "/users/alice/memories",
        json={"content": "Alice likes tea"},
    ).json()
    assert created["id"]
    listed = client.get("/users/alice/memories").json()["memories"]
    assert [item["content"] for item in listed] == ["Alice likes tea"]

    session_id = client.post(
        "/sessions",
        json={"user_id": "alice"},
    ).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "What tea does Alice like?"},
    )

    assert response.status_code == 200
    assert response.json()["reply"] == "You like tea."
    system_messages = [
        message
        for message in llm.calls[0]["messages"]
        if message["role"] == "system"
    ]
    assert any(
        "<memory>" in message["content"] and "Alice likes tea" in message["content"]
        for message in system_messages
    )


def test_api_maps_llm_failure_to_502_and_rolls_back(tmp_path):
    llm = ScriptedLLM(error=LLMRequestError("provider down"))
    client = make_client(tmp_path, llm=llm)
    session_id = client.post("/sessions").json()["session_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "hello"},
    )

    assert response.status_code == 502
    assert client.get(f"/sessions/{session_id}").json()["messages"] == []


def test_api_approval_flow_writes_file_after_approval(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="fs_write",
                        arguments={"path": "hello.txt", "content": "hi there"},
                    )
                ]
            ),
            AssistantTurn(content="Saved hello.txt."),
        ]
    )
    client = make_client(tmp_path, llm=llm)
    workspace = tmp_path / "workspace"
    session_id = client.post("/sessions").json()["session_id"]

    paused = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "save a greeting"},
    )
    assert paused.status_code == 200
    body = paused.json()
    assert body["stop_reason"] == "waiting_approval"
    approval_id = body["approval_id"]
    assert approval_id
    assert not (workspace / "hello.txt").exists()

    # while paused, new messages and resume-before-decision are rejected
    blocked = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "another"},
    )
    assert blocked.status_code == 409
    early = client.post(f"/sessions/{session_id}/resume")
    assert early.status_code == 409

    approvals = client.get(f"/sessions/{session_id}/approvals").json()["approvals"]
    assert [item["id"] for item in approvals] == [approval_id]
    assert approvals[0]["status"] == "pending"
    assert approvals[0]["arguments"]["path"] == "hello.txt"

    decided = client.post(
        f"/approvals/{approval_id}/decision",
        json={"approved": True, "approver": "alice"},
    )
    assert decided.status_code == 200
    assert decided.json()["status"] == "approved"

    resumed = client.post(f"/sessions/{session_id}/resume")
    assert resumed.status_code == 200
    resumed_body = resumed.json()
    assert resumed_body["stop_reason"] == "completed"
    assert resumed_body["reply"] == "Saved hello.txt."
    assert resumed_body["tool_rounds"] == 1
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hi there"

    session = client.get(f"/sessions/{session_id}").json()
    assert session["pending"] is None
    events = client.get(f"/sessions/{session_id}/traces").json()["events"]
    names = [event["event"] for event in events]
    assert "approval.requested" in names
    assert "approval.decided" in names
    assert "approval.consumed" in names
    assert names[-1] == "agent.completed"


def test_api_approval_rejection_continues_with_tool_error(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="fs_write",
                        arguments={"path": "hello.txt", "content": "hi"},
                    )
                ]
            ),
            AssistantTurn(content="Not written."),
        ]
    )
    client = make_client(tmp_path, llm=llm)
    session_id = client.post("/sessions").json()["session_id"]
    paused = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "write"},
    ).json()

    decided = client.post(
        f"/approvals/{paused['approval_id']}/decision",
        json={"approved": False, "approver": "alice"},
    )
    assert decided.status_code == 200
    assert decided.json()["status"] == "rejected"

    resumed = client.post(f"/sessions/{session_id}/resume")
    assert resumed.status_code == 200
    assert resumed.json()["reply"] == "Not written."
    assert not (tmp_path / "workspace" / "hello.txt").exists()


def test_api_approval_errors_and_one_shot_decision(tmp_path):
    client = make_client(tmp_path)
    assert (
        client.post(
            "/approvals/missing/decision",
            json={"approved": True},
        ).status_code
        == 404
    )
    session_id = client.post("/sessions").json()["session_id"]
    assert client.post(f"/sessions/{session_id}/resume").status_code == 409


def test_api_decision_is_one_shot(tmp_path):
    llm = ScriptedLLM(
        [
            AssistantTurn(
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="fs_write",
                        arguments={"path": "a.txt", "content": "x"},
                    )
                ]
            ),
        ]
    )
    client = make_client(tmp_path, llm=llm)
    session_id = client.post("/sessions").json()["session_id"]
    paused = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "write"},
    ).json()
    approval_id = paused["approval_id"]

    first = client.post(
        f"/approvals/{approval_id}/decision",
        json={"approved": True},
    )
    assert first.status_code == 200
    second = client.post(
        f"/approvals/{approval_id}/decision",
        json={"approved": False},
    )
    assert second.status_code == 409
