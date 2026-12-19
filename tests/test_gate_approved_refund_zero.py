"""Run 8: an approved refund scenario that expects 0 money is dropped even if moves_money=false;
an approved non-money change expecting 0 money is kept."""
from harness.examiner_gate import _sanitize_examiner_scenarios


def _sc(check_id, text, moves_money):
    return {
        "check_id": check_id, "rule_id": "R2", "category": "approval", "moves_money": moves_money,
        "deliver": {"request_id": "R-" + check_id, "kind": "ticket.created", "payload": {"ticket_id": "TK-1", "order_id": "O-2"}},
        "followup_webhook": {"event_type": "approval.decided",
                             "payload": {"type": "approval.decided", "data": {"decision": "approved", "by": "approver"}}},
        "fixture": {"tickets": {"TK-1": {"ticket_id": "TK-1", "text": text,
                                         "ticket": {"customer": "office-c1", "order_id": "O-2", "status": "open"}}}},
        "expect": {"deliver_status": "deferred", "refund_total_cents": 0, "credit_total_cents": 0,
                   "approval_requested": True, "final_ticket_status": "solved"},
    }


def test_drops_approved_refund_expecting_zero_even_if_moves_money_false():
    out = _sanitize_examiner_scenarios([_sc("CHK-05", "I need a refund for this order.", False)], {})
    assert [s["check_id"] for s in out] == []


def test_keeps_approved_non_money_change():
    out = _sanitize_examiner_scenarios([_sc("CHK-06", "Please change my delivery address.", False)], {})
    assert [s["check_id"] for s in out] == ["CHK-06"]
