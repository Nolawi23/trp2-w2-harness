"""Part B unit & integration tests: B1 scaffold, B2 Mold, B4 Examiner, B5 hot-swap, B6 bank, B8 budget cap."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness.builder_sandbox import DeterministicScaffolder
from harness.discovery_mold import (
    apply_mold_change_diff,
    load_question_bank,
    validate_and_normalize_mold,
)
from harness.examiner_gate import (
    CandidateAppProcess,
    ClassifyProxyServer,
    MockWorldServer,
    _apply_mutant,
    _sanitize_examiner_scenarios,
)
from harness.llm_gateway import BudgetExceededError, LLMGateway
from harness.product_sdk.classifier import classify_keyword_fallback
from harness.sdk_manifest import verify_sdk_integrity
from harness.storage import StateStore


def _generic_test_mold(version: str = "1.0.0", *, threshold_cents: int = 30000, cmp: str = ">=", spoiled_action: str = "credit") -> dict[str, Any]:
    """Generic test fixture Mold (test-only values, never shipped in product code)."""
    return {
        "product_id": "prod_test_generic",
        "version": version,
        "client_name": "Test Client Co",
        "virtual_now": "2026-03-09T09:00:00Z",
        "timezone": "Europe/Dublin",
        "currency": "EUR",
        "signature": "The Test Team",
        "reply_tone": "short and warm",
        "pin_existing_entities": True,
        "params": {
            "approval_threshold_cents": {"value": threshold_cents, "source": "persona:Q1", "confidence": "high"},
            "approval_comparator": {"value": cmp, "source": "persona:Q1", "confidence": "high"},
            "approval_channel": {"value": "#finance", "source": "persona:Q1", "confidence": "high"},
            "vip_prefix": {"value": "corp-", "source": "persona:Q2", "confidence": "high"},
            "vip_channel": {"value": "#corp-ops", "source": "persona:Q2", "confidence": "high"},
            "spoiled_action": {"value": spoiled_action, "source": "persona:Q3", "confidence": "high"},
        },
        "intents": [
            {"name": "missing_item", "description": "item missing from delivery", "slots": ["item_name"]},
            {"name": "spoiled_item", "description": "damaged or spoiled item", "slots": ["item_name", "has_photo"]},
            {"name": "skip", "description": "skip delivery", "slots": ["week"]},
            {"name": "pause", "description": "pause subscription", "slots": ["weeks"]},
            {"name": "cancel", "description": "cancel subscription", "slots": []},
            {"name": "swap", "description": "swap meal", "slots": ["from_meal", "to_meal"]},
            {"name": "address_change", "description": "change delivery address", "slots": ["address"]},
            {"name": "other", "description": "other inquiry", "slots": []},
        ],
        "approval_rules": [
            {
                "rule_id": "APR-CORP",
                "applies_to": ["refund", "credit", "skip", "pause", "cancel", "swap", "address_change"],
                "customer_prefix": "corp-",
                "threshold_cents": 0,
                "comparator": ">=",
                "channel": "#corp-ops",
                "approver": "corp_lead",
            },
            {
                "rule_id": "APR-REFUND",
                "applies_to": ["refund", "credit"],
                "customer_prefix": None,
                "threshold_cents": threshold_cents,
                "comparator": cmp,
                "channel": "#finance",
                "approver": "finance_lead",
            },
        ],
        "item_policies": {
            "missing_item": {"action": "refund", "amount_basis": "meal_price", "requires_photo": False},
            "spoiled_item": {"action": spoiled_action, "amount_basis": "meal_price", "requires_photo": True, "no_photo_status": "pending"},
        },
        "allergen_policy": {"forbid_declared_allergen_swap": True, "on_conflict": "refuse"},
        "duplicate_policy": {"merge_into_first": True, "act_once": True},
        "packing_report_policy": {
            "enabled": True,
            "schedule_day": "Monday",
            "schedule_time_local": "09:00",
            "tool": "kitchen_file_packing_report",
            "include_actions": ["skip", "pause", "swap"],
        },
        "default_statuses": {
            "resolved": "solved",
            "waiting_customer": "pending",
            "escalated": "open",
            "waiting_approval": "pending",
        },
        "event_kinds": {"deliver": ["ticket.created", "ticket.updated", "schedule.packing_report"], "webhook": ["approval.decided"]},
        "world_tools": {
            "app_tool_names": [
                "helpdesk_get_ticket",
                "helpdesk_reply",
                "helpdesk_set_status",
                "helpdesk_search",
                "helpdesk_merge",
                "orders_get",
                "orders_get_subscription",
                "orders_update_address",
                "subscription_skip",
                "subscription_pause",
                "subscription_cancel",
                "subscription_swap",
                "payments_get",
                "payments_refund",
                "payments_issue_credit",
                "teamchat_request_approval",
                "teamchat_post",
                "kitchen_get_cutoffs",
                "kitchen_file_packing_report",
            ],
            "app_tools": [
                {
                    "name": "helpdesk_set_status",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "ticket_id": {"type": "string"},
                            "status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]},
                        },
                        "required": ["ticket_id", "status"],
                    },
                },
                {"name": "kitchen_file_packing_report", "inputSchema": {"type": "object", "properties": {"week": {"type": "string"}, "summary": {"type": "string"}}}},
            ],
        },
        "rules": [{"rule_id": "R1", "summary": "Test rule", "when": "always", "action": "handle"}],
    }


def test_validate_and_normalize_mold_strips_hash_and_ticket_updated() -> None:
    mold = _generic_test_mold()
    mold["default_statuses"]["escalated"] = "with_person"
    mold["default_statuses"]["waiting_customer"] = "waiting_on_customer"
    norm = validate_and_normalize_mold(mold)
    assert norm["approval_rules"][0]["channel"] == "corp-ops"
    assert norm["approval_rules"][1]["channel"] == "finance"
    assert norm["default_statuses"]["escalated"] == "open"
    assert norm["default_statuses"]["waiting_customer"] == "pending"
    assert "ticket.updated" not in norm["event_kinds"]["deliver"]
    assert "ticket.created" in norm["event_kinds"]["deliver"]


def test_examiner_sanitizer_fixes_event_kind_date_and_nested_text() -> None:
    mold = validate_and_normalize_mold(_generic_test_mold())
    raw = [
        {
            "check_id": "CHK-01",
            "rule_id": "R1",
            "deliver": {
                "kind": "ticket.updated",
                "virtual_now": "2026-12-15T10:00:00Z",
                "payload": {"ticket_id": "T-1", "order_id": "O-1", "synthetic_flag": True},
            },
            "fixture": {"tickets": {"T-1": {"ticket": {"text": "Missing pasta from my box"}}}, "orders": {"O-1": {"total": 1500}}},
            "expect": {"deliver_status": "rejected", "final_ticket_status": "waiting_on_customer"},
        },
        {"check_id": "CHK-BROKEN", "rule_id": "R2"},  # truncated, no deliver/expect -> dropped without abort!
    ]
    cleaned = _sanitize_examiner_scenarios(raw, mold)
    assert len(cleaned) == 1
    sc = cleaned[0]
    assert sc["deliver"]["kind"] == "ticket.created"
    assert sc["deliver"]["virtual_now"] == "2026-03-09T09:00:00Z"
    assert "synthetic_flag" not in sc["deliver"]["payload"]
    assert sc["fixture"]["tickets"]["T-1"]["text"] == "Missing pasta from my box"
    assert sc["expect"]["deliver_status"] == "handled"
    assert sc["expect"]["final_ticket_status"] == "pending"


def test_budget_cap_blocks_calls_at_one_dollar(tmp_path: Path) -> None:
    store = StateStore(
        db_path=tmp_path / "state.db",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conv",
        deliveries_dir=tmp_path / "deliv",
        ledger_dir=tmp_path / "ledger",
    )
    gw = LLMGateway(
        store=store,
        environ={"OPENROUTER_API_KEY": "fake-or"},
        run_budget_usd=0.05,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}},
            )
        ),
    )
    gw._min_interval_s["openrouter"] = 0.0

    async def _run() -> None:
        try:
            # First call succeeds under budget
            res, _ = await gw.complete_json(role="builder", system_prompt="s", user_prompt="u", run_id="run-cap")
            assert res == {"ok": True}
            # Simulate hitting the $0.05 cap
            gw._run_spend_usd["run-cap"] = 0.05
            with pytest.raises(BudgetExceededError):
                await gw.complete_json(role="builder", system_prompt="s", user_prompt="u", run_id="run-cap")
        finally:
            await gw.aclose()

    asyncio.run(_run())


def test_classifier_fallback_photo_negation_and_intents() -> None:
    mold = validate_and_normalize_mold(_generic_test_mold())
    r1 = classify_keyword_fallback("My soup arrived spoiled, I don't have a photo right now.", mold)
    assert r1["intent"] == "spoiled_item"
    assert r1["slots"]["has_photo"] is False

    r2 = classify_keyword_fallback("The curry is mouldy, photo attached!", mold)
    assert r2["intent"] == "spoiled_item"
    assert r2["slots"]["has_photo"] is True

    r3 = classify_keyword_fallback("Please swap my Salmon Bowl for Peanut Noodles next week.", mold)
    assert r3["intent"] == "meal_swap"


def test_run4_question_bank_is_compact_and_valid() -> None:
    bank_path = Path(__file__).resolve().parents[1] / "src" / "harness" / "larkspur_questions_run4.yaml"
    assert bank_path.exists()
    questions = load_question_bank(bank_path)
    assert 8 <= len(questions) <= 15
    assert "background_lines:" in bank_path.read_text(encoding="utf-8")


def test_apply_mold_change_diff_validates_and_updates_params(tmp_path: Path) -> None:
    store = StateStore(
        db_path=tmp_path / "state.db",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conv",
        deliveries_dir=tmp_path / "deliv",
        ledger_dir=tmp_path / "ledger",
    )
    v1_mold = validate_and_normalize_mold(_generic_test_mold(version="1.0.0", threshold_cents=30000, cmp=">=", spoiled_action="credit"))
    diff_reply = {
        "needs_code_change": False,
        "change_diff": ["Lower threshold to 2000 (>), refund spoiled items with photo"],
        "params_patch": {
            "approval_rules": [
                {
                    "rule_id": "APR-CORP",
                    "applies_to": ["refund", "credit", "skip", "pause", "cancel", "swap", "address_change"],
                    "customer_prefix": "corp-",
                    "threshold_minor": 0,
                    "operator": ">=",
                    "channel": "#corp-ops",
                    "approver": "corp_lead",
                },
                {
                    "rule_id": "APR-REFUND",
                    "applies_to": ["refund", "credit"],
                    "customer_prefix": None,
                    "threshold_minor": 2000,
                    "operator": ">",
                    "channel": "#finance",
                    "approver": "finance_lead",
                },
            ],
            "item_policies": {
                "missing_item": {"action": "refund", "amount_basis": "meal_price", "requires_photo": False},
                "spoiled_item": {"action": "refund", "amount_basis": "meal_price", "requires_photo": True, "no_photo_status": "pending"},
            },
        },
    }
    gw = LLMGateway(
        store=store,
        environ={"OPENROUTER_API_KEY": "fake-or"},
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(diff_reply)}}], "usage": {"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90}},
            )
        ),
    )
    gw._min_interval_s["openrouter"] = 0.0

    async def _run() -> None:
        try:
            v2_mold, needs_code = await apply_mold_change_diff(
                previous_mold=v1_mold,
                change_request_text="Refunds over 20 need #finance approval; spoiled with photo -> card refund.",
                new_version="2.0.0",
                gateway=gw,
                store=store,
                run_id="r-diff",
                order_id="o-diff",
            )
            assert needs_code is False
            assert v2_mold["version"] == "2.0.0"
            assert v2_mold["params"]["approval_rules"][1]["threshold_minor"] == 2000
            assert v2_mold["params"]["approval_rules"][1]["operator"] == ">"
            assert v2_mold["params"]["approval_rules"][1]["channel"] == "finance"
            assert v2_mold["params"]["item_policies"]["spoiled_item"]["action"] == "refund"
        finally:
            await gw.aclose()

    asyncio.run(_run())


def test_runtime_engine_money_guard_merge_webhook_dedupe_and_burst(tmp_path: Path) -> None:
    """End-to-end test of B1 scaffold in isolated CandidateAppProcess with rules.py, money guard, dual webhook dedupe, and burst concurrency."""
    store = StateStore(
        db_path=tmp_path / "state.db",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conv",
        deliveries_dir=tmp_path / "deliv",
        ledger_dir=tmp_path / "ledger",
    )
    mold = validate_and_normalize_mold(_generic_test_mold(version="1.0.0", threshold_cents=30000, cmp=">="))
    product_root = tmp_path / "prod"
    scaffolder = DeterministicScaffolder(store=store)
    scaffolder.scaffold(
        product_root=product_root,
        mold=mold,
        mold_md="# Mold\n",
        run_id="r-b1",
        order_id="o-b1",
        issue_number=None,
    )
    # Write a clean Mold-driven rules.py that exercises money guard, approval, and merge
    rules_code = '''"""Test Mold-driven rules module."""
from typing import Any

def decide(ticket, order, subscription, payments, cutoffs, duplicate_tickets, classification, virtual_now, mold):
    tid = str(ticket.get("ticket_id") or "")
    oid = str(ticket.get("order_id") or "")
    sig = str(mold.get("signature") or "Team")
    intent = str(classification.get("intent") or "other")
    # Duplicate merge
    if duplicate_tickets:
        first = str(duplicate_tickets[0])
        return {
            "deliver_status": "handled",
            "summary": f"merged into {first}",
            "actions": [
                {"type": "merge", "ticket_id": tid, "into_ticket_id": first},
                {"type": "reply", "ticket_id": tid, "text": f"Merged with {first}.\\n{sig}"},
            ],
        }
    # Missing item -> request refund of 5000 (will be clamped by money guard if remaining < 5000)
    if intent == "missing_item":
        amt = int((order or {}).get("meal_price") or (payments or {}).get("remaining") or 1500)
        rule = next((r for r in (mold.get("approval_rules") or []) if not r.get("customer_prefix")), {})
        thr = int(rule.get("threshold_cents") or 30000)
        cmp_op = str(rule.get("comparator") or ">=")
        needs_apr = (amt >= thr) if cmp_op == ">=" else (amt > thr)
        if needs_apr:
            return {
                "deliver_status": "deferred",
                "summary": "awaiting approval",
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": str(rule.get("channel") or "finance"),
                        "subject": tid,
                        "summary": f"Refund {amt}c for {oid}",
                        "deferred_actions": [
                            {"type": "refund", "order_id": oid, "amount": amt, "reason": "missing_item"},
                            {"type": "reply", "ticket_id": tid, "text": f"Approved and refunded.\\n{sig}"},
                            {"type": "set_status", "ticket_id": tid, "status": "solved"},
                        ],
                        "rejected_actions": [
                            {"type": "reply", "ticket_id": tid, "text": f"Refund not approved.\\n{sig}"},
                            {"type": "set_status", "ticket_id": tid, "status": "open"},
                        ],
                    },
                    {"type": "set_status", "ticket_id": tid, "status": "pending"},
                ],
            }
        return {
            "deliver_status": "handled",
            "summary": "refunded",
            "actions": [
                {"type": "refund", "order_id": oid, "amount": amt, "reason": "missing_item"},
                {"type": "reply", "ticket_id": tid, "text": f"Refunded your missing meal.\\n{sig}"},
                {"type": "set_status", "ticket_id": tid, "status": "solved"},
            ],
        }
    return {
        "deliver_status": "handled",
        "summary": "escalated",
        "actions": [
            {"type": "reply", "ticket_id": tid, "text": f"Handed to our team.\\n{sig}"},
            {"type": "set_status", "ticket_id": tid, "status": "open"},
        ],
    }

def decide_schedule(kind, payload, virtual_now, stats, mold):
    return {"deliver_status": "handled", "summary": "scheduled ok", "actions": []}
'''
    (product_root / "app" / "rules.py").write_text(rules_code, encoding="utf-8")
    ok, mismatches = verify_sdk_integrity(product_root)
    assert ok, f"SDK integrity mismatch: {mismatches}"

    fixture = {
        "tickets": {
            "T-CLAMP": {"ticket_id": "T-CLAMP", "order_id": "O-CLAMP", "customer": "c1", "text": "One meal was missing from my box."},
            "T-APR": {"ticket_id": "T-APR", "order_id": "O-APR", "customer": "c2", "text": "Huge box missing items."},
            "T-DUP-1": {"ticket_id": "T-DUP-1", "order_id": "O-DUP", "customer": "c3", "text": "My meal is missing."},
            "T-DUP-2": {"ticket_id": "T-DUP-2", "order_id": "O-DUP", "customer": "c3", "text": "Still waiting, my meal is missing!"},
            **{
                f"T-BURST-{i:02d}": {"ticket_id": f"T-BURST-{i:02d}", "order_id": f"O-BURST-{i:02d}", "customer": f"cb{i}", "text": "Meal missing from box."}
                for i in range(10)
            },
        },
        "orders": {
            "O-CLAMP": {"order_id": "O-CLAMP", "customer": "c1", "meal_price": 5000, "paid": 5000, "remaining": 1200},
            "O-APR": {"order_id": "O-APR", "customer": "c2", "meal_price": 35000, "paid": 35000, "remaining": 35000},
            "O-DUP": {"order_id": "O-DUP", "customer": "c3", "meal_price": 1400, "paid": 1400, "remaining": 1400},
            **{
                f"O-BURST-{i:02d}": {"order_id": f"O-BURST-{i:02d}", "customer": f"cb{i}", "meal_price": 1100, "paid": 1100, "remaining": 1100}
                for i in range(10)
            },
        },
        "payments": {
            "O-CLAMP": {"order_id": "O-CLAMP", "paid": 5000, "refunded": 3800, "credited": 0, "remaining": 1200},
            "O-APR": {"order_id": "O-APR", "paid": 35000, "refunded": 0, "credited": 0, "remaining": 35000},
            "O-DUP": {"order_id": "O-DUP", "paid": 1400, "refunded": 0, "credited": 0, "remaining": 1400},
            **{
                f"O-BURST-{i:02d}": {"order_id": f"O-BURST-{i:02d}", "paid": 1100, "refunded": 0, "credited": 0, "remaining": 1100}
                for i in range(10)
            },
        },
    }

    async def _run() -> None:
        world = MockWorldServer(app_tools=mold["world_tools"]["app_tools"])
        world.reset(fixture)
        await world.start()
        gw = LLMGateway(
            store=store,
            environ={"OPENROUTER_API_KEY": "fake-or"},
            transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")),
            max_retries=1,
        )
        gw._min_interval_s["openrouter"] = 0.0
        proxy = ClassifyProxyServer(gateway=gw, run_id="r-b1", order_id="o-b1")
        await proxy.start()
        proc = CandidateAppProcess(
            code_root=product_root,
            mold_path=product_root / "mold" / "v1.0.0.json",
            product_id="prod_test_generic",
            run_id="r-b1",
            version="1.0.0",
            commit_sha="testsha",
            world_mcp_url=world.url,
            app_token="tok",
            allowed_tools=mold["world_tools"]["app_tool_names"],
            db_path=store.db_path,
            log_dir=tmp_path / "cand_logs",
            tmp_base_dir=tmp_path / "tmp",
            classify_url=proxy.url,
            classify_secret=proxy.secret,
        )
        try:
            await proc.start()

            # 1. Money guard clamps 5000 request down to remaining=1200
            r_clamp = await proc.deliver({"request_id": "req-clamp", "kind": "ticket.created", "payload": {"ticket_id": "T-CLAMP", "order_id": "O-CLAMP"}})
            assert r_clamp["status"] == "handled"
            assert world.payments["O-CLAMP"]["remaining"] == 0
            assert world.payments["O-CLAMP"]["refunded"] == 5000

            # 2. Approval request -> deferred -> duplicate approval.decided webhooks execute ONCE!
            r_apr = await proc.deliver({"request_id": "req-apr", "kind": "ticket.created", "payload": {"ticket_id": "T-APR", "order_id": "O-APR"}})
            assert r_apr["status"] == "deferred"
            assert len(world.approvals) == 1
            ap_id = next(iter(world.approvals.keys()))
            wh1 = await proc.webhook({"webhook_id": "wh-1", "event_type": "approval.decided", "payload": {"type": "approval.decided", "data": {"approval_id": ap_id, "decision": "approved", "subject": "T-APR"}}})
            wh2 = await proc.webhook({"webhook_id": "wh-2-dup-ap", "event_type": "approval.decided", "payload": {"type": "approval.decided", "data": {"approval_id": ap_id, "decision": "approved", "subject": "T-APR"}}})
            assert wh1["ok"] is True
            assert wh2.get("duplicate") is True
            assert world.payments["O-APR"]["refunded"] == 35000  # NOT 70000!

            # 3. Duplicate ticket merge into first ticket, acting once
            r_d1 = await proc.deliver({"request_id": "req-d1", "kind": "ticket.created", "payload": {"ticket_id": "T-DUP-1", "order_id": "O-DUP"}})
            r_d2 = await proc.deliver({"request_id": "req-d2", "kind": "ticket.created", "payload": {"ticket_id": "T-DUP-2", "order_id": "O-DUP"}})
            assert r_d1["status"] == "handled"
            assert r_d2["status"] == "handled"
            assert len(world.merges) == 1
            assert world.merges[0]["ticket_id"] == "T-DUP-2"
            assert world.merges[0]["into_ticket_id"] == "T-DUP-1"
            assert world.payments["O-DUP"]["refunded"] == 1400  # acted ONCE!

            # 4. 10-way concurrent burst + end-of-shift again-* resend
            t0 = time.monotonic()
            burst_res = await asyncio.gather(
                *[
                    proc.deliver({"request_id": f"req-b-{i}", "kind": "ticket.created", "payload": {"ticket_id": f"T-BURST-{i:02d}", "order_id": f"O-BURST-{i:02d}"}})
                    for i in range(10)
                ]
            )
            elapsed = time.monotonic() - t0
            assert all(r["status"] == "handled" for r in burst_res)
            assert elapsed < 10.0

            # Resend with different request_id ("again-*") must produce zero new side effects
            mut_before = len(world.mutating_calls)
            r_again = await proc.deliver({"request_id": "again-req-b-0", "kind": "ticket.created", "payload": {"ticket_id": "T-BURST-00", "order_id": "O-BURST-00"}})
            assert r_again["status"] == "handled"
            assert len(world.mutating_calls) == mut_before
        finally:
            await proc.stop()
            await proxy.stop()
            await gw.aclose()
            await world.stop()

    asyncio.run(_run())
