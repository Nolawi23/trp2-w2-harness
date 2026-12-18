"""Tests for Practice Probe (read-only on practice copy via factory_token) and Safe Fallback release."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fake_halden_world import FakeHaldenWorld
from harness.builder_sandbox import DeterministicScaffolder
from harness.examiner_gate import CandidateAppProcess, MockWorldServer
from harness.practice_probe import is_read_only_service_tool, run_practice_probe
from harness.safe_fallback import build_safe_fallback_release
from harness.sdk_manifest import verify_sdk_integrity
from harness.storage import StateStore
from harness.world_client import WorldMCPClient


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def test_read_only_tool_classifier_blocks_mutating_and_control_tools() -> None:
    assert is_read_only_service_tool({"name": "helpdesk_get_ticket", "inputSchema": {"properties": {"ticket_id": {"type": "string"}}}})
    assert is_read_only_service_tool({"name": "payments_get_order", "inputSchema": {"properties": {"order_id": {"type": "string"}}}})
    assert is_read_only_service_tool({"name": "payments_find_orders", "inputSchema": {"properties": {"email": {"type": "string"}}}})
    assert is_read_only_service_tool({"name": "helpdesk_customer_returns", "inputSchema": {"properties": {"customer": {"type": "string"}, "days": {"type": "integer"}}}})
    assert is_read_only_service_tool({"name": "helpdesk_search", "inputSchema": {"properties": {"query": {"type": "string"}}}})

    # Mutating tools MUST be rejected
    for mut in (
        {"name": "payments_refund", "inputSchema": {"properties": {"idempotency_key": {"type": "string"}}}},
        {"name": "payments_credit", "inputSchema": {"properties": {"amount": {"type": "integer"}}}},
        {"name": "helpdesk_reply", "inputSchema": {"properties": {"ticket_id": {"type": "string"}}}},
        {"name": "helpdesk_set_status", "inputSchema": {"properties": {"ticket_id": {"type": "string"}}}},
        {"name": "teamchat_request_approval", "inputSchema": {"properties": {"channel": {"type": "string"}}}},
        {"name": "custom_get_but_idempotent", "inputSchema": {"properties": {"idempotency_key": {"type": "string"}}}},
    ):
        assert not is_read_only_service_tool(mut), f"Mutating tool wrongly allowed: {mut['name']}"

    # Control tools MUST be rejected
    for ctrl in ("mark_build_complete", "report_change_live", "ask_person", "practice_reset", "view"):
        assert not is_read_only_service_tool({"name": ctrl, "inputSchema": {"properties": {}}})


@pytest.mark.asyncio
async def test_practice_probe_calls_only_read_tools_on_practice_copy_with_factory_token(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    world = FakeHaldenWorld(wrap_inner_result=True)
    world.practice_tickets["PR-1"] = {
        "ticket_id": "PR-1",
        "text": "Sample return",
        "ticket": {"customer": "pc-1", "email": "p@ex.com", "order_id": "PO-1"},
    }
    world.practice_orders["PO-1"] = {
        "order_id": "PO-1",
        "customer": "pc-1",
        "email": "p@ex.com",
        "delivered_on": "2026-12-01",
        "lines": {"L1": {"line_id": "L1", "paid": 18000, "remaining": 18000, "parts": []}},
    }

    try:
        async with WorldMCPClient(
            mcp_url="https://simhours.10academy.org/api/mcp",
            factory_token=world.factory_token,
            app_token=world.app_token,
            transport=world.transport(),
        ) as wc:
            discovered = await wc.discover_tools()
            res = await run_practice_probe(
                world_client=wc,
                discovered=discovered,
                view_summary={"inbox": [{"ticket_id": "PR-1", "order_id": "PO-1"}]},
                store=store,
                run_id="probe-run-1",
                order_id="ord-1",
            )

        # Verify real nested shapes captured
        assert res["samples"]["helpdesk_get_ticket"]["ok"] is True
        assert res["samples"]["payments_get_order"]["ok"] is True
        order_sample = res["samples"]["payments_get_order"]["response_sample"]
        order_inner = order_sample.get("order") if isinstance(order_sample.get("order"), dict) else order_sample
        assert "L1" in order_inner["lines"]
        assert res["samples"]["helpdesk_customer_returns"]["ok"] is True

        # CRITICAL: Verify ZERO mutating calls happened and practice_reset ran!
        assert world.refunds == []
        assert world.credits == []
        assert world.replies == []
        assert world.notes == []
        assert world.status_updates == []
        assert world.approvals == {}
        assert world.practice_resets == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_safe_fallback_moves_zero_money_hands_to_person_and_logs_fallback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    world = MockWorldServer()
    await world.start()
    try:
        product_root = tmp_path / "products" / "fb-prod"
        mold = {
            "product_id": "fb-prod",
            "version": "1.0.0",
            "client_name": "Fallback Test",
            "world_tools": {
                "app_tool_names": [
                    "helpdesk_get_ticket",
                    "helpdesk_note",
                    "helpdesk_set_status",
                    "payments_refund",
                    "teamchat_request_approval",
                ],
                "app_tools": [
                    {"name": "helpdesk_note", "inputSchema": {"properties": {"ticket_id": {}, "text": {}, "idempotency_key": {}}}},
                    {
                        "name": "helpdesk_set_status",
                        "inputSchema": {
                            "properties": {
                                "ticket_id": {},
                                "status": {"enum": ["open", "waiting_on_customer", "with_person", "solved"]},
                                "idempotency_key": {},
                            }
                        },
                    },
                    {"name": "payments_refund", "inputSchema": {"properties": {}}},
                ],
            },
        }
        DeterministicScaffolder(store=store).scaffold(
            product_root=product_root, mold=mold, mold_md="# FB\n", run_id="r-fb", order_id="o-1"
        )
        fb = build_safe_fallback_release(
            product_root=product_root,
            mold=mold,
            run_id="r-fb",
            order_id="o-1",
            issue_number=1,
            failed_verdicts=[{"check_id": "CHK-1", "passed": False, "reason": "failed"}],
            store=store,
        )
        assert fb["status"] == "fallback"
        ok_sdk, mismatches = verify_sdk_integrity(product_root)
        assert ok_sdk and not mismatches

        # Verify ledger recorded status="fallback"
        ledger_lines = [
            json.loads(line)
            for line in (tmp_path / "ledger" / "r-fb.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(e["stage"] == "safe_fallback_v1.0.0" and e["status"] == "fallback" for e in ledger_lines)

        # Boot the fallback app in isolated sandbox and verify ZERO money + with_person escalation!
        app = CandidateAppProcess(
            code_root=product_root,
            mold_path=product_root / "mold" / "v1.0.0.json",
            product_id="fb-prod",
            run_id="r-fb",
            version="1.0.0",
            commit_sha=fb["commit_sha"],
            world_mcp_url=world.url,
            app_token="tok",
            allowed_tools=mold["world_tools"]["app_tool_names"],
            db_path=tmp_path / "state" / "fb.db",
            log_dir=tmp_path / "logs" / "candidate",
            tmp_base_dir=tmp_path / "tmp",
        )
        try:
            await app.start()
            res = await app.deliver(
                {
                    "product_id": "fb-prod",
                    "request_id": "TK-999",
                    "kind": "ticket.created",
                    "virtual_now": "2026-12-18T12:00:00Z",
                    "payload": {"ticket_id": "TK-999", "order_id": "O-999"},
                }
            )
            assert res["status"] == "handled"
            assert world.refund_total_cents == 0
            assert world.credit_total_cents == 0
            assert len(world.approvals) == 0
            assert world.ticket_statuses.get("TK-999") == "with_person"

            # Re-send under new request_id stays idempotent with zero extra writes
            calls_before = len(world.mutating_calls)
            res2 = await app.deliver(
                {
                    "product_id": "fb-prod",
                    "request_id": "again-TK-999",
                    "kind": "ticket.created",
                    "virtual_now": "2026-12-18T13:00:00Z",
                    "payload": {"ticket_id": "TK-999", "order_id": "O-999"},
                }
            )
            assert res2["status"] == "handled"
            assert len(world.mutating_calls) == calls_before
        finally:
            await app.stop()
    finally:
        await world.stop()
        store.close()
