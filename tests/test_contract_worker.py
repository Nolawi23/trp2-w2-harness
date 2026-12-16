"""Tests for ContractCheckOrderWorker: https:// guard, dynamic tools/list, mark_build_complete, report_change_live."""

from __future__ import annotations

import json
from typing import Any

from conftest import MockMCPServer, make_submit_order_args
from harness.config import HarnessConfig
from harness.contract_worker import ContractCheckOrderWorker
from harness.front_door import FrontDoor
from harness.storage import StateStore


async def test_synthetic_world_url_makes_zero_network_calls(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    server = MockMCPServer(tool_handler=lambda n, a, h: {"unexpected": True})
    worker = ContractCheckOrderWorker(tmp_config, store, world_transport=server.transport())
    fd = FrontDoor(tmp_config, store, order_runner=worker)

    args = make_submit_order_args(
        order_id="ord-synth-1",
        run_id="run-synth",
        mcp_url="http://synthetic.local/mcp",
    )
    submit_res = await fd.submit_order(args)
    await fd.drain_background_tasks()

    # Guard prevented ANY outbound request
    assert len(server.requests) == 0

    status = await fd.order_status({"order_id": "ord-synth-1"})
    assert status["state"] == "live"
    assert status["release"] == "1.0.0"

    # Synthetic deliver succeeds with status=handled
    deliver_res = await fd.deliver(
        {
            "product_id": submit_res["product_id"],
            "request_id": "req-synth-1",
            "kind": "ticket.created",
            "virtual_now": "2026-12-15T10:15:00+00:00",
            "payload": {"ticket_id": "T-synth"},
        }
    )
    assert deliver_res["status"] == "handled"
    assert deliver_res["served_by_version"] == "1.0.0"


async def test_real_https_world_new_product_and_change_lifecycle(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    tool_calls: list[tuple[str, dict[str, Any], str]] = []

    def world_handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        tool_calls.append((name, args, headers.get("authorization", "")))
        if name == "view":
            return {"brief": "Halden Trail support", "phase": "build", "people": []}
        if name == "mark_build_complete":
            return {
                "order_id": args["order_id"],
                "product_id": args["release"]["product_id"],
                "version": args["release"]["version"],
                "seq": 1,
                "repeat": False,
            }
        if name == "report_change_live":
            return {
                "order_id": args["order_id"],
                "version": args["version"],
                "seq": 2,
            }
        return {"ok": True}

    server = MockMCPServer(
        tools=[
            {"name": "view", "description": "Inspect world brief", "inputSchema": {"type": "object"}},
            {
                "name": "mark_build_complete",
                "description": "Report release ready",
                "inputSchema": {"type": "object"},
            },
            {
                "name": "report_change_live",
                "description": "Report change live",
                "inputSchema": {"type": "object"},
            },
        ],
        tool_handler=world_handler,
    )

    worker = ContractCheckOrderWorker(tmp_config, store, world_transport=server.transport())
    fd = FrontDoor(tmp_config, store, order_runner=worker)

    # 1. new_product order against https:// world URL
    new_args = make_submit_order_args(
        order_id="ord-live-1",
        run_id="run-live-1",
        kind="new_product",
        mcp_url="https://simhours.10academy.org/api/mcp/runs/run-live-1",
    )
    submit_res = await fd.submit_order(new_args)
    await fd.drain_background_tasks()

    assigned_pid = submit_res["product_id"]
    status1 = await fd.order_status({"order_id": "ord-live-1"})
    assert status1["state"] == "live"
    assert status1["release"] == "1.0.0"

    # Verify tools/list was called for BOTH factory_token and app_token
    list_reqs = [r for r in server.requests if r["body"]["method"] == "tools/list"]
    assert len(list_reqs) == 2

    # Verify mark_build_complete got exact same product_id and omitted webhook_url & endpoints
    mbc_calls = [(n, a) for n, a, _ in tool_calls if n == "mark_build_complete"]
    assert len(mbc_calls) == 1
    mbc_args = mbc_calls[0][1]
    assert mbc_args["order_id"] == "ord-live-1"
    assert mbc_args["release"]["product_id"] == assigned_pid
    assert mbc_args["release"]["version"] == "1.0.0"
    assert "webhook_url" not in mbc_args["release"]
    assert "endpoints" not in mbc_args["release"]

    # 2. change order preserving product_id calls report_change_live
    change_args = make_submit_order_args(
        order_id="ord-live-2",
        run_id="run-live-1",
        kind="change",
        product_id=assigned_pid,
        mcp_url="https://simhours.10academy.org/api/mcp/runs/run-live-1",
    )
    change_res = await fd.submit_order(change_args)
    await fd.drain_background_tasks()

    assert change_res["product_id"] == assigned_pid
    status2 = await fd.order_status({"order_id": "ord-live-2"})
    assert status2["state"] == "live"
    assert status2["release"] == "2.0.0"

    rcl_calls = [(n, a) for n, a, _ in tool_calls if n == "report_change_live"]
    assert len(rcl_calls) == 1
    assert rcl_calls[0][1] == {"order_id": "ord-live-2", "version": "2.0.0"}
    assert "endpoints" not in rcl_calls[0][1]

    # Verify ledger logged world_discovery, world_view, mark_build_complete, report_change_live
    # AND zero tokens leaked into ledger or world-tools snapshot
    ledger_path = tmp_config.ledger_dir / "run-live-1.jsonl"  # type: ignore[operator]
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert "factorysig12345" not in ledger_text
    assert "appsig12345678" not in ledger_text
    assert "whsec_supersecret" not in ledger_text

    stages = [json.loads(line)["stage"] for line in ledger_text.strip().splitlines()]
    assert "world_discovery" in stages
    assert "world_view" in stages
    assert "mark_build_complete" in stages
    assert "report_change_live" in stages


async def test_world_failure_is_logged_in_ledger_and_marks_order_failed(
    tmp_config: HarnessConfig, store: StateStore
) -> None:
    def failing_handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        if name == "mark_build_complete":
            return {
                "__mcp_raw_result__": True,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "invalid_release with Bearer secret123"}],
                },
            }
        return {"brief": "ok"}

    server = MockMCPServer(
        tools=[{"name": "view"}, {"name": "mark_build_complete"}],
        tool_handler=failing_handler,
    )
    worker = ContractCheckOrderWorker(tmp_config, store, world_transport=server.transport())
    fd = FrontDoor(tmp_config, store, order_runner=worker)

    args = make_submit_order_args(
        order_id="ord-fail-1",
        run_id="run-fail-1",
        mcp_url="https://simhours.10academy.org/api/mcp/runs/run-fail-1",
    )
    await fd.submit_order(args)
    await fd.drain_background_tasks()

    status = await fd.order_status({"order_id": "ord-fail-1"})
    assert status["state"] == "failed"

    ledger_path = tmp_config.ledger_dir / "run-fail-1.jsonl"  # type: ignore[operator]
    raw_ledger = ledger_path.read_text(encoding="utf-8")
    assert "secret123" not in raw_ledger
    records = [json.loads(line) for line in raw_ledger.strip().splitlines()]
    failed_entries = [r for r in records if r["status"] == "failed"]
    assert len(failed_entries) == 1
    assert failed_entries[0]["stage"] == "mark_build_complete"
