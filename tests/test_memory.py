from __future__ import annotations

import pytest

from app.agent.memory import (
    EmptyMemoryStore,
    SQLiteMemoryStore,
    tokenize_for_memory,
)


def test_empty_memory_store_is_an_explicit_placeholder():
    memory = EmptyMemoryStore()

    assert memory.retrieve("session context") == []
    assert memory.list() == []
    with pytest.raises(NotImplementedError):
        memory.save("anything")


def test_save_and_list_are_scoped_per_user(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    alice_id = store.save("Alice likes green tea", user_id="alice")
    store.save("Bob prefers black coffee", user_id="bob")

    alice_items = store.list(user_id="alice")
    assert [item.id for item in alice_items] == [alice_id]
    assert alice_items[0].content == "Alice likes green tea"
    assert store.list(user_id="bob")[0].content == "Bob prefers black coffee"


def test_save_rejects_blank_content(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))

    with pytest.raises(ValueError):
        store.save("   ", user_id="alice")


def test_retrieve_ranks_by_term_overlap_and_filters_unrelated(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    store.save("The user prefers tea over coffee", user_id="alice")
    store.save("The user lives in Guilin", user_id="alice")
    store.save("The deployment uses Kubernetes", user_id="alice")

    results = store.retrieve(
        "What tea does the user prefer?",
        user_id="alice",
        limit=2,
    )

    assert results
    assert "tea" in results[0].content
    assert all("Kubernetes" not in item.content for item in results)


def test_retrieve_supports_chinese_bigrams(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    store.save("用户喜欢喝乌龙茶", user_id="u1")

    results = store.retrieve("用户喜欢什么茶", user_id="u1")

    assert results
    assert "乌龙茶" in results[0].content


def test_retrieve_respects_user_isolation_and_limit(tmp_path):
    store = SQLiteMemoryStore(str(tmp_path / "memory.db"))
    store.save("user likes tea", user_id="alice")
    store.save("user likes tea", user_id="bob")

    assert store.retrieve("tea", user_id="bob", limit=1)[0].content == "user likes tea"
    assert store.retrieve("tea", user_id="nobody") == []
    assert store.retrieve("tea", user_id="alice", limit=0) == []
    assert store.retrieve("", user_id="alice") == []


def test_memories_persist_across_store_instances(tmp_path):
    database = str(tmp_path / "memory.db")
    SQLiteMemoryStore(database).save("Persisted fact about tea", user_id="alice")

    restarted = SQLiteMemoryStore(database)

    assert restarted.list(user_id="alice")[0].content == "Persisted fact about tea"
    assert restarted.retrieve("tea", user_id="alice")


def test_tokenize_for_memory_handles_mixed_text():
    tokens = tokenize_for_memory("Hello 世界 hello")

    assert "hello" in tokens
    assert "世界" in tokens
    assert "世" not in tokens  # two-character runs become bigrams
