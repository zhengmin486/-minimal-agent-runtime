from app.agent.memory import EmptyMemoryStore


def test_empty_memory_store_is_an_explicit_placeholder():
    memory = EmptyMemoryStore()

    assert memory.retrieve("session context") == []
