"""Unit tests for Part A (A1 question bank, A2 discovery loop, A3 --discovery-only, A4 sent_wall_ms guard, A5 notice, A6 practice samples)."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest

from fake_halden_world import FakeHaldenWorld
from harness.autonomous_worker import AutonomousOrderWorker
from harness.cli import parse_config
from harness.config import HarnessConfig
from harness.discovery_mold import (
    _DEFLECTION_RE,
    _build_detail_followup,
    load_question_bank,
    load_question_bank_config,
    run_live_discovery,
)
from harness.front_door import DEFERRED_GUARD_SUMMARY, FrontDoor
from harness.llm_gateway import LLMGateway
from harness.practice_probe import run_practice_probe
from harness.relay import _extract_sent_wall_ms
from harness.safe_fallback import build_safe_fallback_release
from harness.storage import StateStore
from harness.world_client import DiscoveredWorldTools, WorldMCPClient

REPO_ROOT = Path(__file__).resolve().parents[1]
BANK_PATH = REPO_ROOT / "src" / "harness" / "larkspur_questions.yaml"


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def test_a1_question_bank_schema_counts_and_single_ask_known_facts() -> None:
    bank, bg_lines = load_question_bank_config(BANK_PATH)
    assert len(bank) == 43
    assert len(bg_lines) == 3
    by_persona = Counter(item["persona"] for item in bank)
    assert dict(by_persona) == {"aoife": 13, "roisin": 10, "declan": 10, "tomas": 10}

    assert bank[0]["question"] == "Which refunds need your approval?"
    assert bank[1]["question"] == "Where do we ask for your approval?"

    seen_topics: set[tuple[str, str]] = set()
    for item in bank:
        assert item["persona"] in ("roisin", "declan", "aoife", "tomas")
        assert item["topic"]
        assert item["why"]
        q = item["question"]
        assert 4 <= len(q.split()) <= 15, f"Too many words ({len(q.split())}): {q}"
        assert len(q) <= 200
        key = (item["persona"], item["topic"])
        assert key not in seen_topics
        seen_topics.add(key)

    by_topic = {item["topic"]: item for item in bank}
    assert by_topic["gift_card_orders"]["question"] == "Are there special rules for gift card orders?"
    assert by_topic["final_sale_orders"]["question"] == "Are there special rules for final sale orders?"
    assert by_topic["missing_details"]["question"] == "What if a customer doesn't give their order number?"
    assert by_topic["office_address_change"]["question"] == "Can office accounts change their delivery address?"
    assert by_topic["office_meal_swaps"]["question"] == "Can office accounts swap meals?"
    for no_fu in ("approval_which_refunds", "approval_channel", "packing_cutoffs", "missing_and_spoiled", "reply_signature"):
        assert by_topic[no_fu].get("allow_followup") is False
    assert [q["topic"] for q in bank[-3:]] == ["packing_cutoffs", "missing_and_spoiled", "reply_signature"]

    # C1 #4 & #5: templates are single-question, approval template deleted, _DEFLECTION_RE has no Larkspur strings
    ch_fu = _build_detail_followup("aoife", "chan", "Post requests in the #accounts channel.")
    off_fu = _build_detail_followup("tomas", "off", "Office accounts are billed on monthly invoices.")
    app_fu = _build_detail_followup("aoife", "app", "Large refunds require manager approval.")
    assert ch_fu is not None and "status" not in ch_fu.lower()
    assert off_fu is not None and "status" not in off_fu.lower()
    assert app_fu is not None and "rejected" not in app_fu.lower()
    for larkspur_str in ("office customers", "sunday evenings", "skips, pauses"):
        assert larkspur_str not in _DEFLECTION_RE.pattern.lower()


def test_a2_discovery_shared_counter_followups_and_no_retry_on_repeats(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    bank_file = tmp_path / "bank.yaml"
    bank_file.write_text(
        '- persona: aoife\n'
        '  topic: limit\n'
        '  question: "Which refunds need your approval?"\n'
        '  why: "limit"\n'
        '- persona: aoife\n'
        '  topic: repeat_topic\n'
        '  question: "What about credits?"\n'
        '  why: "repeat"\n'
        '- persona: tomas\n'
        '  topic: greeting_topic\n'
        '  question: "Anything else?"\n'
        '  why: "deflection"\n'
        '- persona: declan\n'
        '  topic: cutoff\n'
        '  question: "When are cutoffs?"\n'
        '  why: "cutoff"\n'
        '  allow_followup: false\n'
        '- persona: roisin\n'
        '  topic: merge\n'
        '  question: "How do we handle duplicate tickets?"\n'
        '  why: "merge"\n',
        encoding="utf-8",
    )

    class _FakeWorld:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def call_view(self) -> dict[str, Any]:
            return {
                "ok": True,
                "data": {
                    "personas": [
                        {"id": "aoife"},
                        {"id": "tomas"},
                        {"id": "declan"},
                        {"id": "roisin"},
                    ]
                },
            }

        async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "data": {"pages": []}}

        async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
            self.calls.append((persona_id, question))
            if persona_id == "aoife":
                # First question gives novel €300 reply; follow-up & second question repeat it
                return {"ok": True, "data": {"reply": "Refunds over €300 need approval in #accounts."}}
            if persona_id == "tomas":
                return {"ok": True, "data": {"reply": "I look after our office customers. What would you like to know?"}}
            if persona_id == "declan":
                return {"ok": True, "data": {"reply": "Boxes close at 18:00 local time before packing day."}}
            return {"ok": True, "data": {"reply": "Merge duplicate tickets into the original ticket."}}

    async def _run() -> None:
        wc = _FakeWorld()
        gw = LLMGateway(store=store, environ={})
        discovered = DiscoveredWorldTools(
            factory_tools=[{"name": "view"}, {"name": "ask_person"}],
            app_tools=[],
        )
        try:
            # Cap at 6 total calls across 5 primaries + follow-ups (Addendum #1 + C1 #1 slot reservation!)
            bundle = await run_live_discovery(
                world_client=wc,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-a2",
                order_id="o-a2",
                client_name="Demo",
                request_text="Build desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=6,
                question_bank_path=bank_file,
                ask_retry_delay_s=0.0,
            )
            # Call 1: aoife limit (novel €300) -> 6-1-1=4 >= 4 remaining -> Call 2: aoife followup naming €300 (repeats -> move on!)
            # Call 3: aoife repeat_topic (repeats -> NO followup!)
            # Call 4: tomas greeting_topic (greeting -> NO followup!)
            # Call 5: declan cutoff (allow_followup: false)
            # Call 6: roisin merge (all 5 primaries asked within cap 6!)
            assert len(wc.calls) == 6
            assert len(bundle.qa) == 6
            assert "€300" in wc.calls[1][1]
            assert bundle.qa[1]["source"] == "followup:limit"
            assert bundle.qa[2]["source"] == "bank:repeat_topic"
            assert bundle.qa[3]["source"] == "bank:greeting_topic"
            assert bundle.qa[4]["source"] == "bank:cutoff"
            assert bundle.qa[5]["source"] == "bank:merge"

            conv_lines = (tmp_path / "conversations" / "r-a2.jsonl").read_text(encoding="utf-8").splitlines()
            ask_lines = [json.loads(l) for l in conv_lines if json.loads(l).get("kind") == "ask_person"]
            assert len(ask_lines) == 6
        finally:
            await gw.aclose()
            store.close()

    asyncio.run(_run())


def test_c1_slot_reservation_asks_all_41_primaries_when_every_reply_novel(tmp_path: Path) -> None:
    """C1 #1 MUST: 41 primaries, every reply novel -> all 41 primaries asked, total calls <= 55."""
    store = _make_store(tmp_path)

    class _AllNovelWorld:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def call_view(self) -> dict[str, Any]:
            return {
                "ok": True,
                "data": {
                    "personas": [
                        {"id": "roisin"},
                        {"id": "declan"},
                        {"id": "aoife"},
                        {"id": "tomas"},
                    ]
                },
            }

        async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "data": {"pages": []}}

        async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
            self.calls.append((persona_id, question))
            n = len(self.calls)
            return {
                "ok": True,
                "data": {
                    "reply": f"Detailed unique business rule #{n} from {persona_id} answering: {question}"
                },
            }

    async def _run() -> None:
        wc = _AllNovelWorld()
        gw = LLMGateway(store=store, environ={})
        discovered = DiscoveredWorldTools(
            factory_tools=[{"name": "view"}, {"name": "ask_person"}],
            app_tools=[],
        )
        try:
            bundle = await run_live_discovery(
                world_client=wc,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-c1-reserve",
                order_id="o-c1-reserve",
                client_name="Demo",
                request_text="Build desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=55,
                question_bank_path=BANK_PATH,
                ask_retry_delay_s=0.0,
            )
            primaries = [q for q in bundle.qa if str(q.get("source", "")).startswith("bank:")]
            followups = [q for q in bundle.qa if str(q.get("source", "")).startswith("followup:")]
            assert len(primaries) == 43, f"Expected all 43 primaries, got {len(primaries)}"
            assert len(followups) == 12
            assert len(wc.calls) == 55
            assert len(bundle.qa) <= 55
        finally:
            await gw.aclose()
            store.close()

    asyncio.run(_run())


