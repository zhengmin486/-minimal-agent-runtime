from __future__ import annotations

import pytest

from app.agent.approvals import (
    ApprovalNotFoundError,
    ApprovalStateError,
    ApprovalStore,
    fingerprint_action,
)


def make_store(tmp_path):
    return ApprovalStore(str(tmp_path / "approvals.db"))


def create_pending(store, *, ttl_seconds=600, arguments=None):
    return store.create(
        session_id="s1",
        trace_id="t1",
        tool_call_id="call-1",
        tool_name="fs_write",
        arguments=arguments or {"path": "notes.txt", "content": "hello"},
        ttl_seconds=ttl_seconds,
    )


def test_fingerprint_is_stable_and_argument_order_independent():
    first = fingerprint_action("fs_write", {"path": "a.txt", "content": "x"})
    second = fingerprint_action("fs_write", {"content": "x", "path": "a.txt"})
    other_content = fingerprint_action("fs_write", {"path": "a.txt", "content": "y"})
    other_tool = fingerprint_action("fs_read", {"path": "a.txt", "content": "x"})

    assert first == second
    assert first != other_content
    assert first != other_tool


def test_create_starts_pending_with_fingerprint(tmp_path):
    store = make_store(tmp_path)

    record = create_pending(store)

    assert record.status == "pending"
    assert record.tool_name == "fs_write"
    assert record.arguments_fingerprint == fingerprint_action(
        "fs_write",
        {"path": "notes.txt", "content": "hello"},
    )
    assert record.decided_at is None
    assert record.consumed_at is None


def test_approve_then_consume_once(tmp_path):
    store = make_store(tmp_path)
    record = create_pending(store)

    approved = store.decide(record.id, approved=True, approver="alice")
    assert approved.status == "approved"
    assert approved.decided_by == "alice"
    assert approved.decided_at

    consumed = store.consume(record.id)
    assert consumed.status == "consumed"
    assert consumed.consumed_at

    with pytest.raises(ApprovalStateError, match="already consumed"):
        store.consume(record.id)


def test_reject_prevents_consumption(tmp_path):
    store = make_store(tmp_path)
    record = create_pending(store)

    rejected = store.decide(record.id, approved=False, approver="alice")
    assert rejected.status == "rejected"

    with pytest.raises(ApprovalStateError, match="rejected"):
        store.consume(record.id)


def test_decision_is_cas_protected(tmp_path):
    store = make_store(tmp_path)
    record = create_pending(store)
    store.decide(record.id, approved=True)

    with pytest.raises(ApprovalStateError, match="already approved"):
        store.decide(record.id, approved=False)


def test_consume_requires_approval(tmp_path):
    store = make_store(tmp_path)
    record = create_pending(store)

    with pytest.raises(ApprovalStateError, match="still pending"):
        store.consume(record.id)


def test_expired_approval_cannot_be_decided_or_consumed(tmp_path):
    store = make_store(tmp_path)
    record = create_pending(store, ttl_seconds=0)

    with pytest.raises(ApprovalStateError, match="expired"):
        store.decide(record.id, approved=True)
    with pytest.raises(ApprovalStateError, match="expired"):
        store.consume(record.id)


def test_unknown_approval_raises_not_found(tmp_path):
    store = make_store(tmp_path)

    with pytest.raises(ApprovalNotFoundError):
        store.decide("missing", approved=True)
    with pytest.raises(ApprovalNotFoundError):
        store.consume("missing")


def test_list_for_session_is_scoped_and_ordered(tmp_path):
    store = make_store(tmp_path)
    first = create_pending(store)
    second = store.create(
        session_id="s1",
        trace_id="t1",
        tool_call_id="call-2",
        tool_name="fs_write",
        arguments={"path": "b.txt", "content": "x"},
    )
    other = store.create(
        session_id="s2",
        trace_id="t2",
        tool_call_id="call-3",
        tool_name="fs_write",
        arguments={"path": "c.txt", "content": "y"},
    )

    records = store.list_for_session("s1")

    assert [record.id for record in records] == [first.id, second.id]
    assert all(record.id != other.id for record in records)
    assert records[0].to_dict()["arguments"] == {
        "path": "notes.txt",
        "content": "hello",
    }
