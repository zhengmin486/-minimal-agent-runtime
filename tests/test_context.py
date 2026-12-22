from app.agent.context import ContextBuilder


def test_context_keeps_latest_complete_turn():
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer 1"},
        {"role": "user", "content": "second"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "calculator", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "calculator",
            "content": '{"result": 2}',
        },
        {"role": "assistant", "content": "answer 2"},
    ]

    result = ContextBuilder(max_messages=2).build("system", history)

    assert result[0] == {"role": "system", "content": "system"}
    assert result[1:] == history[2:]
