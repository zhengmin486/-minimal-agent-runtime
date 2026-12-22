from __future__ import annotations

import pytest

from app.agent.session_store import SQLiteSessionStore, SessionNotFoundError


def test_session_persists_messages(tmp_path):
    database = tmp_path / "agent.db"
    store = SQLiteSessionStore(str(database))
    session = store.create_session()
    store.append_message(
        session["id"],
        {"role": "user", "content": "hello"},
    )

    restarted_store = SQLiteSessionStore(str(database))
    assert restarted_store.get_session(session["id"]) is not None
    assert restarted_store.get_messages(session["id"]) == [
        {"role": "user", "content": "hello"}
    ]


def test_append_to_unknown_session_fails(tmp_path):
    store = SQLiteSessionStore(str(tmp_path / "agent.db"))

    with pytest.raises(SessionNotFoundError):
        store.append_message("missing", {"role": "user", "content": "hello"})


def test_sessions_are_isolated_and_listed_per_user(tmp_path):
    store = SQLiteSessionStore(str(tmp_path / "agent.db"))
    first = store.create_session(user_id="alice")
    second = store.create_session(user_id="alice")
    other = store.create_session(user_id="bob")
    store.append_message(first["id"], {"role": "user", "content": "only in first"})

    assert store.get_messages(second["id"]) == []
    assert store.get_messages(other["id"]) == []
    alice_sessions = {item["id"] for item in store.list_sessions(user_id="alice")}
    assert alice_sessions == {first["id"], second["id"]}
    assert {item["id"] for item in store.list_sessions()} == {
        first["id"],
        second["id"],
        other["id"],
    }


def test_delete_session_removes_messages(tmp_path):
    store = SQLiteSessionStore(str(tmp_path / "agent.db"))
    session = store.create_session()
    store.append_message(session["id"], {"role": "user", "content": "hello"})

    assert store.delete_session(session["id"]) is True
    assert store.delete_session(session["id"]) is False
    assert store.get_session(session["id"]) is None
    with pytest.raises(SessionNotFoundError):
        store.get_messages(session["id"])


def test_delete_messages_from_rolls_back_the_tail(tmp_path):
    store = SQLiteSessionStore(str(tmp_path / "agent.db"))
    session = store.create_session()
    store.append_message(session["id"], {"role": "user", "content": "keep"})
    first_rolled_back = store.append_message(
        session["id"],
        {"role": "user", "content": "drop"},
    )
    store.append_message(session["id"], {"role": "assistant", "content": "drop too"})

    deleted = store.delete_messages_from(session["id"], first_rolled_back)

    assert deleted == 2
    assert store.get_messages(session["id"]) == [{"role": "user", "content": "keep"}]


def test_default_user_id_is_used_when_missing(tmp_path):
    store = SQLiteSessionStore(str(tmp_path / "agent.db"))

    session = store.create_session()

    assert session["user_id"] == "default"
