"""Tests for Relay transport loop: all 4 kinds, message_id dedupe, concurrency, redaction, 64 KiB/NUL safety."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from conftest import MockMCPServer, make_submit_order_args
from harness.config import MAX_REPLY_BYTES, HarnessConfig
from harness.front_door import FrontDoor
from harness.redaction import sanitize_relay_output
from harness.relay import RelayWorker
from harness.storage import StateStore


async def test_relay_handles_all_4_kinds_and_dedupes_message_id(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    deliver_calls = 0

    async def counting_deliver(args: dict[str, Any], ver: str) -> dict[str, Any]:
        nonlocal deliver_calls
        deliver_calls += 1
        return {"status": "handled", "served_by_version": ver, "summary": f"call #{deliver_calls}"}

    fd = FrontDoor(tmp_config, store, deliver_handler=counting_deliver)

    order_args = make_submit_order_args(
        order_id="ord-relay-1",
        run_id="run-relay-1",
        mcp_url="http://synthetic.invalid/mcp",
    )
    inbox_items: list[dict[str, Any] | None] = [
        {"message_id": "msg-health-1", "kind": "health"},
        {"message_id": "msg-probe-1", "kind": "probe", "payload": {"nonce": "n-42"}},
        {"message_id": "msg-desc-1", "kind": "call", "tool": "describe", "input": {}},
        {"message_id": "msg-sub-1", "kind": "call", "tool": "submit_order", "input": order_args},
        {
            "message_id": "msg-del-1",
            "kind": "call",
            "tool": "deliver",
            "input": {
                "product_id": "p-1",
                "request_id": "req-r-1",
                "kind": "ticket.created",
                "virtual_now": "2026-12-15T10:00:00+00:00",
                "payload": {"ticket_id": "T-9"},
            },
        },
        # Duplicate message_id re-offered after 30 s! Must return cached first output & NOT re-run
        {
            "message_id": "msg-del-1",
            "kind": "call",
            "tool": "deliver",
            "input": {
                "product_id": "p-1",
                "request_id": "req-r-1",
                "kind": "ticket.created",
                "virtual_now": "2026-12-15T10:00:00+00:00",
                "payload": {"ticket_id": "T-9"},
            },
        },
        {
            "message_id": "msg-wh-1",
            "kind": "webhook",
            "headers": {"webhook-id": "wh-001", "authorization": "Bearer swrelay.v1.secretabc"},
            "payload": {
                "type": "approval.decided",
                "timestamp": "2026-12-15T10:20:00+00:00",
                "data": {
                    "approval_id": "apr-101",
                    "subject": "Refund $180",
                    "amount": 18000,
                    "decision": "approved",
                    "by": "Rosa",
                },
            },
        },
        None,
    ]
    acked: list[str] = []
    replies: list[dict[str, Any]] = []

    def relay_handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        if name == "endpoint_inbox_next":
            assert args["wait_s"] == 20
            item = inbox_items.pop(0) if inbox_items else None
            return {"item": item}
        if name == "endpoint_inbox_ack":
            acked.append(args["message_id"])
            return {"acked": True}
        if name == "endpoint_reply":
            replies.append(args)
            return {"status": "accepted"}
        return {"ok": True}

    server = MockMCPServer(
        use_sse=True,
        tools=[
            {"name": "endpoint_inbox_next"},
            {"name": "endpoint_inbox_ack"},
            {"name": "endpoint_reply"},
            {"name": "run_webhook_send"},
        ],
        tool_handler=relay_handler,
    )

    worker = RelayWorker(
        tmp_config,
        store,
        fd,
        relay_key="swrelay.v1.supersecretkey999",
        relay_transport=server.transport(),
    )
    await worker.discover_relay_tools()
    while await worker.poll_once():
        pass
    await worker.aclose()

    assert len(acked) == 7
    assert deliver_calls == 1  # Duplicate message_id did NOT re-execute!

    by_id: dict[str, list[dict[str, Any]]] = {}
    for rep in replies:
        by_id.setdefault(rep["message_id"], []).append(rep)

    assert by_id["msg-health-1"][0]["output"]["ok"] is True
    assert by_id["msg-probe-1"][0]["output"]["nonce"] == "n-42"
    assert by_id["msg-desc-1"][0]["output"]["contract_version"] == "1"
    assert by_id["msg-sub-1"][0]["output"]["accepted"] is True
    assert len(by_id["msg-del-1"]) == 2
    assert by_id["msg-del-1"][0]["output"] == by_id["msg-del-1"][1]["output"]
    assert "error" not in by_id["msg-del-1"][1]
    assert by_id["msg-wh-1"][0]["output"]["received"] is True
    assert by_id["msg-wh-1"][0]["output"]["duplicate"] is False

    # Webhook was persisted durably in SQLite outbox
    pending = store.list_pending_webhooks()
    assert len(pending) == 1
    assert pending[0].webhook_id == "wh-001"
    assert pending[0].entity_key == "approval:apr-101"

    # Secret redaction check on relay-envelopes.jsonl
    env_log = (tmp_config.logs_dir / "relay-envelopes.jsonl").read_text(encoding="utf-8")  # type: ignore[operator]
    assert "swrelay.v1.supersecretkey999" not in env_log
    assert "swrelay.v1.secretabc" not in env_log
    assert "factorysig12345" not in env_log
    assert "whsec_supersecret" not in env_log


async def test_relay_dispatches_items_concurrently(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    started: list[str] = []
    both_started = asyncio.Event()

    async def slow_deliver(args: dict[str, Any], ver: str) -> dict[str, Any]:
        started.append(args["request_id"])
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        return {"status": "handled", "served_by_version": ver, "summary": "concurrent ok"}

    fd = FrontDoor(tmp_config, store, deliver_handler=slow_deliver)
    inbox_items: list[dict[str, Any] | None] = [
        {
            "message_id": "msg-c1",
            "kind": "call",
            "tool": "deliver",
            "input": {
                "product_id": "p1",
                "request_id": "req-c1",
                "kind": "ticket.created",
                "virtual_now": "2026-12-15T10:00:00+00:00",
                "payload": {},
            },
        },
        {
            "message_id": "msg-c2",
            "kind": "call",
            "tool": "deliver",
            "input": {
                "product_id": "p1",
                "request_id": "req-c2",
                "kind": "ticket.created",
                "virtual_now": "2026-12-15T10:00:01+00:00",
                "payload": {},
            },
        },
        None,
    ]
    replies: list[dict[str, Any]] = []

    def relay_handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        if name == "endpoint_inbox_next":
            return {"item": inbox_items.pop(0) if inbox_items else None}
        if name == "endpoint_inbox_ack":
            return {"acked": True}
        if name == "endpoint_reply":
            replies.append(args)
            return {"status": "accepted"}
        return {}

    server = MockMCPServer(tool_handler=relay_handler)
    worker = RelayWorker(
        tmp_config,
        store,
        fd,
        relay_key="swrelay.v1.test",
        relay_transport=server.transport(),
    )
    assert await worker.poll_once() is True
    assert await worker.poll_once() is True
    await worker.aclose()

    assert set(started) == {"req-c1", "req-c2"}
    assert len(replies) == 2


def test_sanitize_relay_output_strips_nul_and_enforces_64kib() -> None:
    huge = {
        "request_id": "req-1",
        "status": "handled",
        "served_by_version": "1.0.0",
        "summary": "bad\x00nul " + ("A" * 80_000),
    }
    cleaned = sanitize_relay_output(huge)
    serialized = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
    assert b"\x00" not in serialized
    assert len(serialized) <= MAX_REPLY_BYTES
    assert cleaned["request_id"] == "req-1"
    assert cleaned["status"] == "handled"
