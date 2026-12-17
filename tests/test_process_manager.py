"""Tests for ProductProcessManager: real Blue/Green subprocesses, atomic cutover, pinned routing & webhook retry."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from harness.builder_sandbox import DeterministicScaffolder
from harness.config import HarnessConfig
from harness.examiner_gate import MockWorldServer
from harness.front_door import FrontDoor
from harness.process_manager import ProductProcessManager
from harness.storage import StateStore


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def _git_commit(repo: Path, msg: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "GIT_AUTHOR_NAME": "bot",
        "GIT_AUTHOR_EMAIL": "bot@example.com",
        "GIT_COMMITTER_NAME": "bot",
        "GIT_COMMITTER_EMAIL": "bot@example.com",
    }
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], env=env, check=True, capture_output=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.asyncio
async def test_side_by_side_blue_green_pinned_tickets_and_unknown_webhook_retry(tmp_path: Path) -> None:
    """Proves C1 Q2.2, Q2.3, Q2.4 & real side-by-side subprocess cutover."""
    store = _make_store(tmp_path)
    world = MockWorldServer()
    await world.start()
    pm = ProductProcessManager(
        store=store,
        releases_base_dir=tmp_path / "releases",
        candidate_logs_dir=tmp_path / "logs" / "candidate",
        tmp_base_dir=tmp_path / "tmp",
    )
    try:
        pid = "sbs-prod"
        product_root = tmp_path / "products" / pid
        scaffolder = DeterministicScaffolder(store=store)

        mold_v1 = {
            "product_id": pid,
            "version": "1.0.0",
            "client_name": "SBS",
            "pin_existing_entities": True,
            "world_tools": {"app_tool_names": ["payments_refund", "teamchat_request_approval"], "app_tools": []},
        }
        scaffolder.scaffold(product_root=product_root, mold=mold_v1, mold_md="# v1\n", run_id="r1", order_id="o1")

        # Write v1 handler (approval threshold = 25000)
        (product_root / "app" / "handler.py").write_text(
            """
from typing import Any
from app.server import ProductContext

async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    payload = event.get("payload") or {}
    tid = str(payload.get("ticket_id") or "")
    amt = int(payload.get("amount") or 0)
    if event.get("kind", "").startswith("schedule."):
        return {"status": "handled", "served_by_version": ctx.version, "summary": f"schedule@{ctx.version}"}
    if amt > 25000:
        intent = f"intent:{tid}:L1"
        ctx.state.save_approval_intent(intent_key=intent, ticket_id=tid, order_id="O1", line_id="L1", policy_version=ctx.version, action="refund", amount_cents=amt, reason="v1 limit", rules=["R10"])
        ap = await ctx.world.call_tool("teamchat_request_approval", {"channel": "refund-approvals", "subject": tid, "amount": amt, "idempotency_key": ctx.make_idempotency_key("approval", tid)})
        ctx.state.bind_approval_id(intent_key=intent, approval_id=ap["approval_id"])
        return {"status": "deferred", "served_by_version": ctx.version, "summary": f"v1-deferred-{amt}"}
    return {"status": "handled", "served_by_version": ctx.version, "summary": f"v1-handled-{amt}"}

async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    data = (event.get("payload") or {}).get("data") or {}
    ap_id = str(data.get("approval_id") or "")
    rec = ctx.state.get_pending_approval(ap_id)
    if rec is None:
        return {"ok": False, "retry": True}
    await ctx.world.call_tool("payments_refund", {"order_id": rec["order_id"], "line_id": "L1", "amount": rec["amount_cents"], "idempotency_key": ctx.make_idempotency_key("refund", rec["ticket_id"], "L1")})
    ctx.state.mark_approval_decided(ap_id, "approved")
    return {"ok": True, "processed": True, "version": ctx.version}
