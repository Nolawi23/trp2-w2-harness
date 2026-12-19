"""Examiner scenarios whose approval expectation contradicts the Mold are dropped and logged, never rewritten."""

from __future__ import annotations

import copy
from typing import Any

from harness.examiner_gate import _approval_contradiction, _sanitize_examiner_scenarios


def _mold() -> dict[str, Any]:
    # Generic test-only values.
    return {
        "virtual_now": "2026-03-09T09:00:00Z",
        "event_kinds": {"deliver": ["ticket.created"]},
        "params": {
            "approval_rules": [
                {"scope": "refund", "customer_prefix": None, "channel": "finance", "threshold_minor": 10000, "operator": ">="},
                {"scope": "refund|any_change_or_refund", "customer_prefix": "corp-", "channel": "corp-ops", "threshold_minor": 0},
            ],
            "item_policies": {"spoiled": {"requires_photo": True, "with_photo_action": "credit"}},
        },
    }


def _scenario(cid: str, customer: str, amount: int, expect: dict[str, Any], text: str = "An item was missing from my box.") -> dict[str, Any]:
    return {
        "check_id": cid,
        "fixture": {
            "tickets": {"TK": {"ticket_id": "TK", "text": text, "ticket": {"customer": customer, "order_id": "O"}}},
            "orders": {"O": {"order_id": "O", "customer": customer, "total": amount, "paid": amount, "remaining": amount}},
        },
        "deliver": {"request_id": f"REQ-{cid}", "kind": "ticket.created", "virtual_now": "2026-03-09T10:00:00Z", "payload": {"ticket_id": "TK", "order_id": "O"}},
        "followup_webhook": {"event_type": "approval.decided", "payload": {"type": "approval.decided", "data": {"decision": "approved"}}},
        "expect": {"refund_total_cents": amount, "credit_total_cents": 0, "final_ticket_status": "solved", **expect},
    }


def test_above_threshold_without_approval_is_dropped() -> None:
    sc = _scenario("A", "c1", 15000, {"deliver_status": "handled", "approval_requested": False})
    assert _approval_contradiction(sc, _mold())
    assert _sanitize_examiner_scenarios([sc], _mold()) == []


def test_prefix_customer_without_approval_is_dropped() -> None:
    sc = _scenario("B", "corp-9", 500, {"deliver_status": "handled", "approval_requested": False})
    assert _sanitize_examiner_scenarios([sc], _mold()) == []


def test_below_threshold_expecting_approval_is_dropped() -> None:
    sc = _scenario("C", "c1", 500, {"deliver_status": "deferred", "approval_requested": True})
    assert _approval_contradiction(sc, _mold())
    assert _sanitize_examiner_scenarios([sc], _mold()) == []


def test_consistent_scenarios_kept_and_expectations_unchanged() -> None:
    ok_auto = _scenario("D", "c1", 500, {"deliver_status": "handled", "approval_requested": False})
    ok_appr = _scenario("E", "c1", 10000, {"deliver_status": "deferred", "approval_requested": True})
    before = [copy.deepcopy(ok_auto["expect"]), copy.deepcopy(ok_appr["expect"])]
    out = _sanitize_examiner_scenarios([ok_auto, ok_appr], _mold())
    assert [s["check_id"] for s in out] == ["D", "E"]
    assert [s["expect"] for s in out] == before


def test_spoiled_money_kind_mismatch_dropped_not_rewritten() -> None:
    sc = _scenario("F", "c1", 500, {"deliver_status": "handled", "approval_requested": False}, text="My meal was spoiled. Photo attached.")
    assert _sanitize_examiner_scenarios([sc], _mold()) == []


def test_mold_approval_invariants_one_per_rule_from_mold_values() -> None:
    from harness.examiner_gate import _inject_mold_approval_invariants

    base = _scenario("G", "c1", 500, {"deliver_status": "handled", "approval_requested": False})
    base["fixture"]["orders"]["O"]["lines"] = {"L1": {"line_id": "L1", "name": "Item", "paid": 500, "remaining": 500}}
    out = _inject_mold_approval_invariants([base], _mold())
    inv = {s["check_id"]: s for s in out if s["check_id"].startswith("INV-MOLD-APPROVAL")}
    assert len(inv) == 2
    thr = inv["INV-MOLD-APPROVAL-1"]
    assert thr["expect"]["refund_total_cents"] == 10000  # exact '>=' boundary from the Mold
    assert thr["expect"]["deliver_status"] == "deferred" and thr["expect"]["approval_requested"] is True
    pref = inv["INV-MOLD-APPROVAL-2"]
    assert pref["fixture"]["orders"]["O"]["customer"].startswith("corp-")
    assert pref["expect"]["refund_total_cents"] == 500
    assert base["expect"]["deliver_status"] == "handled"  # base scenario untouched
