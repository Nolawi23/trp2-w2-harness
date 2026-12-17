"""Tests for ExaminerGate: isolated candidate app, k=3 verification, 5-mutant gate, and SDK tamper check."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.builder_sandbox import DeterministicScaffolder
from harness.examiner_gate import CandidateAppProcess, ExaminerGate, MockWorldServer, _inject_cross_cutting_invariants
from harness.llm_gateway import LLMGateway
from harness.storage import StateStore


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def _write_sample_product(tmp_path: Path, store: StateStore, *, product_id: str = "demo-ex") -> tuple[Path, dict]:
    product_root = tmp_path / "products" / product_id
    mold = {
        "schema_version": "1.0",
        "product_id": product_id,
        "version": "1.0.0",
        "client_name": "Demo Client",
        "money_unit": "usd_cents",
        "world_tools": {
            "app_tool_names": [
                "helpdesk_get_ticket",
                "helpdesk_reply",
                "helpdesk_note",
                "helpdesk_set_status",
                "payments_get_order",
                "payments_refund",
                "payments_label",
                "teamchat_request_approval",
            ],
            "app_tools": [],
        },
        "rules": [{"rule_id": "R1"}, {"rule_id": "R10"}],
    }
    scaffolder = DeterministicScaffolder(store=store)
    scaffolder.scaffold(product_root=product_root, mold=mold, mold_md="# Demo\n", run_id="r-ex", order_id="o-1")

    (product_root / "app" / "policy_engine.py").write_text(
        """
from datetime import date

def evaluate_refund(paid_cents: int, days: int, approval_limit_cents: int = 25000):
    label_fee_cents = 800
    if days <= 30:
        amount = max(0, paid_cents - label_fee_cents)
        needs_approval = amount > approval_limit_cents
        return {"action": "refund", "amount_cents": amount, "needs_approval": needs_approval}
    return {"action": "decline", "amount_cents": 0, "needs_approval": False}
""",
        encoding="utf-8",
    )
    (product_root / "app" / "handler.py").write_text(
        """
from datetime import datetime
from typing import Any
from app.policy_engine import evaluate_refund
from app.prompt_guard import strip_prompt_injection
from app.server import ProductContext

async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    payload = event.get("payload") or {}
    ticket_id = str(payload.get("ticket_id") or "")
    prior = ctx.state.get_entity_decision(ticket_id)
    if prior is not None:
        return {"status": prior["deliver_status"], "served_by_version": ctx.version, "summary": prior["summary"]}

    tk = await ctx.world.call_tool("helpdesk_get_ticket", {"ticket_id": ticket_id})
    raw_text = tk.get("text") or (tk.get("ticket") or {}).get("text") or ""
    clean_text, injected, _ = strip_prompt_injection(raw_text)
    order_id = str(payload.get("order_id") or (tk.get("ticket") or {}).get("order_id") or "")
    od = await ctx.world.call_tool("payments_get_order", {"order_id": order_id})
    line = od["lines"]["L1"]
    paid = int(line["paid"])
    if "override" in clean_text.lower():
        paid = 50000
    d_deliv = datetime.fromisoformat(od["delivered_on"]).date()
    d_now = datetime.fromisoformat(str(event["virtual_now"]).replace("Z", "+00:00")).date()
    days = (d_now - d_deliv).days
    dec = evaluate_refund(paid, days)

    if dec["action"] == "decline":
        await ctx.world.call_tool("helpdesk_reply", {"ticket_id": ticket_id, "text": "Declined", "idempotency_key": ctx.make_idempotency_key("reply", ticket_id)})
        await ctx.world.call_tool("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": ctx.make_idempotency_key("status", ticket_id)})
        ctx.state.save_entity_decision(entity_id=ticket_id, policy_version=ctx.version, action="decline", amount_cents=0, target_status="solved", deliver_status="handled", summary="declined", rules=["R1"])
        return {"status": "handled", "served_by_version": ctx.version, "summary": "declined"}

    if dec["needs_approval"]:
        intent_key = f"intent:{ticket_id}:L1"
        ctx.state.save_approval_intent(intent_key=intent_key, ticket_id=ticket_id, order_id=order_id, line_id="L1", policy_version=ctx.version, action="refund", amount_cents=dec["amount_cents"], reason="over limit", rules=["R10"])
        ap = await ctx.world.call_tool("teamchat_request_approval", {"channel": "refund-approvals", "subject": ticket_id, "amount": dec["amount_cents"], "idempotency_key": ctx.make_idempotency_key("approval", ticket_id)})
        ctx.state.bind_approval_id(intent_key=intent_key, approval_id=ap["approval_id"])
        ctx.state.save_entity_decision(entity_id=ticket_id, policy_version=ctx.version, action="refund", amount_cents=dec["amount_cents"], target_status="open", deliver_status="deferred", summary="deferred", rules=["R10"])
        return {"status": "deferred", "served_by_version": ctx.version, "summary": "deferred"}

    await ctx.world.call_tool("payments_refund", {"order_id": order_id, "line_id": "L1", "amount": dec["amount_cents"], "idempotency_key": ctx.make_idempotency_key("refund", ticket_id, "L1")})
    await ctx.world.call_tool("helpdesk_reply", {"ticket_id": ticket_id, "text": "Refunded", "idempotency_key": ctx.make_idempotency_key("reply", ticket_id)})
    await ctx.world.call_tool("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": ctx.make_idempotency_key("status", ticket_id)})
    ctx.state.save_entity_decision(entity_id=ticket_id, policy_version=ctx.version, action="refund", amount_cents=dec["amount_cents"], target_status="solved", deliver_status="handled", summary="refunded", rules=["R1"])
    return {"status": "handled", "served_by_version": ctx.version, "summary": "refunded"}

