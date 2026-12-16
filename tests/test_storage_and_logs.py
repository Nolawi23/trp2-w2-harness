"""Tests for SQLite WAL durability, webhook outbox dedupe, and JSONL logs."""

from __future__ import annotations

from harness.front_door import FrontDoor
from harness.storage import StateStore


def test_sqlite_wal_mode_enabled(store: StateStore) -> None:
    assert store.journal_mode() == "wal"


async def test_webhook_outbox_dedupes_webhook_id_and_approval_and_refund_ids(
    front_door: FrontDoor, store: StateStore
) -> None:
    # 1. First approval.decided webhook -> persisted
    r1 = await front_door.handle_webhook(
        webhook_id="wh-a-1",
        event_type="approval.decided",
        run_id="run-wh",
        payload={
            "type": "approval.decided",
            "timestamp": "2026-12-15T10:20:00+00:00",
            "data": {
                "approval_id": "apr-77",
                "subject": "Refund $220",
                "amount": 22000,
                "decision": "approved",
                "by": "Tomas",
            },
        },
    )
    assert r1["received"] is True
    assert r1["duplicate"] is False

    # 2. Retry with SAME webhook-id -> duplicate
    r2 = await front_door.handle_webhook(
        webhook_id="wh-a-1",
        event_type="approval.decided",
        run_id="run-wh",
        payload={
            "type": "approval.decided",
            "data": {"approval_id": "apr-77", "decision": "approved"},
        },
    )
    assert r2["duplicate"] is True
    assert r2["outbox_id"] == r1["outbox_id"]

    # 3. Re-send with NEW webhook-id but SAME approval_id -> STILL duplicate!
    r3 = await front_door.handle_webhook(
        webhook_id="wh-a-2-new",
        event_type="approval.decided",
        run_id="run-wh",
        payload={
            "type": "approval.decided",
            "data": {"approval_id": "apr-77", "decision": "approved"},
        },
    )
    assert r3["duplicate"] is True
    assert r3["outbox_id"] == r1["outbox_id"]

    # 4. Refund webhook dedupes on refund_id across different webhook-ids
    rf1 = await front_door.handle_webhook(
        webhook_id="wh-r-1",
        event_type="refund.settled",
        run_id="run-wh",
        payload={
            "type": "refund.settled",
            "data": {"refund_id": "ref-99", "order_id": "ord-1", "amount": 5000, "status": "settled"},
        },
    )
    assert rf1["duplicate"] is False

    rf2 = await front_door.handle_webhook(
        webhook_id="wh-r-2-new",
        event_type="refund.settled",
        run_id="run-wh",
        payload={
            "type": "refund.settled",
            "data": {"refund_id": "ref-99", "order_id": "ord-1", "amount": 5000, "status": "settled"},
        },
    )
    assert rf2["duplicate"] is True
    assert rf2["outbox_id"] == rf1["outbox_id"]

    # Exactly 2 durable outbox rows exist (1 approval + 1 refund)
    pending = store.list_pending_webhooks()
    assert len(pending) == 2
    store.mark_webhook_processed(pending[0].id)
    assert len(store.list_pending_webhooks()) == 1
