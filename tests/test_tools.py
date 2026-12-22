import pytest

from app.tools.builtin import create_default_registry
from app.tools.registry import ToolExecutionError


def test_default_tools_are_registered():
    registry = create_default_registry()

    assert {item["function"]["name"] for item in registry.schemas()} == {
        "calculator",
        "search",
        "todo",
    }


def test_calculator_evaluates_arithmetic_without_eval():
    registry = create_default_registry()

    result = registry.execute("calculator", {"expression": "(12 + 3) * 2"})

    assert result["result"] == 30


def test_registry_rejects_unknown_arguments():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="Unknown argument"):
        registry.execute(
            "calculator",
            {"expression": "1 + 1", "run_shell": True},
        )


def test_registry_rejects_unknown_tool():
    registry = create_default_registry()

    with pytest.raises(ToolExecutionError, match="Unknown tool"):
        registry.execute("not_registered", {})
