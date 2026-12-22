from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class ToolExecutionError(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]


class ToolRegistry:
    """Allow-listed tools with lightweight JSON Schema argument checks."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in self._tools.values()
        ]

    @staticmethod
    def _matches_type(value: Any, expected: str) -> bool:
        if expected == "string":
            return isinstance(value, str)
        if expected == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected == "boolean":
            return isinstance(value, bool)
        if expected == "object":
            return isinstance(value, dict)
        if expected == "array":
            return isinstance(value, list)
        return True

    def _validate(self, tool: ToolDefinition, arguments: dict[str, Any]) -> None:
        if not isinstance(arguments, dict):
            raise ToolExecutionError("Tool arguments must be a JSON object")
        schema = tool.parameters
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        missing = [name for name in required if name not in arguments]
        unknown = [name for name in arguments if name not in properties]
        if missing:
            raise ToolExecutionError(
                f"Missing required argument(s): {', '.join(missing)}"
            )
        if unknown:
            raise ToolExecutionError(
                f"Unknown argument(s): {', '.join(unknown)}"
            )
        for name, value in arguments.items():
            property_schema = properties[name]
            expected_type = property_schema.get("type")
            if expected_type and not self._matches_type(value, expected_type):
                raise ToolExecutionError(
                    f"Argument '{name}' must be of type {expected_type}"
                )
            allowed_values = property_schema.get("enum")
            if allowed_values is not None and value not in allowed_values:
                raise ToolExecutionError(
                    f"Argument '{name}' must be one of: {allowed_values}"
                )

    def execute(self, name: str, arguments: dict[str, Any]) -> Any:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolExecutionError(f"Unknown tool: {name}")
        self._validate(tool, arguments)
        try:
            return tool.handler(**arguments)
        except ToolExecutionError:
            raise
        except Exception as exc:
            raise ToolExecutionError(
                f"Tool '{name}' failed: {type(exc).__name__}: {exc}"
            ) from exc
