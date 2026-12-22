from __future__ import annotations

from app.observability.trace import CompositeTrace, NullTrace, SQLiteTraceStore


class ListSink:
    def __init__(self):
        self.events = []

    def emit(self, event, **fields):
        self.events.append((event, fields))


def test_sqlite_trace_store_persists_and_filters(tmp_path):
    store = SQLiteTraceStore(str(tmp_path / "trace.db"))
    store.emit("agent.started", trace_id="t1", session_id="s1", user_chars=5)
    store.emit("tool.completed", trace_id="t1", session_id="s1", tool_name="calculator")
    store.emit("agent.started", trace_id="t2", session_id="s2", user_chars=1)

    events = store.list_events(session_id="s1", trace_id="t1")

    assert [event["event"] for event in events] == [
        "agent.started",
        "tool.completed",
    ]
    assert events[0]["payload"] == {"user_chars": 5}
    assert events[0]["trace_id"] == "t1"
    assert events[0]["session_id"] == "s1"
    assert store.list_events(session_id="s2")[0]["payload"] == {"user_chars": 1}


def test_sqlite_trace_store_respects_limit(tmp_path):
    store = SQLiteTraceStore(str(tmp_path / "trace.db"))
    for index in range(5):
        store.emit("llm.requested", trace_id="t1", session_id="s1", round=index)

    events = store.list_events(session_id="s1", limit=2)

    assert len(events) == 2
    assert [event["payload"]["round"] for event in events] == [0, 1]


def test_composite_trace_fans_out_to_all_sinks():
    first = ListSink()
    second = ListSink()
    trace = CompositeTrace(first, second, None)

    trace.emit("agent.started", trace_id="t1", session_id="s1")

    assert first.events == [
        ("agent.started", {"trace_id": "t1", "session_id": "s1"})
    ]
    assert second.events == first.events


def test_null_trace_ignores_events():
    assert NullTrace().emit("anything", key="value") is None
