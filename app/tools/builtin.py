from __future__ import annotations

import ast
import operator
from typing import Any

from app.tools.registry import ToolDefinition, ToolRegistry


_BINARY_OPERATORS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPERATORS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _evaluate_expression(node: ast.AST) -> int | float:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPERATORS:
        left = _evaluate_expression(node.left)
        right = _evaluate_expression(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 10:
            raise ValueError("Exponent is too large")
        return _BINARY_OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
        return _UNARY_OPERATORS[type(node.op)](_evaluate_expression(node.operand))
    raise ValueError("Expression contains an unsupported operation")


def calculator(expression: str) -> dict[str, int | float]:
    if len(expression) > 200:
        raise ValueError("Expression is too long")
    result = _evaluate_expression(ast.parse(expression, mode="eval").body)
    return {"expression": expression, "result": result}


def create_default_registry() -> ToolRegistry:
    registry = ToolRegistry()
    todo_items: list[str] = []

    def search(query: str) -> dict[str, Any]:
        return {
            "query": query,
            "results": [
                {
                    "title": "Mock result",
                    "snippet": f"This is a placeholder result for: {query}",
                    "source": "local-mock",
                }
            ],
        }

    def todo(action: str, item: str | None = None) -> dict[str, Any]:
        if action == "add":
            if not item:
                raise ValueError("'item' is required when action is 'add'")
            todo_items.append(item)
        return {"items": list(todo_items), "count": len(todo_items)}

    registry.register(
        ToolDefinition(
            name="calculator",
            description="Evaluate a basic arithmetic expression.",
            parameters={
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Arithmetic expression, for example (12 + 3) * 2.",
                    }
                },
                "required": ["expression"],
                "additionalProperties": False,
            },
            handler=calculator,
        )
    )
    registry.register(
        ToolDefinition(
            name="search",
            description="Search a local mock index. This tool does not access the internet.",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            handler=search,
        )
    )
    registry.register(
        ToolDefinition(
            name="todo",
            description="Add an item to or list items in a small in-memory todo list.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "list"]},
                    "item": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            handler=todo,
        )
    )
    return registry