""",
            encoding="utf-8",
        )
        sha_v1 = _git_commit(product_root, "feat(v1.0.0): v1 handler Refs #1 (run:r1)")

        # Deploy Blue v1.0.0
        d1 = await pm.deploy_version(
            product_id=pid,
            run_id="r1",
            order_id="o1",
            version="1.0.0",
            commit_sha=sha_v1,
            product_root=product_root,
            world_mcp_url=world.url,
            app_token="tok",
            allowed_tools=["payments_refund", "teamchat_request_approval"],
            pin_existing_entities=True,
        )
        assert d1["port"] > 0

        cfg = HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path)
        fd = FrontDoor(cfg, store, deliver_handler=pm.route_deliver)

        # Pre-change ticket TK-OLD deferred on v1.0.0
        res_old = await fd.deliver(
            {"product_id": pid, "request_id": "req-old", "kind": "ticket.created", "virtual_now": "2026-12-14T10:00:00Z", "payload": {"ticket_id": "TK-OLD", "amount": 30000}}
        )
        assert res_old["status"] == "deferred" and res_old["served_by_version"] == "1.0.0"

        # Now edit products/sbs-prod/ for v2.0.0 (approval limit drops to 15000) while v1 is LIVE!
        mold_v2 = dict(mold_v1, version="2.0.0")
        scaffolder.scaffold(product_root=product_root, mold=mold_v2, mold_md="# v2\n", run_id="r1", order_id="o2", issue_number=2)
        (product_root / "app" / "handler.py").write_text(
            (product_root / "app" / "handler.py").read_text(encoding="utf-8").replace("amt > 25000", "amt > 15000").replace("v1-", "v2-"),
            encoding="utf-8",
        )
        sha_v2 = _git_commit(product_root, "feat(v2.0.0): lower limit to 15000 Refs #2 (run:r1)")

        # Deploy Green v2.0.0 BESIDE Blue v1.0.0
        d2 = await pm.deploy_version(
            product_id=pid,
            run_id="r1",
            order_id="o2",
            version="2.0.0",
            commit_sha=sha_v2,
            product_root=product_root,
            world_mcp_url=world.url,
            app_token="tok",
            allowed_tools=["payments_refund", "teamchat_request_approval"],
            pin_existing_entities=True,
        )
        assert d2["port"] != d1["port"]
        assert pm.list_live_versions(pid) == ["1.0.0", "2.0.0"]

        # 1. New ticket TK-NEW ($172) routes to Green v2.0.0 and defers (>15000)
        res_new = await fd.deliver(
            {"product_id": pid, "request_id": "req-new", "kind": "ticket.created", "virtual_now": "2026-12-14T21:00:00Z", "payload": {"ticket_id": "TK-NEW", "amount": 17200}}
        )
        assert res_new["status"] == "deferred" and res_new["served_by_version"] == "2.0.0"

        # 2. Pre-change ticket re-send under NEW request_id routes to Blue v1.0.0!
        res_old_again = await fd.deliver(
            {"product_id": pid, "request_id": "again-req-old", "kind": "ticket.created", "virtual_now": "2026-12-15T01:00:00Z", "payload": {"ticket_id": "TK-OLD", "amount": 20000}}
        )
        assert res_old_again["served_by_version"] == "1.0.0" and res_old_again["summary"] == "v1-handled-20000"

        # 3. Schedule job routes to active v2.0.0 without ticket_id
        res_sched = await fd.deliver(
            {"product_id": pid, "request_id": "sched-1", "kind": "schedule.daily_summary", "virtual_now": "2026-12-15T23:00:00Z", "payload": {}}
        )
        assert res_sched["served_by_version"] == "2.0.0" and res_sched["summary"] == "schedule@2.0.0"

        # 4. Unknown approval_id webhook stays pending in outbox (never dropped or guessed!)
        await fd.handle_webhook(
            webhook_id="wh-early-unknown",
            event_type="approval.decided",
            payload={"type": "approval.decided", "data": {"approval_id": "ap_not_bound_yet", "decision": "approved"}},
            run_id="r1",
        )
        processed_0 = await pm.drain_webhooks(run_id="r1", product_id=pid)
        assert processed_0 == 0
        assert len(store.list_pending_webhooks(run_id="r1")) == 1

        # 5. Real v1 approval webhook routes to v1.0.0 and pays $300 exactly once
        ap_v1_id = next(iter(world.approvals.keys()))
        await fd.handle_webhook(
            webhook_id="wh-v1-ap",
            event_type="approval.decided",
            payload={"type": "approval.decided", "data": {"approval_id": ap_v1_id, "decision": "approved"}},
            run_id="r1",
        )
        processed_1 = await pm.drain_webhooks(run_id="r1", product_id=pid)
        assert processed_1 == 1
        assert world.refund_total_cents == 30000
    finally:
        await pm.aclose()
        await world.stop()
        store.close()
