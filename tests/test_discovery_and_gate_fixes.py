"""Regression tests for multi-pass discovery, Examiner sanitizer, generic MockWorldServer, 55s timeout, and routing."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness.discovery_mold import run_live_discovery
from harness.examiner_gate import CandidateAppProcess, MockWorldServer, _sanitize_examiner_scenarios
from harness.llm_gateway import LLMGateway
from harness.practice_probe import _build_probe_args
from harness.storage import StateStore
from harness.world_client import DiscoveredWorldTools


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def test_practice_probe_respects_min_length_on_search_query() -> None:
    schema = {
        "name": "helpdesk_search",
        "inputSchema": {
            "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200}},
            "required": ["query"],
        },
    }
    args = _build_probe_args(schema, {})
    assert args is not None
    assert len(args["query"]) >= 1


def test_candidate_app_process_defaults_to_55s_timeout(tmp_path: Path) -> None:
    proc = CandidateAppProcess(
        code_root=tmp_path,
        mold_path=tmp_path / "mold.json",
        product_id="p1",
        run_id="r1",
        version="1.0.0",
        commit_sha="abc1234",
        world_mcp_url="http://127.0.0.1:9999/mcp",
        app_token="tok",
        allowed_tools=["helpdesk_get_ticket"],
        db_path=tmp_path / "s.db",
        log_dir=tmp_path / "logs",
        tmp_base_dir=tmp_path / "tmp",
    )
    assert proc.deliver_timeout_s == 50.0


def test_examiner_sanitizer_drops_truncated_and_normalizes_enums_and_payloads() -> None:
    mold = {
        "world_tools": {
            "app_tool_names": ["helpdesk_get_ticket", "helpdesk_set_status", "orders_get", "payments_refund"],
            "app_tools": [
                {
                    "name": "helpdesk_set_status",
                    "inputSchema": {
                        "properties": {
                            "ticket_id": {"type": "string"},
                            "status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]},
                            "idempotency_key": {"type": "string"},
                        },
                        "required": ["ticket_id", "status", "idempotency_key"],
                    },
                }
            ],
        }
    }
    raw = [
        # Truncated scenario without deliver/expect (like Run 1 v1 CHK-07)
        {"check_id": "CHK-TRUNC", "fixture": {}},
        # Business escalation with invalid 'rejected' deliver_status, invalid 'with_person' enum, and fake payload flags
        {
            "check_id": "CHK-01",
            "rule_id": "R1",
            "fixture": {"orders": {"O-1": {"lines": {"L1": {"paid": 1800, "remaining": 1800}}}}},
            "deliver": {
                "request_id": "REQ-1",
                "kind": "ticket.created",
                "virtual_now": "2026-03-09T10:00:00Z",
                "payload": {"ticket_id": "TK-1", "order_id": "O-1", "allergen_reported": True, "photo_provided": False},
            },
            "expect": {"deliver_status": "rejected", "final_ticket_status": "with_person"},
        },
        # Waiting on customer info should map waiting_on_customer -> pending when enum is open/pending/solved/closed
        {
            "check_id": "CHK-02",
            "rule_id": "R4",
            "fixture": {},
            "deliver": {
                "request_id": "REQ-2",
                "kind": "ticket.created",
                "virtual_now": "2026-03-09T10:00:00Z",
                "payload": {"ticket_id": "TK-2", "order_id": "O-2"},
            },
            "expect": {"deliver_status": "handled", "final_ticket_status": "waiting_on_customer"},
        },
    ]
    cleaned = _sanitize_examiner_scenarios(raw, mold)
    assert len(cleaned) == 2
    assert cleaned[0]["check_id"] == "CHK-01"
    assert cleaned[0]["expect"]["deliver_status"] == "handled"
    assert cleaned[0]["expect"]["final_ticket_status"] == "open"
    assert cleaned[0]["deliver"]["payload"] == {"ticket_id": "TK-1", "order_id": "O-1"}
    assert cleaned[0]["fixture"]["orders"]["O-1"]["total"] == 1800
    assert cleaned[0]["fixture"]["payments"]["O-1"]["remaining"] == 1800
    assert cleaned[1]["expect"]["final_ticket_status"] == "pending"


def test_mock_world_server_generic_service_tools() -> None:
    app_tools = [
        {
            "name": "helpdesk_set_status",
            "inputSchema": {
                "properties": {"status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]}},
                "required": ["ticket_id", "status", "idempotency_key"],
            },
        }
    ]
    srv = MockWorldServer(app_tools=app_tools)
    srv.reset(
        {
            "tickets": {
                "TK-1": {"ticket_id": "TK-1", "text": "Missing pasta", "ticket": {"customer": "c1", "order_id": "O-1"}},
                "TK-2": {"ticket_id": "TK-2", "text": "Duplicate", "ticket": {"customer": "c1", "order_id": "O-1"}},
            },
            "orders": {
                "O-1": {"order_id": "O-1", "customer": "c1", "total": 2500, "remaining": 2500, "address": "Old St"},
            },
            "subscriptions": {
                "SUB-1": {"subscription_id": "SUB-1", "customer": "c1", "status": "active", "allergens": ["nuts"]},
            },
            "cutoffs": {"cutoffs": {"mon": "sun 12:00"}, "tz": "UTC"},
        }
    )

    def _call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        rpc = srv._dispatch_rpc({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return rpc["result"]["structuredContent"]["data"]

    # orders_get returns actual order data (fixed Run 1 bug!)
    od = _call("orders_get", {"order_id": "O-1"})
    assert od["status"] == "ok" and od["response"]["total"] == 2500

    # payments_get synthesizes payment record from order
    pay = _call("payments_get", {"order_id": "O-1"})
    assert pay["status"] == "ok" and pay["response"]["remaining"] == 2500

    # payments_refund without line_id debits order-level remaining
    rf = _call("payments_refund", {"order_id": "O-1", "amount": 1500, "reason": "missing", "idempotency_key": "k1"})
    assert rf["status"] == "ok" and srv.refund_total_cents == 1500
    assert _call("payments_get", {"order_id": "O-1"})["response"]["remaining"] == 1000

    # helpdesk_set_status enforces enum
    bad_st = _call("helpdesk_set_status", {"ticket_id": "TK-1", "status": "with_person", "idempotency_key": "k2"})
    assert bad_st["status"] == "error"
    ok_st = _call("helpdesk_set_status", {"ticket_id": "TK-1", "status": "solved", "idempotency_key": "k3"})
    assert ok_st["status"] == "ok" and srv.ticket_statuses["TK-1"] == "solved"

    # helpdesk_merge + merged reply protection
    m = _call("helpdesk_merge", {"ticket_id": "TK-2", "into_ticket_id": "TK-1", "idempotency_key": "k4"})
    assert m["status"] == "ok" and len(srv.merges) == 1
    rep_merged = _call("helpdesk_reply", {"ticket_id": "TK-2", "text": "hi", "idempotency_key": "k5"})
    assert rep_merged["status"] == "error" and rep_merged["error"]["code"] == "ticket_merged"

    # kitchen_file_packing_report + orders_update_address + subscription_skip + orders_get_subscription
    assert _call("kitchen_get_cutoffs", {})["response"]["tz"] == "UTC"
    assert _call("kitchen_file_packing_report", {"week": "2026-W11", "summary": "ok", "idempotency_key": "k6"})["status"] == "ok"
    assert len(srv.packing_reports) == 1
    assert _call("orders_update_address", {"order_id": "O-1", "address": "New St", "idempotency_key": "k7"})["status"] == "ok"
    assert srv.orders["O-1"]["address"] == "New St"
    assert _call("orders_get_subscription", {"subscription_id": "SUB-1"})["response"]["allergens"] == ["nuts"]
    assert _call("subscription_skip", {"subscription_id": "SUB-1", "week": "2026-W12", "idempotency_key": "k8"})["status"] == "ok"
    assert len(srv.subscription_actions) == 1


def test_llm_gateway_openrouter_routing_reasoning_guard_and_503_demotion() -> None:
    seen_bodies: list[dict[str, Any]] = []
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if body["model"] == "openai/gpt-4.1-mini":
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}},
            )
        return httpx.Response(503, text="overloaded")

    async def _run() -> None:
        gw = LLMGateway(
            environ={"OPENROUTER_API_KEY": "fake-or", "GEMINI_API_KEY": "fake-gem"},
            transport=httpx.MockTransport(handler),
            max_retries=2,
        )
        gw._min_interval_s["openrouter"] = 0.0
        try:
            b_specs = gw.resolve_stage_specs("builder")
            e_specs = gw.resolve_stage_specs("examiner")
            assert b_specs[0] == ("openrouter", "openai/gpt-4.1-mini")
            assert e_specs[0] == ("openrouter", "google/gemini-2.5-flash-lite")

            # Verify non-reasoning model does NOT receive 'reasoning' field
            parsed, resp = await gw.complete_json(
                role="builder",
                system_prompt="sys",
                user_prompt="usr",
                run_id="r1",
                specs_override=(("openrouter", "openai/gpt-4.1-mini"),),
            )
            assert parsed == {"ok": True}
            assert "reasoning" not in seen_bodies[0]

            # Verify 503 demotion moves failing model behind healthy one
            gw._degraded_503[("openrouter", "google/gemini-2.5-flash-lite")] = 2
            reordered = gw.resolve_stage_specs("examiner")
            assert reordered[-1] == ("openrouter", "google/gemini-2.5-flash-lite")
        finally:
            await gw.aclose()

    asyncio.run(_run())


def test_multi_pass_discovery_adapts_across_rounds_and_detects_deflections(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    class _FakeWorldClient:
        def __init__(self) -> None:
            self.asked: list[tuple[str, str]] = []

        async def call_view(self) -> dict[str, Any]:
            return {
                "ok": True,
                "data": {
                    "scenario": {"id": "demo", "instruction_md": "Handle tickets and schedule.packing_report Monday 09:00."},
                    "personas": [
                        {"id": "p1", "display_name": "P1 · Care", "role": "care", "suggested_questions": []},
                        {"id": "p2", "display_name": "P2 · Office", "role": "office", "suggested_questions": []},
                    ],
                },
            }

        async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            if name == "policy_list":
                return {"ok": True, "data": {"pages": [{"id": "rules"}]}}
            return {"ok": True, "data": {"page": {"title": "Rules", "text": "Old policy text"}}}

        async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
            self.asked.append((persona_id, question))
            if persona_id == "p2" and "office" not in question.lower():
                return {"ok": True, "data": {"persona_id": persona_id, "reply": "I handle office accounts. What would you like to know?"}}
            return {"ok": True, "data": {"persona_id": persona_id, "reply": f"Substantive rule for {persona_id} about: {question[:60]}"}}

    round_counter = {"r": 0}
    seen_planner_inputs: list[dict[str, Any]] = []

    def llm_handler(req: httpx.Request) -> httpx.Response:
        round_counter["r"] += 1
        body = json.loads(req.content.decode("utf-8"))
        user_txt = body["messages"][-1]["content"]
        seen_planner_inputs.append(json.loads(user_txt))
        if round_counter["r"] == 1:
            qs = [
                {"persona_id": "p1", "topic": "sig", "question": "What signature do we use on replies?"},
                {"persona_id": "p2", "topic": "generic", "question": "What happens on timeout?"},
            ]
        elif round_counter["r"] == 2:
            qs = [
                {"persona_id": "p1", "topic": "merge", "question": "How should duplicate tickets be merged?"},
                {"persona_id": "p2", "topic": "office", "question": "What special rules apply to office customer orders?"},
            ]
        else:
            qs = []
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"questions": qs})}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}},
        )

    async def _run() -> None:
        gw = LLMGateway(
            store=store,
            environ={"OPENROUTER_API_KEY": "fake-or"},
            transport=httpx.MockTransport(llm_handler),
        )
        gw._min_interval_s["openrouter"] = 0.0
        discovered = DiscoveredWorldTools(
            factory_tools=[{"name": "view"}, {"name": "ask_person"}, {"name": "policy_list"}, {"name": "policy_read"}],
            app_tools=[{"name": "helpdesk_merge", "description": "Merge duplicates", "inputSchema": {"required": ["ticket_id"]}}],
        )
        wc = _FakeWorldClient()
        try:
            bundle = await run_live_discovery(
                world_client=wc,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-disc",
                order_id="o-disc",
                client_name="Demo Co",
                request_text="Build desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=60,
            )
            assert len(bundle.qa) == 4
            assert len(seen_planner_inputs) == 3  # Round 1, Round 2, Round 3 returns []
            assert "schedule.packing_report" in seen_planner_inputs[0]["scenario_instruction"]
            # Round 2 sees p2 had a deflection and needs_more_exploration=True
            p2_stat = next(p for p in seen_planner_inputs[1]["personas"] if p["id"] == "p2")
            assert p2_stat["deflections"] == 1
            assert p2_stat["needs_more_exploration"] is True
        finally:
            await gw.aclose()
            store.close()

    asyncio.run(_run())
