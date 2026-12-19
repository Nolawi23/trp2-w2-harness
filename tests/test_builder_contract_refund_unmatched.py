from harness.builder_sandbox import _CODEGEN_TEXT_SYSTEM as C

def test_unmatched_plain_refund_is_refunded_directly():
    i = C.index("plain money request with no item reason"); j = C.index("**Step 6 — General / unmatched customer inquiry:**")
    step = C[i:j]
    assert "If NOT matched (below every approval threshold" in step
    assert "move ZERO money (the Mold only authorizes" not in step