def test_c1_ask_person_retries_once_on_5xx_or_timeout_and_counts_both_attempts(tmp_path: Path) -> None:
    """C1 #2 MUST: 5xx/timeout retries once after delay, both attempts count toward cap, topic asked only on reply."""
    store = _make_store(tmp_path)
    bank_file = tmp_path / "retry_bank.yaml"
    bank_file.write_text(
        "background_lines:\n"
        '  - "i look after our office customers"\n'
        "questions:\n"
        "  - persona: aoife\n"
        "    topic: transient_503\n"
        '    question: "Which refunds need your approval?"\n'
        '    why: "t1"\n'
        "    allow_followup: false\n"
        "  - persona: declan\n"
        "    topic: double_timeout\n"
        '    question: "What goes into the weekly packing report?"\n'
        '    why: "t2"\n'
        "    allow_followup: false\n"
        "  - persona: tomas\n"
        "    topic: bg_line_test\n"
        '    question: "How do we recognise an office customer?"\n'
        '    why: "t3"\n',
        encoding="utf-8",
    )

    class _FlakyWorld:
        def __init__(self) -> None:
            self.attempts: list[tuple[str, str]] = []
            self.aoife_tries = 0

        async def call_view(self) -> dict[str, Any]:
            return {"ok": True, "data": {"personas": [{"id": "aoife"}, {"id": "declan"}, {"id": "tomas"}]}}

        async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True, "data": {"pages": []}}

        async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
            self.attempts.append((persona_id, question))
            if persona_id == "aoife":
                self.aoife_tries += 1
                if self.aoife_tries == 1:
                    raise RuntimeError("MCP HTTP 503 service_unavailable")
                return {"ok": True, "data": {"reply": "Refunds over €300 need approval in accounts."}}
            if persona_id == "declan":
                raise asyncio.TimeoutError("simulated ask_person timeout")
            return {"ok": True, "data": {"reply": "I look after our office customers. Happy to chat."}}

    async def _run() -> None:
        wc = _FlakyWorld()
        gw = LLMGateway(store=store, environ={})
        discovered = DiscoveredWorldTools(
            factory_tools=[{"name": "view"}, {"name": "ask_person"}],
            app_tools=[],
        )
        try:
            bundle = await run_live_discovery(
                world_client=wc,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-c1-retry",
                order_id="o-c1-retry",
                client_name="Demo",
                request_text="Build desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=55,
                question_bank_path=bank_file,
                ask_retry_delay_s=0.01,
            )
            # aoife: 2 attempts (503 -> ok); declan: 2 attempts (timeout -> timeout, NOT marked asked);
            # tomas: 1 attempt (matched YAML background_lines -> NO followup!) => 5 total attempts, 2 replies!
            assert len(wc.attempts) == 5
            assert len(bundle.qa) == 2
            assert [q["source"] for q in bundle.qa] == ["bank:transient_503", "bank:bg_line_test"]

            ledger = [
                json.loads(l)
                for l in (tmp_path / "ledger" / "r-c1-retry.jsonl").read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            disc = next(r for r in ledger if r.get("stage") == "discovery")
            assert disc["details"]["total_ask_calls"] == 5
            assert disc["details"]["questions_asked"] == 2
        finally:
            await gw.aclose()
            store.close()

    asyncio.run(_run())


def test_c1_polish_retry_reservation_deferred_end_pass_and_no_followup_retry(tmp_path: Path) -> None:
    """C1 final polish #2:
    (a) failures near cap never cut a later primary;
    (b) deferred retry_later topic is re-asked at the end when budget remains;
    (c) failed follow-up is never retried.
    """
    store = _make_store(tmp_path)

    async def _run() -> None:
        gw = LLMGateway(store=store, environ={})
        discovered = DiscoveredWorldTools(factory_tools=[{"name": "view"}, {"name": "ask_person"}], app_tools=[])
        try:
            # (a) 3 primaries, cap=3: primary #1 fails with 503 -> must NOT retry immediately (would cut #3);
            # primaries #2 and #3 both succeed!
            bank_a = tmp_path / "bank_a.yaml"
            bank_a.write_text(
                "questions:\n"
                "  - persona: aoife\n"
                "    topic: p1\n"
                '    question: "First primary?"\n'
                "    why: a\n"
                "    allow_followup: false\n"
                "  - persona: declan\n"
                "    topic: p2\n"
                '    question: "Second primary?"\n'
                "    why: b\n"
                "    allow_followup: false\n"
                "  - persona: roisin\n"
                "    topic: p3\n"
                '    question: "Third primary?"\n'
                "    why: c\n"
                "    allow_followup: false\n",
                encoding="utf-8",
            )

            class _WorldA:
                def __init__(self) -> None:
                    self.calls: list[str] = []

                async def call_view(self) -> dict[str, Any]:
                    return {"ok": True, "data": {"personas": [{"id": "aoife"}, {"id": "declan"}, {"id": "roisin"}]}}

                async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
                    return {"ok": True, "data": {"pages": []}}

                async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
                    self.calls.append(persona_id)
                    if persona_id == "aoife":
                        raise RuntimeError("HTTP 503 transient")
                    return {"ok": True, "data": {"reply": f"Substantive answer from {persona_id} for {question}."}}

            wa = _WorldA()
            ba = await run_live_discovery(
                world_client=wa,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-pol-a",
                order_id="o-pol-a",
                client_name="Demo",
                request_text="Desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=3,
                question_bank_path=bank_a,
                ask_retry_delay_s=0.0,
            )
            assert wa.calls == ["aoife", "declan", "roisin"]
            assert [q["source"] for q in ba.qa] == ["bank:p2", "bank:p3"]

            # (b) Deferred topic re-asked at the end when budget remains:
            # 3 entries, cap=3; p1 fails with 503 (later=2 -> 3-1-1=1 < 2 -> deferred to retry_later!),
            # p2 succeeds (total=2), p3 has identical question text to p2 (0 calls spent -> total still 2 < 3!),
            # so after last primary, retry_later re-asks p1 once more and succeeds (total=3)!
            bank_b = tmp_path / "bank_b.yaml"
            bank_b.write_text(
                "questions:\n"
                "  - persona: aoife\n"
                "    topic: p1\n"
                '    question: "First deferred primary?"\n'
                "    why: a\n"
                "    allow_followup: false\n"
                "  - persona: declan\n"
                "    topic: p2\n"
                '    question: "Shared question text?"\n'
                "    why: b\n"
                "    allow_followup: false\n"
                "  - persona: declan\n"
                "    topic: p3_dup_text\n"
                '    question: "Shared question text?"\n'
                "    why: c\n"
                "    allow_followup: false\n",
                encoding="utf-8",
            )

            class _WorldB:
                def __init__(self) -> None:
                    self.calls: list[str] = []
                    self.aoife_n = 0

                async def call_view(self) -> dict[str, Any]:
                    return {"ok": True, "data": {"personas": [{"id": "aoife"}, {"id": "declan"}]}}

                async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
                    return {"ok": True, "data": {"pages": []}}

                async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
                    self.calls.append(persona_id)
                    if persona_id == "aoife":
                        self.aoife_n += 1
                        if self.aoife_n == 1:
                            raise asyncio.TimeoutError("first attempt timed out")
                        return {"ok": True, "data": {"reply": "Recovered deferred answer from aoife on end pass."}}
                    return {"ok": True, "data": {"reply": "Substantive answer from declan on primary two."}}

            wb = _WorldB()
            bb = await run_live_discovery(
                world_client=wb,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-pol-b",
                order_id="o-pol-b",
                client_name="Demo",
                request_text="Desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=3,
                question_bank_path=bank_b,
                ask_retry_delay_s=0.0,
            )
            assert wb.calls == ["aoife", "declan", "aoife"]
            assert [q["source"] for q in bb.qa] == ["bank:p2", "bank_retry:p1"]

            # (c) Failed follow-up (503) is NEVER retried!
            bank_c = tmp_path / "bank_c.yaml"
            bank_c.write_text(
                "questions:\n"
                "  - persona: aoife\n"
                "    topic: p1_fu\n"
                '    question: "Which refunds need approval?"\n'
                "    why: a\n"
                "  - persona: declan\n"
                "    topic: p2\n"
                '    question: "What goes into packing report?"\n'
                "    why: b\n"
                "    allow_followup: false\n",
                encoding="utf-8",
            )

            class _WorldC:
                def __init__(self) -> None:
                    self.calls: list[tuple[str, str]] = []

                async def call_view(self) -> dict[str, Any]:
                    return {"ok": True, "data": {"personas": [{"id": "aoife"}, {"id": "declan"}]}}

                async def call_exact_factory_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
                    return {"ok": True, "data": {"pages": []}}

                async def call_ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
                    self.calls.append((persona_id, question))
                    if persona_id == "aoife" and "€300" in question:
                        raise RuntimeError("HTTP 503 on followup")
                    if persona_id == "aoife":
                        return {"ok": True, "data": {"reply": "Refunds above €300 need approval from finance."}}
                    return {"ok": True, "data": {"reply": "Include weekly skip and pause counts in packing report."}}

            wc = _WorldC()
            bc = await run_live_discovery(
                world_client=wc,  # type: ignore[arg-type]
                discovered=discovered,
                gateway=gw,
                store=store,
                run_id="r-pol-c",
                order_id="o-pol-c",
                client_name="Demo",
                request_text="Desk",
                virtual_now="2026-03-08T18:00:00Z",
                max_questions=10,
                question_bank_path=bank_c,
                ask_retry_delay_s=0.0,
            )
            # Exactly 3 calls: aoife primary, aoife followup (503, NOT retried!), declan primary!
            assert len(wc.calls) == 3
            assert [q["source"] for q in bc.qa] == ["bank:p1_fu", "bank:p2"]
        finally:
            await gw.aclose()
            store.close()

    asyncio.run(_run())


def test_a3_cli_and_discovery_only_mode_skips_builder_and_ships_fallback(tmp_path: Path) -> None:
    cfg, _, _ = parse_config(
        [
            "--env",
            "dev",
            "--mode",
            "runtime",
            "--discovery-only",
            "--question-bank",
            str(BANK_PATH),
            "--data-dir",
            str(tmp_path),
        ]
    )
    assert cfg.discovery_only is True
    assert cfg.question_bank_path == BANK_PATH

    # Run AutonomousOrderWorker end-to-end against FakeHaldenWorld in --discovery-only mode
    world = FakeHaldenWorld(wrap_inner_result=True)
    bank_file = tmp_path / "mini_bank.yaml"
    bank_file.write_text(
        '- persona: rosa\n'
        '  topic: tone\n'
        '  question: "How should we sign replies?"\n'
        '  why: "sig"\n'
        '  allow_followup: false\n',
        encoding="utf-8",
    )

    async def _run() -> None:
        cfg_run = HarnessConfig(
            env="dev",
            mode="runtime",
            data_dir=tmp_path,
            discovery_only=True,
            question_bank_path=bank_file,
        )
        store = _make_store(tmp_path)
        fd = FrontDoor(cfg_run, store)
        worker = AutonomousOrderWorker(
            cfg_run,
            store,
            fd,
            publish_mode="local",
            world_transport=world.transport(),
        )
        # Ensure builder & examiner are NEVER invoked (raise if called!)
        async def _must_not_run(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Builder/Examiner must not run in --discovery-only mode")

        worker.coder.build_or_repair = _must_not_run  # type: ignore[method-assign]
        worker.examiner.generate_holdout_suite = _must_not_run  # type: ignore[method-assign]
        worker.gateway = LLMGateway(store=store, environ={})  # Zero LLM keys -> tests deterministic Mold fallback!

        async def _fake_deploy(**kwargs: Any) -> dict[str, Any]:
            store.set_product_version(
                kwargs["product_id"],
                kwargs["version"],
                run_id=kwargs["run_id"],
                order_id=kwargs["order_id"],
            )
            return {"version": kwargs["version"], "commit_sha": kwargs["commit_sha"], "port": 0}

        worker.process_manager.deploy_version = _fake_deploy  # type: ignore[method-assign]
        fd.order_runner = worker
        try:
            sub1 = await fd.submit_order(
                {
                    "order_id": "ord-1",
                    "run_id": "run-disc-only",
                    "kind": "new_product",
                    "client_name": "Demo Co",
                    "request_text": "Build desk",
                    "virtual_now": "2026-03-08T18:00:00Z",
                    "world": {
                        "mcp_url": "https://simhours.10academy.org/api/mcp",
                        "factory_token": world.factory_token,
                        "app_token": world.app_token,
                    },
                }
            )
            pid = sub1["product_id"]
            await fd.drain_background_tasks(timeout=15.0)
            st1 = store.get_order("ord-1", run_id="run-disc-only")
            assert st1 is not None and st1.state == "live" and st1.release == "1.0.0"
            assert len(world.build_completes) == 1
            # A6: practice-samples-<run_id>.json created!
            assert (tmp_path / "logs" / "practice-samples-run-disc-only.json").exists()

            # Change order in --discovery-only mode -> safe fallback v2 immediately!
            await fd.submit_order(
                {
                    "order_id": "chg-1",
                    "run_id": "run-disc-only",
                    "kind": "change",
                    "product_id": pid,
                    "client_name": "Demo Co",
                    "request_text": "Change cutoff",
                    "virtual_now": "2026-03-10T13:00:00Z",
                    "world": {
                        "mcp_url": "https://simhours.10academy.org/api/mcp",
                        "factory_token": world.factory_token,
                        "app_token": world.app_token,
                    },
                }
            )
            await fd.drain_background_tasks(timeout=15.0)
            assert len(world.change_lives) == 1

            # Verify ledger recorded "builder skipped by design" for both v1 and v2
            ledger_lines = [
                json.loads(l)
                for l in (tmp_path / "ledger" / "run-disc-only.jsonl").read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            skipped = [
                r
                for r in ledger_lines
                if (r.get("details") or {}).get("reason") == "builder skipped by design"
            ]
            assert len(skipped) == 2
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def test_a4_deliver_guard_from_sent_wall_ms_logs_lag_and_never_errors(tmp_path: Path) -> None:
    # Verify sent_wall_ms extraction across all Relay envelope shapes
    assert _extract_sent_wall_ms({"sent_wall_ms": 1700000000000}) == 1700000000000
    assert _extract_sent_wall_ms({"sent_at": "2026-12-18T16:37:19.246000+00:00"}) == 1797611839246
    assert _extract_sent_wall_ms({"deadline_ms": 1797611899246}) == 1797611839246

    async def _run() -> None:
        cfg = HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path)
        store = _make_store(tmp_path)
        store.set_product_version("p-guard", "1.0.0", run_id="r-a4", order_id="o-1")
        fd = FrontDoor(cfg, store)

        async def _slow_handler(args: dict[str, Any], ver: str) -> dict[str, Any]:
            if args["request_id"] == "REQ-CRASH":
                raise RuntimeError("simulated upstream failure")
            if args["request_id"] == "REQ-SLOW":
                await asyncio.sleep(2.0)
            return {"status": "handled", "summary": "ok"}

        fd.set_deliver_handler(_slow_handler)
        try:
            now_ms = int(time.time() * 1000)

            # 1. Normal fast delivery logs receipt_lag_ms
            r_ok = await fd.deliver(
                {"product_id": "p-guard", "request_id": "REQ-OK", "kind": "ticket.created", "virtual_now": "2026-03-09T09:00:00Z", "payload": {"ticket_id": "T1"}},
                sent_wall_ms=now_ms - 350,
                receipt_wall_ms=now_ms,
                guard_ms=50_000,
            )
            assert r_ok["status"] == "handled"

            # 2. Slow handler times out against sent_wall_ms + guard_ms -> deferred, NEVER error!
            r_slow = await fd.deliver(
                {"product_id": "p-guard", "request_id": "REQ-SLOW", "kind": "ticket.created", "virtual_now": "2026-03-09T09:01:00Z", "payload": {"ticket_id": "T2"}},
                sent_wall_ms=int(time.time() * 1000) - 100,
                receipt_wall_ms=int(time.time() * 1000),
                guard_ms=250,
            )
            assert r_slow["status"] == "deferred"
            assert r_slow["summary"] == DEFERRED_GUARD_SUMMARY

            # 3. Already past sent_wall_ms + 50s upon receipt -> deferred immediately before dispatch!
            r_late = await fd.deliver(
                {"product_id": "p-guard", "request_id": "REQ-LATE", "kind": "ticket.created", "virtual_now": "2026-03-09T09:02:00Z", "payload": {"ticket_id": "T3"}},
                sent_wall_ms=int(time.time() * 1000) - 51_000,
                receipt_wall_ms=int(time.time() * 1000),
                guard_ms=50_000,
            )
            assert r_late["status"] == "deferred"
            assert r_late["summary"] == DEFERRED_GUARD_SUMMARY

            # 4. Handler exception -> deferred, NEVER error, logs exact exception_type!
            r_crash = await fd.deliver(
                {"product_id": "p-guard", "request_id": "REQ-CRASH", "kind": "ticket.created", "virtual_now": "2026-03-09T09:03:00Z", "payload": {"ticket_id": "T4"}},
                sent_wall_ms=int(time.time() * 1000) - 120,
                receipt_wall_ms=int(time.time() * 1000),
                guard_ms=50_000,
            )
            assert r_crash["status"] == "deferred"
            assert r_crash["summary"] == DEFERRED_GUARD_SUMMARY

            deliv_rows = [
                json.loads(l)
                for l in (tmp_path / "deliveries" / "r-a4.jsonl").read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            assert len(deliv_rows) == 4
            assert deliv_rows[0]["receipt_lag_ms"] == 350
            assert deliv_rows[1]["exception_type"] == "TimeoutError"
            assert deliv_rows[2]["exception_type"] == "DeadlineExceededBeforeDispatch"
            assert deliv_rows[3]["exception_type"] == "RuntimeError"
        finally:
            store.close()

    asyncio.run(_run())


def test_a5_fallback_notice_uses_actual_status_enum_open_not_with_person(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        product_root = tmp_path / "products" / "fb-enum"
        product_root.mkdir(parents=True)
        import subprocess
        subprocess.run(["git", "-C", str(product_root), "init", "-b", "main"], check=True, capture_output=True)
        mold = {
            "product_id": "fb-enum",
            "version": "1.0.0",
            "world_tools": {
                "app_tool_names": ["helpdesk_set_status"],
                "app_tools": [
                    {
                        "name": "helpdesk_set_status",
                        "inputSchema": {
                            "properties": {"status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]}},
                            "required": ["ticket_id", "status", "idempotency_key"],
                        },
                    }
                ],
            },
        }
        build_safe_fallback_release(
            product_root=product_root,
            mold=mold,
            run_id="r-a5",
            order_id="o-a5",
            issue_number=1,
            failed_verdicts=[],
            store=store,
        )
        notice = (product_root / "FALLBACK_NOTICE.md").read_text(encoding="utf-8")
        assert "`open`" in notice
        assert "with_person" not in notice
    finally:
        store.close()
