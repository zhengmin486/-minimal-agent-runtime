from __future__ import annotations

import pytest

from app.agent.context import ContextBuilder, estimate_tokens
from app.agent.memory import MemoryItem


def sample_history():
    return [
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


def test_estimate_tokens_handles_ascii_cjk_and_empty():
    assert estimate_tokens("") == 0
    assert estimate_tokens("hello world") == 3
    assert estimate_tokens("你好") == 2


def test_invalid_limits_are_rejected():
    with pytest.raises(ValueError):
        ContextBuilder(max_messages=0)
    with pytest.raises(ValueError):
        ContextBuilder(max_tokens=0)


def test_empty_history_returns_only_system_prompt():
    built = ContextBuilder().build("system", [])

    assert built.messages == [{"role": "system", "content": "system"}]
    assert built.stats.compressed is False
    assert built.stats.dropped_messages == 0


def test_old_turns_are_summarized_and_newest_turn_stays_verbatim():
    history = sample_history()

    built = ContextBuilder(max_messages=2).build("system", history)

    assert built.messages[0] == {"role": "system", "content": "system"}
    assert built.messages[1]["role"] == "system"
    summary = built.messages[1]["content"]
    assert "first" in summary
    assert "answer 1" in summary
    # the newest turn (4 messages) is kept even though it exceeds max_messages
    assert built.messages[2:] == history[2:]
    assert built.stats.summarized_turns == 1
    assert built.stats.dropped_messages == 2
    assert built.stats.history_count == 4
    assert built.stats.compressed is True


def test_summary_mentions_tool_calls_of_older_turns():
    history = [
        {"role": "user", "content": "compute 2+2"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "calculator",
                        "arguments": '{"expression": "2+2"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "calculator",
            "content": '{"result": 4}',
        },
        {"role": "assistant", "content": "The answer is 4."},
        {"role": "user", "content": "thanks"},
        {"role": "assistant", "content": "you are welcome"},
    ]

    built = ContextBuilder(max_messages=2).build("system", history)

    summary = built.messages[1]["content"]
    assert "calculator" in summary
    assert "The answer is 4." in summary
    assert built.messages[-1] == {"role": "assistant", "content": "you are welcome"}


def test_token_budget_drops_older_turns():
    history = []
    for index in range(6):
        history.append({"role": "user", "content": f"question number {index}"})
        history.append({"role": "assistant", "content": f"answer number {index}"})

    built = ContextBuilder(max_messages=50, max_tokens=80).build("sys", history)

    assert built.stats.summarized_turns >= 1
    assert built.stats.dropped_messages >= 2
    assert built.messages[-2] == {"role": "user", "content": "question number 5"}
    assert built.messages[-1] == {"role": "assistant", "content": "answer number 5"}


def test_newest_turn_is_kept_even_over_budget():
    history = [
        {"role": "user", "content": "x" * 4000},
        {"role": "assistant", "content": "short"},
    ]

    built = ContextBuilder(max_messages=20, max_tokens=100).build("sys", history)

    assert built.messages[-2]["content"] == "x" * 4000
    assert built.messages[-1]["content"] == "short"


def test_long_tool_results_are_truncated():
    long_content = '{"result": "' + "x" * 3000 + '"}'
    history = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "name": "search",
            "content": long_content,
        },
        {"role": "assistant", "content": "done"},
    ]

    built = ContextBuilder(
        max_messages=10,
        max_tokens=100000,
        max_tool_content_chars=100,
    ).build("system", history)

    tool_message = [
        message for message in built.messages if message["role"] == "tool"
    ][0]
    assert tool_message["content"].endswith("... [truncated]")
    assert len(tool_message["content"]) == 100 + len("... [truncated]")
    assert built.stats.truncated_messages == 1
    assert built.stats.compressed is True


def test_memory_block_is_placed_after_system_prompt():
    items = [MemoryItem(id="abcdef123456", content="User likes tea", metadata={})]

    built = ContextBuilder().build(
        "system prompt",
        [{"role": "user", "content": "hi"}],
        memory_items=items,
    )

    assert built.messages[0] == {"role": "system", "content": "system prompt"}
    assert built.messages[1]["role"] == "system"
    assert "<memory>" in built.messages[1]["content"]
    assert "[abcdef12]" in built.messages[1]["content"]
    assert "User likes tea" in built.messages[1]["content"]
    assert built.messages[2] == {"role": "user", "content": "hi"}
    assert built.stats.memory_items == 1


def test_reasoning_is_stripped_without_mutating_history():
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning": "secret thoughts"},
    ]

    built = ContextBuilder().build("system", history)

    assert all("reasoning" not in message for message in built.messages)
    assert history[1]["reasoning"] == "secret thoughts"


def test_summary_is_capped_by_summary_max_chars():
    history = []
    for index in range(30):
        history.append({"role": "user", "content": f"question {index} " + "x" * 80})
        history.append({"role": "assistant", "content": f"answer {index} " + "y" * 80})
    history.append({"role": "user", "content": "latest"})
    history.append({"role": "assistant", "content": "latest answer"})

    built = ContextBuilder(max_messages=2, summary_max_chars=200).build(
        "system",
        history,
    )

    summary = built.messages[1]["content"]
    assert len(summary) <= 200
    # the newest old turn is kept in the summary, the oldest ones are dropped
    assert "question 29" in summary
    assert "question 0 " not in summary