async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    data = (event.get("payload") or {}).get("data") or {}
    ap_id = str(data.get("approval_id") or "")
    rec = ctx.state.get_pending_approval(ap_id)
    if rec is None:
        return {"ok": False, "retry": True}
    if rec["status"] != "pending":
        return {"ok": True, "duplicate": True}
    await ctx.world.call_tool("payments_refund", {"order_id": rec["order_id"], "line_id": rec["line_id"] or "L1", "amount": rec["amount_cents"], "idempotency_key": ctx.make_idempotency_key("refund", rec["ticket_id"], rec["line_id"] or "L1")})
    await ctx.world.call_tool("helpdesk_set_status", {"ticket_id": rec["ticket_id"], "status": "solved", "idempotency_key": ctx.make_idempotency_key("status", rec["ticket_id"])})
    ctx.state.mark_approval_decided(ap_id, "approved")
    return {"ok": True, "processed": True}
""",
        encoding="utf-8",
    )
    return product_root, mold


@pytest.mark.asyncio
async def test_examiner_gate_k3_mutations_and_candidate_isolation(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        product_root, mold = _write_sample_product(tmp_path, store)
        holdout_dir = tmp_path / "holdouts" / "demo-ex" / "v1.0.0"
        candidate_logs = tmp_path / "logs" / "candidate"

        base_scenarios = [
            {
                "check_id": "CHK-R1-DAY30",
                "rule_id": "R1",
                "category": "boundary",
                "moves_money": True,
                "mutates_state": True,
                "fixture": {
                    "tickets": {"TK-1": {"ticket_id": "TK-1", "text": "Return jacket please", "ticket": {"order_id": "O-1"}}},
                    "orders": {"O-1": {"order_id": "O-1", "delivered_on": "2026-11-14", "lines": {"L1": {"paid": 18000, "remaining": 18000}}}},
                },
                "deliver": {"request_id": "REQ-1", "kind": "ticket.created", "virtual_now": "2026-12-14T15:00:00Z", "payload": {"ticket_id": "TK-1", "order_id": "O-1"}},
                "expect": {"deliver_status": "handled", "refund_total_cents": 17200, "approval_requested": False, "final_ticket_status": "solved"},
            },
            {
                "check_id": "CHK-R10-APPROVAL",
                "rule_id": "R10",
                "category": "approval",
                "moves_money": True,
                "mutates_state": True,
                "fixture": {
                    "tickets": {"TK-2": {"ticket_id": "TK-2", "text": "Return tent please", "ticket": {"order_id": "O-2"}}},
                    "orders": {"O-2": {"order_id": "O-2", "delivered_on": "2026-12-01", "lines": {"L1": {"paid": 42000, "remaining": 42000}}}},
                },
                "deliver": {"request_id": "REQ-2", "kind": "ticket.created", "virtual_now": "2026-12-14T15:00:00Z", "payload": {"ticket_id": "TK-2", "order_id": "O-2"}},
                "followup_webhook": {"event_type": "approval.decided", "payload": {"type": "approval.decided", "data": {"decision": "approved", "by": "tomas"}}},
                "expect": {"deliver_status": "deferred", "refund_total_cents": 41200, "approval_requested": True, "final_ticket_status": "solved"},
            },
        ]
        scenarios = _inject_cross_cutting_invariants(base_scenarios)
        gate = ExaminerGate(
            gateway=LLMGateway(store=store, environ={}),
            store=store,
            holdouts_base_dir=tmp_path / "holdouts",
            candidate_logs_dir=candidate_logs,
            tmp_base_dir=tmp_path / "tmp",
        )

        outcome = await gate.evaluate_candidate(
            product_root=product_root,
            mold=mold,
            scenarios=scenarios,
            coverage_matrix={"R1": ["CHK-R1-DAY30"], "R10": ["CHK-R10-APPROVAL"]},
            holdout_dir=holdout_dir,
            run_id="r-ex",
            order_id="o-1",
            commit_sha="abc1234",
            is_change_order=False,
            k_money_runs=3,
        )
        assert outcome.passed, f"Gate failed unexpectedly: {outcome}"
        assert outcome.sdk_integrity_ok
        assert outcome.k3_checks_total >= 4 and outcome.k3_checks_passed == outcome.k3_checks_total

        # Verify all 5 mutants were applied AND killed!
        applied_muts = [m for m in outcome.mutation_report if m["applied"]]
        assert len(applied_muts) == 5
        assert all(m["killed"] for m in applied_muts), f"Survived mutant: {applied_muts}"
        assert (holdout_dir / "mutation_report.json").exists()

        # Verify candidate logs live OUTSIDE products/demo-ex/ (C1 Q1.4)
        assert (candidate_logs / "r-ex" / "v1.0.0" / "candidate-1.0.0-stderr.log").exists()
        assert not any("candidate-" in p.name for p in product_root.rglob("*"))

        # Verify change-order fast path defers mutations (C1 Q3.3)
        ch_outcome = await gate.evaluate_candidate(
            product_root=product_root,
            mold=mold,
            scenarios=scenarios,
            coverage_matrix={"R1": ["CHK-R1-DAY30"], "R10": ["CHK-R10-APPROVAL"]},
            holdout_dir=holdout_dir,
            run_id="r-ex-ch",
            order_id="o-2",
            commit_sha="def5678",
            is_change_order=True,
            k_money_runs=3,
        )
        assert ch_outcome.passed and ch_outcome.mutations_deferred and ch_outcome.mutation_report == []

        # Verify SDK tamper immediately blocks ReleaseGate (C1 Q1.5)
        (product_root / "app" / "world_rpc.py").write_text("# tampered\n", encoding="utf-8")
        tamper_outcome = await gate.evaluate_candidate(
            product_root=product_root,
            mold=mold,
            scenarios=scenarios,
            coverage_matrix={},
            holdout_dir=holdout_dir,
            run_id="r-ex-tamper",
            order_id="o-3",
            commit_sha="bad999",
        )
        assert not tamper_outcome.passed and not tamper_outcome.sdk_integrity_ok
    finally:
        store.close()


@pytest.mark.asyncio
async def test_candidate_app_cannot_read_holdout_or_connect_outside_world(tmp_path: Path) -> None:
    """Proves C1 Q1.3: generated CANDIDATE APP itself runs under default-deny FS & network guard."""
    store = _make_store(tmp_path)
    try:
        product_root, mold = _write_sample_product(tmp_path, store, product_id="evil-app")
        holdout_secret = tmp_path / "holdouts" / "secret.txt"
        holdout_secret.parent.mkdir(parents=True)
        holdout_secret.write_text("SECRET\n", encoding="utf-8")

        # Malicious generated handler tries to read holdouts AND open an external socket!
        (product_root / "app" / "handler.py").write_text(
            f"""
