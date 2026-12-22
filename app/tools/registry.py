from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from app.agent.memory import MemoryStore


class ToolError(RuntimeError):
    """Base error for any tool-related failure."""


class ToolExecutionError(ToolError):
    """A tool was used incorrectly or failed while running."""


class ToolNotFoundError(ToolExecutionError):
    pass


class ToolArgumentError(ToolExecutionError):
    pass


class ToolTimeoutError(ToolExecutionError):
    pass


@dataclass(frozen=True)
class ToolContext:
    """Per-request context handed to tools that declare ``needs_context``."""

    session_id: str
    user_id: str = "default"
    memory: "MemoryStore | None" = None


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    needs_context: bool = False
    timeout_seconds: float | None = None
    requires_approval: bool = False


class ToolRegistry:
    """Allow-listed tools with recursive JSON Schema argument checks.

    Only the subset of JSON Schema used by this project's tool definitions is
    implemented: type, enum, minimum/maximum, minLength/maxLength, required,
    properties, additionalProperties and array items/minItems/maxItems. The
    check is intentionally explicit instead of pulling in a schema library.
    """

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def requires_approval(self, name: str) -> bool:
        """True only for registered tools that declare ``requires_approval``."""
        tool = self._tools.get(name)
        return bool(tool is not None and tool.requires_approval)

    def approval_required_tools(self) -> list[str]:
        return [
            name for name, tool in self._tools.items() if tool.requires_approval
        ]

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
        if expected == "null":
            return value is None
        return True

    def _validate_value(self, value: Any, schema: dict[str, Any], path: str) -> None:
        label = path or "arguments"
        expected = schema.get("type")
        if expected is not None:
            expected_types = expected if isinstance(expected, list) else [expected]
            if not any(self._matches_type(value, item) for item in expected_types):
                raise ToolArgumentError(
                    f"Argument '{label}' must be of type {expected}"
                )

        allowed_values = schema.get("enum")
        if allowed_values is not None and value not in allowed_values:
            raise ToolArgumentError(
                f"Argument '{label}' must be one of: {allowed_values}"
            )

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must be >= {schema['minimum']}"
                )
            if "maximum" in schema and value > schema["maximum"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must be <= {schema['maximum']}"
                )

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must be at least {schema['minLength']} characters"
                )
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must be at most {schema['maxLength']} characters"
                )

        if isinstance(value, dict):
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            missing = [name for name in required if name not in value]
            if missing:
                raise ToolArgumentError(
                    f"Missing required argument(s): {', '.join(missing)}"
                )
            unknown = [name for name in value if name not in properties]
            if unknown and schema.get("additionalProperties") is False:
                prefix = f" in '{path}'" if path else ""
                raise ToolArgumentError(
                    f"Unknown argument(s){prefix}: {', '.join(unknown)}"
                )
            for name, item in value.items():
                if name in properties:
                    child_path = f"{path}.{name}" if path else name
                    self._validate_value(item, properties[name], child_path)

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must contain at least {schema['minItems']} item(s)"
                )
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise ToolArgumentError(
                    f"Argument '{label}' must contain at most {schema['maxItems']} item(s)"
                )
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, item in enumerate(value):
                    self._validate_value(item, item_schema, f"{label}[{index}]")

    def _validate(self, tool: ToolDefinition, arguments: dict[str, Any]) -> None:
        if not isinstance(arguments, dict):
            raise ToolArgumentError("Tool arguments must be a JSON object")
        self._validate_value(arguments, tool.parameters, "")

    @staticmethod
    def _call_with_timeout(tool: ToolDefinition, kwargs: dict[str, Any]) -> Any:
        outcome: dict[str, Any] = {}

        def run() -> None:
            try:
                outcome["value"] = tool.handler(**kwargs)
            except BaseException as exc:  # re-raised on the caller thread
                outcome["error"] = exc

        worker = threading.Thread(
            target=run,
            name=f"tool-{tool.name}",
            daemon=True,
        )
        worker.start()
        worker.join(tool.timeout_seconds)
        if worker.is_alive():
            # A Python thread cannot be killed; the timeout only stops waiting.
            raise ToolTimeoutError(
                f"Tool '{tool.name}' timed out after {tool.timeout_seconds}s"
            )
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ToolContext | None = None,
    ) -> Any:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolNotFoundError(f"Unknown tool: {name}")
        self._validate(tool, arguments)

        kwargs = dict(arguments)
        if tool.needs_context:
            if context is None:
                raise ToolExecutionError(
                    f"Tool '{name}' requires a runtime context"
                )
            kwargs["context"] = context

        try:
            if tool.timeout_seconds is not None:
                return self._call_with_timeout(tool, kwargs)
            return tool.handler(**kwargs)
        except ToolExecutionError:
            raise
        except Exception as exc:
            raise ToolExecutionError(
                f"Tool '{name}' failed: {type(exc).__name__}: {exc}"
            ) from exc
