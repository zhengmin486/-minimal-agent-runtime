from __future__ import annotations

import ast
import operator
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.agent.memory import MemoryStore
from app.tools.registry import ToolContext, ToolDefinition, ToolRegistry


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


# Small in-repo corpus so the search tool is deterministic and testable
# without network access.
_MOCK_DOCS: list[dict[str, Any]] = [
    {
        "title": "Agent Loop",
        "content": (
            "The agent loop alternates between model decisions and tool execution "
            "until the model returns a final answer or the tool-round limit is reached."
        ),
        "tags": ["agent", "loop", "tool", "模型", "循环"],
    },
    {
        "title": "Tool Registry",
        "content": (
            "Each tool is registered with a name, description and JSON Schema; the "
            "model chooses which tool to call from these schemas."
        ),
        "tags": ["tool", "schema", "registry", "工具", "参数"],
    },
    {
        "title": "Session Store",
        "content": (
            "Sessions persist messages in SQLite so an independent conversation can "
            "be resumed after the process restarts."
        ),
        "tags": ["session", "sqlite", "resume", "会话", "恢复"],
    },
    {
        "title": "Context Compression",
        "content": (
            "Older turns are summarized and long tool results are truncated to keep "
            "the prompt inside the token budget."
        ),
        "tags": ["context", "compress", "summary", "上下文", "压缩"],
    },
    {
        "title": "Weather in Guilin",
        "content": (
            "Guilin is mild and rainy in spring; an umbrella is usually a good idea."
        ),
        "tags": ["weather", "guilin", "rain", "天气", "桂林"],
    },
]


def search(query: str) -> dict[str, Any]:
    lowered = query.lower().strip()
    terms = [term for term in re.split(r"\s+", lowered) if term]
    scored: list[tuple[int, dict[str, Any]]] = []
    for doc in _MOCK_DOCS:
        haystack = (
            f"{doc['title']} {doc['content']} {' '.join(doc['tags'])}"
        ).lower()
        score = sum(1 for term in terms if term in haystack)
        if lowered and lowered in haystack:
            score += 2
        if score > 0:
            scored.append((score, doc))
    scored.sort(key=lambda entry: entry[0], reverse=True)
    results = [
        {
            "title": doc["title"],
            "snippet": doc["content"],
            "source": "local-mock",
        }
        for _, doc in scored[:3]
    ]
    return {"query": query, "results": results, "count": len(results)}


MAX_READ_BYTES = 64 * 1024


class Workspace:
    """Resolve tool paths inside one workspace root.

    Adapted from ACC's workspace fence: the relative path is resolved (which
    follows symlinks) and rejected unless the final target stays inside the
    root, so neither ``../`` nor a symlink can escape.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve(self, relative_path: str) -> Path:
        raw = str(relative_path or "").strip()
        if not raw:
            raise ValueError("path cannot be empty")
        candidate = Path(raw)
        if candidate.is_absolute():
            raise ValueError("absolute paths are not allowed")
        resolved = (self.root / candidate).resolve()
        if resolved == self.root or not resolved.is_relative_to(self.root):
            raise ValueError("path escapes the workspace root")
        return resolved


class TodoStore:
    """Todo items scoped to one session.

    With a database path the list survives restarts; without one it falls back
    to an in-process dict so unit tests and simple embedding stay easy.
    """

    def __init__(self, database_path: str | None = None) -> None:
        self.database_path = database_path
        self._memory_items: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        if database_path is not None:
            if database_path != ":memory:":
                Path(database_path).parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as connection:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS todos (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_todos_session
                        ON todos(session_id, id);
                    """
                )
                connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    def add(self, session_id: str, item: str) -> list[str]:
        if self.database_path is None:
            with self._lock:
                items = self._memory_items.setdefault(session_id, [])
                items.append(item)
                return list(items)
        with closing(self._connect()) as connection:
            connection.execute(
                "INSERT INTO todos (session_id, content, created_at) VALUES (?, ?, ?)",
                (session_id, item, datetime.now(timezone.utc).isoformat()),
            )
            connection.commit()
        return self.list(session_id)

    def list(self, session_id: str) -> list[str]:
        if self.database_path is None:
            with self._lock:
                return list(self._memory_items.get(session_id, []))
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT content FROM todos WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return [row["content"] for row in rows]


