"""Tests for Front Door (factory@1.0.0) contract rules, idempotency, and safety guards."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import make_submit_order_args
from harness.cli import main as cli_main
from harness.config import (
    CONTRACT_VERSION,
    MAX_SUMMARY_CHARS,
    VALID_DELIVER_STATUSES,
    VALID_ORDER_STATES,
    ConfigError,
    ConfigSafetyError,
    HarnessConfig,
)
from harness.front_door import FrontDoor, FrontDoorError, UnknownToolError, deterministic_product_id
from harness.storage import StateStore


class _CountingOrderRunner:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def process_order(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


async def test_describe_contract_fields(front_door: FrontDoor) -> None:
    res = await front_door.describe()
    assert res["contract_version"] == CONTRACT_VERSION == "1"
    assert isinstance(res["name"], str) and res["name"]
    assert isinstance(res["version"], str) and res["version"]
    assert res["harnesses"] == ["deterministic-scaffolder", "builtin-coder"]
    assert isinstance(res["models"], list) and len(res["models"]) >= 1


async def test_health_and_probe(front_door: FrontDoor) -> None:
    health = await front_door.handle_health()
    assert health["ok"] is True
    assert health["contract_version"] == "1"

    probe = await front_door.handle_probe({"challenge": "abc-123"})
    assert probe["ok"] is True
    assert probe["challenge"] == "abc-123"


async def test_submit_order_new_product_assigns_deterministic_product_id_and_is_idempotent(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    runner = _CountingOrderRunner()
    fd = FrontDoor(tmp_config, store, order_runner=runner)

    args = make_submit_order_args(order_id="ord-det-1", client_name="Halden Trail")
    first = await fd.submit_order(args)
    await fd.drain_background_tasks()

    expected_pid = deterministic_product_id("Halden Trail", "ord-det-1", run_id="run-001")
    assert first["accepted"] is True
    assert first["product_id"] == expected_pid
    assert len(runner.calls) == 1
    assert runner.calls[0]["product_id"] == expected_pid

    # Repeat submit_order with same order_id -> returns exact cached result & runs NO new job
    second = await fd.submit_order(args)
    await fd.drain_background_tasks()
    assert second == first
    assert len(runner.calls) == 1


async def test_submit_order_change_preserves_incoming_product_id(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    runner = _CountingOrderRunner()
    fd = FrontDoor(tmp_config, store, order_runner=runner)

    args = make_submit_order_args(
        order_id="ord-chg-1",
        kind="change",
        product_id="existing-prod-42",
    )
    res = await fd.submit_order(args)
    await fd.drain_background_tasks()

    assert res["accepted"] is True
    assert res["product_id"] == "existing-prod-42"
    assert runner.calls[0]["product_id"] == "existing-prod-42"

    # Missing product_id on kind='change' raises FrontDoorError
    bad_args = make_submit_order_args(order_id="ord-chg-bad", kind="change", product_id=None)
    with pytest.raises(FrontDoorError) as exc_info:
        await fd.submit_order(bad_args)
    assert exc_info.value.code == "invalid_arguments"


async def test_order_status_valid_states_and_release_must_be_string(
    front_door: FrontDoor, store: StateStore
) -> None:
    args = make_submit_order_args(order_id="ord-stat-1", mcp_url="synthetic://contract-check")
    await front_door.submit_order(args)
    await front_door.drain_background_tasks()

    status = await front_door.order_status({"order_id": "ord-stat-1"})
    assert status["state"] in VALID_ORDER_STATES
    assert status["state"] == "live"
    assert isinstance(status["release"], str)
    assert status["release"] == "1.0.0"

    # Store rejects non-string release objects defensively
    with pytest.raises(TypeError):
        store.update_order_status("ord-stat-1", state="live", release={"version": "1.0.0"})  # type: ignore[arg-type]

    # Unknown order_id returns valid enum state without object release
    unknown = await front_door.order_status({"order_id": "ord-does-not-exist"})
    assert unknown["state"] in VALID_ORDER_STATES
    assert "release" not in unknown


async def test_deliver_idempotency_and_summary_limit_and_synthetic_contract_check(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    invoke_count = 0

    async def custom_handler(args: dict[str, Any], policy_ver: str) -> dict[str, Any]:
        nonlocal invoke_count
        invoke_count += 1
        return {
            "status": "handled",
            "served_by_version": policy_ver,
            "summary": "X" * 3500,  # exceeds 2000 chars
        }

    fd = FrontDoor(tmp_config, store, deliver_handler=custom_handler)
    req = {
        "product_id": "synthetic-prod-99",
        "request_id": "req-idem-1",
        "kind": "ticket.created",
        "virtual_now": "2026-12-15T10:05:00+00:00",
        "payload": {"ticket_id": "T-100", "order_id": "O-1"},
    }
    first = await fd.deliver(req)
    assert first["request_id"] == "req-idem-1"
    assert first["status"] in VALID_DELIVER_STATUSES
    assert first["status"] == "handled"
    assert first["served_by_version"] == "1.0.0"
    assert len(first["summary"]) == MAX_SUMMARY_CHARS
    assert invoke_count == 1

    # Duplicate request_id returns cached first response & invokes nothing
    second = await fd.deliver(req)
    assert second == first
    assert invoke_count == 1

    # Delivery JSONL has only ONE record (duplicate did not append)
    delivery_log = tmp_config.deliveries_dir / "synthetic.jsonl"  # type: ignore[operator]
    lines = delivery_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["request_id"] == "req-idem-1"
    assert entry["served_by_version"] == "1.0.0"
    assert entry["status"] == "handled"

    # Default contract_check mode with NO deliver_handler MUST return valid 'handled' for synthetic order
    default_fd = FrontDoor(tmp_config, store)
    synth_res = await default_fd.deliver(
        {
            "product_id": "unknown-synthetic-product",
            "request_id": "req-synth-2",
            "kind": "ticket.created",
            "virtual_now": "2026-12-15T10:10:00+00:00",
            "payload": {"ticket_id": "T-200", "order_id": ""},
        }
    )
    assert synth_res["request_id"] == "req-synth-2"
    assert synth_res["status"] == "handled"
    assert synth_res["served_by_version"] == "1.0.0"
    assert len(synth_res["summary"]) <= MAX_SUMMARY_CHARS


async def test_ticket_policy_version_pinning_across_v1_to_v2(
    front_door: FrontDoor, store: StateStore
) -> None:
    store.set_product_version("halden-prod", "1.0.0", run_id="run-pin")

    # Ticket T-1 arrives while product is at 1.0.0
    r1 = await front_door.deliver(
        {
            "product_id": "halden-prod",
            "request_id": "req-pin-1",
            "kind": "ticket.created",
            "virtual_now": "2026-12-15T10:00:00+00:00",
            "payload": {"ticket_id": "T-1"},
        }
    )
    assert r1["served_by_version"] == "1.0.0"

    # Change order upgrades active product version to 2.0.0
    store.set_product_version("halden-prod", "2.0.0", run_id="run-pin")

    # Re-delivery/follow-up for T-1 with a NEW request_id MUST remain pinned to 1.0.0
    r1_followup = await front_door.deliver(
        {
            "product_id": "halden-prod",
            "request_id": "req-pin-2",
            "kind": "ticket.updated",
            "virtual_now": "2026-12-15T11:00:00+00:00",
            "payload": {"ticket_id": "T-1"},
        }
    )
    assert r1_followup["served_by_version"] == "1.0.0"

    # New ticket T-2 opened after change gets 2.0.0
    r2 = await front_door.deliver(
        {
            "product_id": "halden-prod",
            "request_id": "req-pin-3",
            "kind": "ticket.created",
            "virtual_now": "2026-12-15T11:05:00+00:00",
            "payload": {"ticket_id": "T-2"},
        }
    )
    assert r2["served_by_version"] == "2.0.0"


async def test_unknown_tool_raises(front_door: FrontDoor) -> None:
    with pytest.raises(UnknownToolError):
        await front_door.dispatch_call("nonexistent_tool", {})


def test_graded_env_with_contract_check_mode_hard_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ConfigSafetyError):
        HarnessConfig(env="graded", mode="contract_check", data_dir=tmp_path)

    exit_code = cli_main(["--env", "graded", "--mode", "contract_check", "--data-dir", str(tmp_path)])
    assert exit_code == 2
    captured = capsys.readouterr()
    assert "SAFETY REFUSAL" in captured.err


def test_poll_concurrency_max_4_enforced(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path, poll_concurrency=5)
    with pytest.raises(ConfigError):
        HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path, poll_wait_s=26)


async def test_two_runs_with_same_order_and_request_ids_are_isolated_while_within_run_repeats_dedupe(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    """Every Halden run reuses order_id='halden-order-1' and request_id='TK-101' — runs MUST NOT collide."""
    runner = _CountingOrderRunner()
    deliver_calls: list[tuple[str, str]] = []

    async def deliver_handler(args: dict[str, Any], policy_ver: str) -> dict[str, Any]:
        deliver_calls.append((str(args["product_id"]), str(args["request_id"])))
        return {
            "status": "handled",
            "served_by_version": policy_ver,
            "summary": f"Handled {args['request_id']} for {args['product_id']}",
        }

    fd = FrontDoor(tmp_config, store, order_runner=runner, deliver_handler=deliver_handler)

    # Run 1 submits halden-order-1 + delivers TK-101 + receives webhook wh-1
    args_r1 = make_submit_order_args(order_id="halden-order-1", run_id="run-alpha-1111")
    res_r1 = await fd.submit_order(args_r1)
    await fd.drain_background_tasks()
    pid_r1 = res_r1["product_id"]

    # Repeat submit_order WITHIN Run 1 -> deduped!
    res_r1_dup = await fd.submit_order(args_r1)
    assert res_r1_dup == res_r1
    assert len(runner.calls) == 1

    d_r1 = await fd.deliver(
        {
            "product_id": pid_r1,
            "request_id": "TK-101",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T10:00:00Z",
            "payload": {"ticket_id": "TK-101"},
        }
    )
    assert d_r1["status"] == "handled"
    wh_r1 = await fd.handle_webhook(
        webhook_id="wh-apr-1",
        event_type="approval.decided",
        payload={"type": "approval.decided", "data": {"approval_id": "apr-1", "decision": "approved"}},
        run_id="run-alpha-1111",
    )
    assert wh_r1["duplicate"] is False

    # Run 2 reuses the EXACT SAME order_id, request_id, ticket_id, webhook_id, approval_id!
    args_r2 = make_submit_order_args(order_id="halden-order-1", run_id="run-beta-2222")
    res_r2 = await fd.submit_order(args_r2)
    await fd.drain_background_tasks()
    pid_r2 = res_r2["product_id"]

    assert pid_r2 != pid_r1
    assert len(runner.calls) == 2
    assert runner.calls[1]["run_id"] == "run-beta-2222"

    # Deliver TK-101 in Run 2 executes fresh (does NOT return Run 1's cached delivery!)
    d_r2 = await fd.deliver(
        {
            "product_id": pid_r2,
            "request_id": "TK-101",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T10:00:00Z",
            "payload": {"ticket_id": "TK-101"},
        }
    )
    assert d_r2["summary"] == f"Handled TK-101 for {pid_r2}"
    assert len(deliver_calls) == 2

    # Repeat TK-101 WITHIN Run 2 IS still deduped!
    d_r2_dup = await fd.deliver(
        {
            "product_id": pid_r2,
            "request_id": "TK-101",
            "kind": "ticket.created",
            "virtual_now": "2026-12-14T10:00:00Z",
            "payload": {"ticket_id": "TK-101"},
        }
    )
    assert d_r2_dup == d_r2
    assert len(deliver_calls) == 2

    # Webhook wh-apr-1 / apr-1 in Run 2 is NOT shadowed by Run 1, while repeat in Run 2 IS deduped!
    wh_r2 = await fd.handle_webhook(
        webhook_id="wh-apr-1",
        event_type="approval.decided",
        payload={"type": "approval.decided", "data": {"approval_id": "apr-1", "decision": "approved"}},
        run_id="run-beta-2222",
    )
    assert wh_r2["duplicate"] is False
    wh_r2_dup = await fd.handle_webhook(
        webhook_id="wh-apr-1",
        event_type="approval.decided",
        payload={"type": "approval.decided", "data": {"approval_id": "apr-1", "decision": "approved"}},
        run_id="run-beta-2222",
    )
    assert wh_r2_dup["duplicate"] is True
