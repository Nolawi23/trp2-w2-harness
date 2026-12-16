"""End-to-end test exercising all 11 Check contract rules and Relay envelope variants."""

from __future__ import annotations

from typing import Any

from conftest import MockMCPServer, make_submit_order_args
from harness.config import VALID_DELIVER_STATUSES, VALID_ORDER_STATES, HarnessConfig
from harness.contract_worker import ContractCheckOrderWorker
from harness.front_door import FrontDoor
from harness.relay import RelayWorker, extract_call_request, extract_webhook_request
from harness.storage import StateStore


def test_relay_envelope_extractors_handle_variant_shapes() -> None:
    assert extract_call_request({"tool": "describe", "input": {}}) == ("describe", {})
    assert extract_call_request({"name": "order_status", "arguments": {"order_id": "o1"}}) == (
        "order_status",
        {"order_id": "o1"},
    )
    assert extract_call_request(
        {"call": {"tool": "deliver", "args": {"request_id": "r1"}}}
    ) == ("deliver", {"request_id": "r1"})
    assert extract_call_request(
        {"payload": {"tool": "describe", "arguments": {"x": 1}}}
    ) == ("describe", {"x": 1})

    wh_id, ev_type, payload, run_id = extract_webhook_request(
        {
            "message_id": "m-9",
            "kind": "webhook",
            "headers": {"Webhook-Id": "wh-case-1"},
            "body": '{"type":"refund.settled","run_id":"run-9","data":{"refund_id":"rf-1"}}',
        },
        "m-9",
    )
    assert wh_id == "wh-case-1"
    assert ev_type == "refund.settled"
    assert payload["data"]["refund_id"] == "rf-1"
    assert run_id == "run-9"


async def test_full_11_check_contract_sequence_over_relay(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    """Simulates the complete Check health + Check contract sequence over Relay."""
    world_requests: list[Any] = []
    world_server = MockMCPServer(
        tool_handler=lambda n, a, h: world_requests.append((n, a)) or {}
    )
    order_worker = ContractCheckOrderWorker(
        tmp_config, store, world_transport=world_server.transport()
    )
    fd = FrontDoor(tmp_config, store, order_runner=order_worker)

    synthetic_order = make_submit_order_args(
        order_id="cc-ord-1",
        run_id="cc-run-1",
        kind="new_product",
        client_name="Contract Client",
        mcp_url="synthetic://check-contract/world",
    )

    replies: dict[str, list[dict[str, Any]]] = {}

    def relay_handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        if name == "endpoint_inbox_ack":
            return {"acked": True}
        if name == "endpoint_reply":
            replies.setdefault(args["message_id"], []).append(args)
            return {"status": "accepted"}
        return {"item": None}

    relay_server = MockMCPServer(tool_handler=relay_handler)
    relay = RelayWorker(
        tmp_config,
        store,
        fd,
        relay_key="swrelay.v1.devkey",
        relay_transport=relay_server.transport(),
    )

    # 1. Health check
    await relay.handle_item({"message_id": "cc-1", "kind": "health"})
    assert replies["cc-1"][0]["output"]["ok"] is True

    # 2. Probe check
    await relay.handle_item({"message_id": "cc-2", "kind": "probe", "payload": {"echo": "ping"}})
    assert replies["cc-2"][0]["output"]["ok"] is True
    assert replies["cc-2"][0]["output"]["echo"] == "ping"

    # 3. Describe
    await relay.handle_item({"message_id": "cc-3", "kind": "call", "tool": "describe", "input": {}})
    desc = replies["cc-3"][0]["output"]
    assert desc["contract_version"] == "1"
    assert desc["harnesses"] == ["deterministic-scaffolder", "builtin-coder"]

    # 4. submit_order (new_product, synthetic URL)
    await relay.handle_item(
        {"message_id": "cc-4", "kind": "call", "tool": "submit_order", "input": synthetic_order}
    )
    await fd.drain_background_tasks()
    sub1 = replies["cc-4"][0]["output"]
    assert sub1["accepted"] is True
    assigned_pid = sub1["product_id"]
    assert assigned_pid
    assert len(world_requests) == 0  # synthetic URL guard held!

    # 5. submit_order idempotency (new message_id, same order_id)
    await relay.handle_item(
        {"message_id": "cc-5", "kind": "call", "tool": "submit_order", "input": synthetic_order}
    )
    assert replies["cc-5"][0]["output"] == sub1

    # 6. order_status (valid state + string release)
    await relay.handle_item(
        {
            "message_id": "cc-6",
            "kind": "call",
            "tool": "order_status",
            "input": {"order_id": "cc-ord-1"},
        }
    )
    st = replies["cc-6"][0]["output"]
    assert st["state"] in VALID_ORDER_STATES
    assert isinstance(st["release"], str)

    # 7. deliver (synthetic order -> handled)
    deliver_input = {
        "product_id": assigned_pid,
        "request_id": "cc-req-1",
        "kind": "ticket.created",
        "virtual_now": "2026-12-15T10:30:00+00:00",
        "payload": {"ticket_id": "T-cc-1", "order_id": ""},
    }
    await relay.handle_item(
        {"message_id": "cc-7", "kind": "call", "tool": "deliver", "input": deliver_input}
    )
    del1 = replies["cc-7"][0]["output"]
    assert del1["request_id"] == "cc-req-1"
    assert del1["status"] == "handled"
    assert del1["status"] in VALID_DELIVER_STATUSES
    assert len(del1["summary"]) <= 2000

    # 8. deliver idempotency (new message_id, same request_id)
    await relay.handle_item(
        {"message_id": "cc-8", "kind": "call", "tool": "deliver", "input": deliver_input}
    )
    assert replies["cc-8"][0]["output"] == del1

    # 9. submit_order change preserves product_id
    change_order = make_submit_order_args(
        order_id="cc-ord-2",
        run_id="cc-run-1",
        kind="change",
        client_name="Contract Client",
        product_id=assigned_pid,
        mcp_url="synthetic://check-contract/world",
    )
    await relay.handle_item(
        {"message_id": "cc-9", "kind": "call", "tool": "submit_order", "input": change_order}
    )
    await fd.drain_background_tasks()
    chg = replies["cc-9"][0]["output"]
    assert chg["accepted"] is True
    assert chg["product_id"] == assigned_pid

    # 10. Duplicate Relay message_id returns cached first output (never errors)
    await relay.handle_item(
        {"message_id": "cc-7", "kind": "call", "tool": "deliver", "input": deliver_input}
    )
    assert len(replies["cc-7"]) == 2
    assert replies["cc-7"][1]["output"] == replies["cc-7"][0]["output"]
    assert "error" not in replies["cc-7"][1]

    # 11. Webhook outbox persisted + deduped
    await relay.handle_item(
        {
            "message_id": "cc-11",
            "kind": "webhook",
            "headers": {"webhook-id": "cc-wh-1"},
            "payload": {
                "type": "approval.decided",
                "timestamp": "2026-12-15T10:35:00+00:00",
                "data": {"approval_id": "cc-apr-1", "decision": "approved"},
            },
        }
    )
    assert replies["cc-11"][0]["output"]["received"] is True
    assert replies["cc-11"][0]["output"]["duplicate"] is False

    await relay.aclose()
