"""Builder contract must cover plain refund requests (approval check) and name the real amount slot."""
from harness.builder_sandbox import _CODEGEN_TEXT_SYSTEM as C


def test_contract_documents_amount_minor_slot():
    assert '"amount_minor": int|None' in C
    assert "There is NO `amount` slot" in C


def test_contract_has_plain_refund_step_with_approval_check_before_step6():
    i = C.index("plain money request with no item reason")
    j = C.index("**Step 6 — General / unmatched customer inquiry:**")
    assert i < j
    step = C[i:j]
    assert 'find_matching_approval_rule(mold=mold, customer=cust, action_scope="refund", amount_minor=amt)' in step
    assert "request_approval" in step and "ZERO money" in step
