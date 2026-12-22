from fastapi.testclient import TestClient

from app.agent.models import AssistantTurn
from app.main import create_app


class FixedLLM:
    def complete(self, messages, tools):
        return AssistantTurn(content="mock reply")


def test_api_creates_session_and_resumes_conversation(tmp_path):
    app = create_app(
        llm_client=FixedLLM(),
        database_path=str(tmp_path / "api.db"),
    )
    client = TestClient(app)

    created = client.post("/sessions")
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "hello"},
    )
    assert response.status_code == 200
    assert response.json()["reply"] == "mock reply"

    persisted = client.get(f"/sessions/{session_id}")
    assert persisted.status_code == 200
    assert [item["role"] for item in persisted.json()["messages"]] == [
        "user",
        "assistant",
    ]


def test_api_returns_404_for_unknown_session(tmp_path):
    app = create_app(
        llm_client=FixedLLM(),
        database_path=str(tmp_path / "api.db"),
    )
    client = TestClient(app)

    response = client.post(
        "/sessions/does-not-exist/messages",
        json={"message": "hello"},
    )

    assert response.status_code == 404
