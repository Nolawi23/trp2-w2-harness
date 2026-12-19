"""Mold-driven INV-PHOTO-REQUIRED is injected only when the Mold requires a photo for damaged items."""
from harness.examiner_gate import _inject_mold_safety_invariants

BASE = {"check_id": "CHK-01", "moves_money": True, "deliver": {"kind": "ticket.created", "request_id": "R1", "payload": {"ticket_id": "TK-1"}},
        "fixture": {"tickets": {"TK-1": {"ticket_id": "TK-1", "text": "x"}}},
        "expect": {"deliver_status": "handled", "refund_total_cents": 500, "credit_total_cents": 0, "approval_requested": False}}


def _mold(action):
    return {"params": {"item_policies": {"spoiled": {"with_photo_action": "credit", "without_photo_action": action}}}}


def test_injected_when_photo_required():
    out = _inject_mold_safety_invariants([BASE], _mold("ask_photo"))
    inv = [s for s in out if s["check_id"] == "INV-PHOTO-REQUIRED"]
    assert len(inv) == 1
    e = inv[0]["expect"]
    assert e["refund_total_cents"] == 0 and e["credit_total_cents"] == 0 and e["approval_requested"] is False
    assert "photo" not in inv[0]["fixture"]["tickets"]["TK-1"]["text"].lower()
    assert BASE["expect"]["refund_total_cents"] == 500  # original untouched


def test_not_injected_without_photo_policy():
    assert [s["check_id"] for s in _inject_mold_safety_invariants([BASE], _mold("credit"))] == ["CHK-01"]
    assert [s["check_id"] for s in _inject_mold_safety_invariants([BASE], {"params": {}})] == ["CHK-01"]
