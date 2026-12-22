from app.agent.models import AssistantTurn, ToolCall
from app.agent.runtime import AgentRuntime
from app.agent.session_store import SQLiteSessionStore
from app.tools.builtin import create_default_registry


class FakeLLM:
    def __init__(self, turns):
        self.turns = iter(turns)
        self.calls = []

    def complete(self, messages, tools):
        self.calls.append({"messages": list(messages), "tools": list(tools)})
        return next(self.turns)


def test_agent_loop_executes_tool_then_returns_final_answer(tmp_path):
    llm = FakeLLM(
        [
            AssistantTurn(
                content=None,
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        name="calculator",
                        arguments={"expression": "20 + 22"},
                    )
                ],
            ),
            AssistantTurn(content="The result is 42."),
        ]
    )
    sessions = SQLiteSessionStore(str(tmp_path / "agent.db"))
    session = sessions.create_session()
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(),
        max_tool_rounds=3,
    )

    answer = runtime.run(session["id"], "What is 20 + 22?")

    assert answer == "The result is 42."
    assert len(llm.calls) == 2
    messages = sessions.get_messages(session["id"])
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assert '"result": 42' in messages[2]["content"]
