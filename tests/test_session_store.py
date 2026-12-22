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