def create_default_registry(
    database_path: str | None = None,
    memory_store: MemoryStore | None = None,
    workspace_root: str | Path | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    todo_store = TodoStore(database_path)

    def todo(
        action: str,
        item: str | None = None,
        *,
        context: ToolContext,
    ) -> dict[str, Any]:
        if action == "add":
            if not item or not item.strip():
                raise ValueError("'item' is required when action is 'add'")
            items = todo_store.add(context.session_id, item.strip())
        else:
            items = todo_store.list(context.session_id)
        return {"items": items, "count": len(items)}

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
            description="Search a small local mock index. This tool does not access the internet.",
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Keywords to look up in the local mock index.",
                        "minLength": 1,
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            handler=search,
        )
    )
    registry.register(
        ToolDefinition(
            name="todo",
            description=(
                "Add an item to or list the todo list of the current session. "
                "The list is isolated per session."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "list"]},
                    "item": {
                        "type": "string",
                        "description": "Item text; required when action is 'add'.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            handler=todo,
            needs_context=True,
        )
    )

    if memory_store is not None:

        def remember(content: str, *, context: ToolContext) -> dict[str, Any]:
            if context.memory is None:
                raise ValueError("Memory store is not configured")
            memory_id = context.memory.save(
                content,
                user_id=context.user_id,
                metadata={"source": "agent_tool"},
            )
            return {"memory_id": memory_id, "saved": True}

        registry.register(
            ToolDefinition(
                name="remember",
                description=(
                    "Store a durable fact or user preference in long-term memory "
                    "so it can be recalled in later turns and sessions."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "The fact or preference to remember.",
                            "minLength": 1,
                            "maxLength": 2000,
                        }
                    },
                    "required": ["content"],
                    "additionalProperties": False,
                },
                handler=remember,
                needs_context=True,
            )
        )

    if workspace_root is not None:
        workspace = Workspace(workspace_root)

        def fs_read(path: str) -> dict[str, Any]:
            target = workspace.resolve(path)
            if not target.exists():
                raise FileNotFoundError(f"File not found: {path}")
            if not target.is_file():
                raise IsADirectoryError(f"Not a regular file: {path}")
            size = target.stat().st_size
            if size > MAX_READ_BYTES:
                raise ValueError(
                    f"File is too large to read ({size} bytes, "
                    f"limit {MAX_READ_BYTES})"
                )
            try:
                content = target.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("File is not valid UTF-8 text") from exc
            return {"path": path, "content": content, "bytes": size}

        def fs_write(path: str, content: str) -> dict[str, Any]:
            target = workspace.resolve(path)
            if target.exists() and target.is_dir():
                raise IsADirectoryError(f"Path is a directory: {path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode("utf-8")
            target.write_bytes(data)
            return {"path": path, "bytes": len(data), "written": True}

        registry.register(
            ToolDefinition(
                name="fs_read",
                description=(
                    "Read a UTF-8 text file inside the workspace. Paths are "
                    "relative to the workspace root and cannot escape it."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Workspace-relative file path.",
                            "minLength": 1,
                            "maxLength": 500,
                        }
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                handler=fs_read,
            )
        )
        registry.register(
            ToolDefinition(
                name="fs_write",
                description=(
                    "Write a UTF-8 text file inside the workspace. This tool "
                    "requires human approval before it is executed."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Workspace-relative file path.",
                            "minLength": 1,
                            "maxLength": 500,
                        },
                        "content": {
                            "type": "string",
                            "description": "Text content to write.",
                            "maxLength": 20000,
                        },
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                handler=fs_write,
                requires_approval=True,
            )
        )

    return registry
