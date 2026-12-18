"""Tests for autonomous worker contract check, gateway quota skip, SDK days_between, and smoke scaffold."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness.autonomous_worker import AutonomousOrderWorker
from harness.builder_sandbox import BuilderToolSandbox, DeterministicScaffolder, _parse_fenced_files
from harness.config import HarnessConfig
from harness.front_door import FrontDoor
from harness.llm_gateway import LLMGateway
from harness.sdk_manifest import copy_sdk_to_product
from harness.storage import StateStore


def test_product_context_days_between_naive_and_aware_tz(tmp_path: Path) -> None:
    import importlib.util
    import sys

    copy_sdk_to_product(tmp_path)
    sys.path.insert(0, str(tmp_path))
    try:
        from app.server import ProductContext  # type: ignore[import-not-found]

        ctx = ProductContext(
            product_id="p1",
            run_id="r1",
            version="1.0.0",
            commit_sha="abc",
            mold={"timezone": "America/Denver"},
            world=None,
            state=None,
        )
        # 2026-12-14T02:00:00Z is 2026-12-13 19:00 MST (America/Denver), so 12 days after 2026-12-01 (not 13!)
        assert ctx.days_between("2026-12-01", "2026-12-14T02:00:00Z") == 12
        assert ctx.days_between("2026-12-01", "2026-12-14T02:00:00Z", tz_name="UTC") == 13
        assert ctx.days_between("2026-12-01", "2026-12-01T12:00:00Z", tz_name="UTC") == 0
        assert ctx.days_between(None, "2026-12-14T02:00:00Z") is None
    finally:
        sys.path.remove(str(tmp_path))
        for k in list(sys.modules):
            if k == "app" or k.startswith("app."):
                del sys.modules[k]


def test_llm_gateway_quota_exhausted_skip_and_thinking_budget() -> None:
    seen_urls: list[str] = []
    seen_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        seen_bodies.append(json.loads(req.content.decode("utf-8")))
        if "gemini-3-flash-preview" in str(req.url):
            return httpx.Response(
                429,
                json={"error": {"code": 429, "message": "You exceeded your current quota, please check plan"}},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
            },
        )

    async def _run() -> None:
        gw = LLMGateway(
            environ={"GEMINI_API_KEY": "fake-key"},
            transport=httpx.MockTransport(handler),
            max_retries=2,
        )
        gw._min_interval_s["gemini"] = 0.0
        try:
            specs = (("gemini", "gemini-3-flash-preview"), ("gemini", "gemini-3.5-flash-lite"))
            parsed, resp = await gw.complete_json(
                role="planner",
                system_prompt="sys",
                user_prompt="usr",
                run_id="r1",
                specs_override=specs,
                max_tokens=4096,
            )
            assert parsed == {"ok": True}
            assert resp.model == "gemini-3.5-flash-lite"
            assert ("gemini", "gemini-3-flash-preview") in gw._quota_exhausted
            # Verify Gemini 3 thinkingBudget + raised maxOutputTokens were sent
            assert seen_bodies[0]["generationConfig"]["maxOutputTokens"] >= 16384
            assert seen_bodies[0]["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 1024

            # Second call should skip gemini-3-flash-preview completely (only 1 HTTP request!)
            count_before = len(seen_urls)
            parsed2, resp2 = await gw.complete_json(
                role="planner",
                system_prompt="sys",
                user_prompt="usr2",
                run_id="r1",
                specs_override=specs,
            )
            assert parsed2 == {"ok": True}
            assert resp2.model == "gemini-3.5-flash-lite"
            assert len(seen_urls) == count_before + 1
            assert "gemini-3.5-flash-lite" in seen_urls[-1]
        finally:
            await gw.aclose()

    asyncio.run(_run())


def test_parse_fenced_files_extracts_app_and_tests() -> None:
    raw = (
        "=== FILE: app/policy_engine.py ===\n"
        "```python\n"
        "def calc():\n"
        "    return 42\n"
        "```\n"
        "=== FILE: tests/test_product_unit.py ===\n"
        "```python\n"
        "def test_ok():\n"
        "    assert True\n"
        "```\n"
    )
    parsed = _parse_fenced_files(raw)
    assert set(parsed.keys()) == {"app/policy_engine.py", "tests/test_product_unit.py"}
    assert "return 42" in parsed["app/policy_engine.py"]

    # Also handle blank lines between header and fence + inline `# app/...` fallback
    loose = (
        "### File: `app/handler.py`\n\n"
        "Here is the fixed handler:\n"
        "```python\n"
        "async def handle_deliver(e, ctx):\n"
        "    return {'status': 'handled'}\n"
        "```\n"
    )
    assert "app/handler.py" in _parse_fenced_files(loose)
    inline = "```python\n# app/extractor.py\ndef parse(s):\n    return s\n```\n"
    assert "app/extractor.py" in _parse_fenced_files(inline)


def test_autonomous_worker_passes_synthetic_check_contract_flow(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path)
        store = StateStore(
            db_path=cfg.db_path,  # type: ignore[arg-type]
            deliveries_dir=cfg.deliveries_dir,  # type: ignore[arg-type]
            ledger_dir=cfg.ledger_dir,  # type: ignore[arg-type]
            logs_dir=cfg.logs_dir,  # type: ignore[arg-type]
            conversations_dir=cfg.conversations_dir,
        )
        fd = FrontDoor(cfg, store)
        worker = AutonomousOrderWorker(cfg, store, fd, publish_mode="local")
        fd.order_runner = worker
        try:
            # 1. describe
            info = await fd.describe({})
            assert info["contract_version"] == "1"

            # 2. submit_order with synthetic world URL (Check contract behavior)
            sub1 = await fd.submit_order(
                {
                    "order_id": "ord-cc-1",
                    "run_id": "run-cc-1",
                    "kind": "new_product",
                    "product_id": "cc-prod",
                    "client_name": "Contract Check Client",
                    "request_text": "Verify contract",
                    "virtual_now": "2026-12-18T12:00:00Z",
                    "world": {"mcp_url": "mcp://synthetic-check-contract", "factory_token": "tok"},
                },
            )
            assert sub1["accepted"] is True
            pid = sub1["product_id"]
            assert pid
            await fd.drain_background_tasks()

            st1 = await fd.order_status({"order_id": "ord-cc-1"})
            assert st1["state"] == "live"
            assert st1["release"] == "1.0.0"

            # 3. deliver + duplicate deliver under v1.0.0
            d1 = await fd.deliver(
                {
                    "product_id": pid,
                    "request_id": "req-1",
                    "kind": "ticket.created",
                    "virtual_now": "2026-12-18T12:05:00Z",
                    "payload": {"ticket_id": "TK-1"},
                },
            )
            assert d1["status"] == "handled"
            assert d1["served_by_version"] == "1.0.0"

            # 4. change order bumps to 2.0.0
            await fd.submit_order(
                {
                    "order_id": "ord-cc-2",
                    "run_id": "run-cc-1",
                    "kind": "change",
                    "product_id": pid,
                    "client_name": "Contract Check Client",
                    "request_text": "Change policy",
                    "virtual_now": "2026-12-18T12:10:00Z",
                    "world": {"mcp_url": "mcp://synthetic-check-contract", "factory_token": "tok"},
                },
            )
            await fd.drain_background_tasks()
            st2 = await fd.order_status({"order_id": "ord-cc-2"})
            assert st2["state"] == "live"
            assert st2["release"] == "2.0.0"

            # 5. schedule.daily_summary handled under 2.0.0
            d2 = await fd.deliver(
                {
                    "product_id": pid,
                    "request_id": "req-sched",
                    "kind": "schedule.daily_summary",
                    "virtual_now": "2026-12-18T23:59:00Z",
                    "payload": {},
                },
            )
            assert d2["status"] == "handled"
            assert d2["served_by_version"] == "2.0.0"
        finally:
            await fd.drain_background_tasks()
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def test_scaffold_smoke_test_catches_broken_handler(tmp_path: Path) -> None:
    cfg = HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path)
    store = StateStore(
        db_path=cfg.db_path,  # type: ignore[arg-type]
        deliveries_dir=cfg.deliveries_dir,  # type: ignore[arg-type]
        ledger_dir=cfg.ledger_dir,  # type: ignore[arg-type]
        logs_dir=cfg.logs_dir,  # type: ignore[arg-type]
    )
    try:
        scaffolder = DeterministicScaffolder(store=store)
        product_root = tmp_path / "products" / "demo"
        mold = {
            "product_id": "demo",
            "version": "1.0.0",
            "client_name": "Demo",
            "virtual_now": "2026-12-18T12:00:00Z",
            "approval": {"channel": "approvals", "threshold_cents": 10000},
            "event_kinds": {"deliver": ["ticket.created"]},
            "world_tools": {"app_tool_names": ["payments_get_order"], "app_tools": []},
            "practice_samples": {
                "samples": {
                    "payments_get_order": {
                        "ok": True,
                        "arguments": {"order_id": "O-1"},
                        "response_sample": {"order": {"order_id": "O-1"}},
                    }
                }
            },
        }
        scaffolder.scaffold(product_root=product_root, mold=mold, mold_md="# Demo\n", run_id="r1", order_id="o1")
        sandbox = BuilderToolSandbox(
            product_root=product_root,
            tmp_base_dir=tmp_path / "tmp",
            store=store,
            run_id="r1",
            order_id="o1",
        )
        # Starter handler passes smoke test
        res_ok = sandbox.run_product_tests("tests")
        assert res_ok["ok"], res_ok

        # Inject the exact Rehearsal #3 bug (`approval_config.lstrip("#")`) -> smoke test MUST catch it!
        sandbox.write_file(
            "app/handler.py",
            "async def handle_deliver(event, ctx):\n"
            "    if event['kind'].startswith('schedule.'):\n"
            "        return {'status': 'handled'}\n"
            "    ch = ctx.mold.get('approval', {}).lstrip('#')\n"
            "    return {'status': 'handled', 'summary': ch}\n"
            "async def handle_webhook(event, ctx):\n"
            "    return {'ok': True}\n",
        )
        res_fail = sandbox.run_product_tests("tests")
        assert not res_fail["ok"]
        assert "AttributeError" in (res_fail["stdout"] + res_fail["stderr"])
    finally:
        store.close()
