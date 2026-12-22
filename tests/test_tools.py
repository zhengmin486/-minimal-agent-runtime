from __future__ import annotations

import time

import pytest

from app.agent.memory import SQLiteMemoryStore
from app.tools.builtin import create_default_registry
from app.tools.registry import (
    ToolArgumentError,
    ToolContext,
    ToolDefinition,
    ToolExecutionError,
    ToolNotFoundError,
    ToolRegistry,
    ToolTimeoutError,
)


def test_default_tools_are_registered():
    registry = create_default_registry()

    assert {item["function"]["name"] for item in registry.schemas()} == {
        "calculator",
        "search",
        "todo",
    }


def test_remember_is_registered_when_memory_store_is_provided(tmp_path):
    memory = SQLiteMemoryStore(str(tmp_path / "memory.db"))

    registry = create_default_registry(memory_store=memory)

    assert {item["function"]["name"] for item in registry.schemas()} == {
        "calculator",
        "search",
        "todo",
        "remember",
    }


def test_calculator_evaluates_arithmetic_without_eval():
    registry = create_default_registry()

    result = registry.execute("calculator", {"expression": "(12 + 3) * 2"})

    assert result["result"] == 30


def test_calculator_rejects_unsupported_syntax():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="unsupported operation"):
        registry.execute(
            "calculator",
            {"expression": "__import__('os').system('echo hi')"},
        )


def test_search_returns_matching_mock_documents():
    registry = create_default_registry()

    result = registry.execute("search", {"query": "session"})

    assert result["count"] >= 1
    assert any(item["title"] == "Session Store" for item in result["results"])
    assert result["results"][0]["source"] == "local-mock"


def test_search_returns_empty_results_for_unknown_query():
    registry = create_default_registry()

    result = registry.execute("search", {"query": "zzzz-not-in-corpus"})

    assert result == {"query": "zzzz-not-in-corpus", "results": [], "count": 0}


def test_todo_is_isolated_per_session(tmp_path):
    registry = create_default_registry(database_path=str(tmp_path / "todo.db"))
    context_a = ToolContext(session_id="session-a")
    context_b = ToolContext(session_id="session-b")

    registry.execute("todo", {"action": "add", "item": "write tests"}, context=context_a)

    assert registry.execute("todo", {"action": "list"}, context=context_a)["items"] == [
        "write tests"
    ]
    assert registry.execute("todo", {"action": "list"}, context=context_b)["items"] == []


def test_todo_persists_across_registry_instances(tmp_path):
    database = str(tmp_path / "todo.db")
    first = create_default_registry(database_path=database)
    first.execute(
        "todo",
        {"action": "add", "item": "persist me"},
        context=ToolContext(session_id="session-a"),
    )

    second = create_default_registry(database_path=database)

    assert second.execute(
        "todo",
        {"action": "list"},
        context=ToolContext(session_id="session-a"),
    )["items"] == ["persist me"]


def test_todo_requires_item_when_adding():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="item"):
        registry.execute(
            "todo",
            {"action": "add"},
            context=ToolContext(session_id="session-a"),
        )


def test_remember_tool_saves_to_memory(tmp_path):
    memory = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    registry = create_default_registry(memory_store=memory)
    context = ToolContext(session_id="session-a", user_id="alice", memory=memory)

    result = registry.execute(
        "remember",
        {"content": "Alice likes tea"},
        context=context,
    )

    assert result["saved"] is True
    assert memory.list(user_id="alice")[0].content == "Alice likes tea"


def test_registry_rejects_unknown_arguments():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="Unknown argument"):
        registry.execute(
            "calculator",
            {"expression": "1 + 1", "run_shell": True},
        )


def test_registry_rejects_unknown_tool():
    registry = create_default_registry()

    with pytest.raises(ToolNotFoundError, match="Unknown tool"):
        registry.execute("not_registered", {})


def test_registry_validates_required_and_types():
    registry = create_default_registry()

    with pytest.raises(ToolArgumentError, match="Missing required"):
        registry.execute("calculator", {})
    with pytest.raises(ToolArgumentError, match="must be of type string"):
        registry.execute("calculator", {"expression": 123})


def test_registry_validates_enum_and_min_length():
    registry = create_default_registry()

    with pytest.raises(ToolArgumentError, match="must be one of"):
        registry.execute(
            "todo",
            {"action": "delete"},
            context=ToolContext(session_id="session-a"),
        )
    with pytest.raises(ToolArgumentError, match="at least 1 characters"):
        registry.execute("search", {"query": ""})


def test_registry_validates_nested_objects_and_arrays():
    registry = ToolRegistry()

    def echo(payload):
        return payload

    registry.register(
        ToolDefinition(
            name="nested",
            description="test nested schema",
            parameters={
                "type": "object",
                "properties": {
                    "payload": {
                        "type": "object",
                        "properties": {
                            "count": {"type": "integer", "minimum": 1, "maximum": 10},
                            "tags": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                            },
                        },
                        "required": ["count"],
                        "additionalProperties": False,
                    }
                },
                "required": ["payload"],
                "additionalProperties": False,
            },
            handler=echo,
        )
    )

    assert registry.execute("nested", {"payload": {"count": 3, "tags": ["a"]}}) == {
        "count": 3,
        "tags": ["a"],
    }
    with pytest.raises(ToolArgumentError, match="must be >= 1"):
        registry.execute("nested", {"payload": {"count": 0}})
    with pytest.raises(ToolArgumentError, match="Unknown argument"):
        registry.execute("nested", {"payload": {"count": 3, "extra": 1}})
    with pytest.raises(ToolArgumentError, match=r"payload\.tags\[0\]"):
        registry.execute("nested", {"payload": {"count": 3, "tags": [1]}})


def test_registry_enforces_timeout():
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="slow",
            description="sleeps longer than its timeout",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda: time.sleep(0.5),
            timeout_seconds=0.05,
        )
    )

    with pytest.raises(ToolTimeoutError, match="timed out"):
        registry.execute("slow", {})


def test_tool_requiring_context_fails_without_it():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="requires a runtime context"):
        registry.execute("todo", {"action": "list"})
