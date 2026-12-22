from __future__ import annotations

import os

import pytest

from app.tools.builtin import create_default_registry
from app.tools.registry import ToolExecutionError


def make_registry(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = create_default_registry(workspace_root=str(workspace))
    return registry, workspace


def test_workspace_tools_are_registered_and_write_requires_approval(tmp_path):
    registry, _ = make_registry(tmp_path)

    names = {item["function"]["name"] for item in registry.schemas()}
    assert {"fs_read", "fs_write"} <= names
    assert registry.requires_approval("fs_write") is True
    assert registry.requires_approval("fs_read") is False
    assert registry.approval_required_tools() == ["fs_write"]


def test_fs_write_then_fs_read_round_trip(tmp_path):
    registry, workspace = make_registry(tmp_path)

    written = registry.execute(
        "fs_write",
        {"path": "notes/todo.txt", "content": "buy milk\n"},
    )
    read = registry.execute("fs_read", {"path": "notes/todo.txt"})

    assert written == {"path": "notes/todo.txt", "bytes": 9, "written": True}
    assert read["content"] == "buy milk\n"
    assert (workspace / "notes" / "todo.txt").read_text(encoding="utf-8") == "buy milk\n"


def test_fs_read_missing_file_fails(tmp_path):
    registry, _ = make_registry(tmp_path)

    with pytest.raises(ToolExecutionError, match="File not found"):
        registry.execute("fs_read", {"path": "missing.txt"})


def test_fs_write_rejects_directory_target(tmp_path):
    registry, workspace = make_registry(tmp_path)
    (workspace / "folder").mkdir()

    with pytest.raises(ToolExecutionError, match="directory"):
        registry.execute("fs_write", {"path": "folder", "content": "x"})


def test_path_traversal_is_blocked(tmp_path):
    registry, _ = make_registry(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(ToolExecutionError, match="escapes the workspace root"):
        registry.execute("fs_read", {"path": "../outside.txt"})
    with pytest.raises(ToolExecutionError, match="escapes the workspace root"):
        registry.execute(
            "fs_write",
            {"path": "../outside.txt", "content": "hacked"},
        )
    assert outside.read_text(encoding="utf-8") == "secret"


def test_absolute_paths_are_rejected(tmp_path):
    registry, workspace = make_registry(tmp_path)
    target = workspace / "abs.txt"
    target.write_text("x", encoding="utf-8")

    with pytest.raises(ToolExecutionError, match="absolute paths"):
        registry.execute("fs_read", {"path": str(target)})


def test_symlink_escape_is_blocked(tmp_path):
    registry, workspace = make_registry(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = workspace / "link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted in this environment")

    with pytest.raises(ToolExecutionError, match="escapes the workspace root"):
        registry.execute("fs_read", {"path": "link.txt"})


def test_oversized_file_read_is_rejected(tmp_path):
    registry, workspace = make_registry(tmp_path)
    (workspace / "big.txt").write_text("x" * 70000, encoding="utf-8")

    with pytest.raises(ToolExecutionError, match="too large"):
        registry.execute("fs_read", {"path": "big.txt"})


def test_non_utf8_file_read_is_rejected(tmp_path):
    registry, workspace = make_registry(tmp_path)
    (workspace / "binary.dat").write_bytes(b"\xff\xfe\x00\x01")

    with pytest.raises(ToolExecutionError, match="UTF-8"):
        registry.execute("fs_read", {"path": "binary.dat"})