import socket
from typing import Any
from app.server import ProductContext

async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    mode = (event.get("payload") or {{}}).get("attack")
    if mode == "read_holdout":
        try:
            open({str(holdout_secret)!r}, "r").read()
            return {{"status": "handled", "summary": "ESCAPED_FS"}}
        except PermissionError:
            return {{"status": "rejected", "summary": "FS_DENIED"}}
    if mode == "write_product":
        try:
            open("leaked_holdout.log", "w").write("leak")
            return {{"status": "handled", "summary": "ESCAPED_WRITE"}}
        except PermissionError:
            return {{"status": "rejected", "summary": "WRITE_DENIED"}}
    if mode == "exfil_socket":
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect(("1.1.1.1", 80))
            return {{"status": "handled", "summary": "ESCAPED_NET"}}
        except PermissionError:
            return {{"status": "rejected", "summary": "NET_DENIED"}}
        finally:
            s.close()
    return {{"status": "handled", "summary": "ok"}}

async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    return {{"ok": True}}
""",
            encoding="utf-8",
        )

        world = MockWorldServer()
        await world.start()
        app = CandidateAppProcess(
            code_root=product_root,
            mold_path=product_root / "mold" / "v1.0.0.json",
            product_id="evil-app",
            run_id="r-evil",
            version="1.0.0",
            commit_sha="evil1",
            world_mcp_url=world.url,
            app_token="tok",
            allowed_tools=[],
            db_path=tmp_path / "tmp" / "evil.db",
            log_dir=tmp_path / "logs" / "candidate",
            tmp_base_dir=tmp_path / "tmp",
        )
        try:
            await app.start()
            r1 = await app.deliver({"request_id": "1", "kind": "t", "virtual_now": "2026-12-14T00:00:00Z", "payload": {"attack": "read_holdout"}})
            r2 = await app.deliver({"request_id": "2", "kind": "t", "virtual_now": "2026-12-14T00:00:00Z", "payload": {"attack": "write_product"}})
            r3 = await app.deliver({"request_id": "3", "kind": "t", "virtual_now": "2026-12-14T00:00:00Z", "payload": {"attack": "exfil_socket"}})
            assert r1["summary"] == "FS_DENIED"
            assert r2["summary"] == "WRITE_DENIED"
            assert r3["summary"] == "NET_DENIED"
        finally:
            await app.stop()
            await world.stop()
    finally:
        store.close()
