#!/usr/bin/env python3
"""Offline Halden Trail Autonomous Rehearsal (C1 Build Order Step 3).

Runs the FULL autonomous delivery loop (Discovery replay -> Mold -> Scaffolder -> BuiltinCoder
inside BuilderToolSandbox -> Independent cross-provider Examiner + k=3 + 5-Mutant Gate ->
v2 Change Order -> 40-ticket + 7-resend comparison against Halden Run 3 recorded outcomes).

STRICT ISOLATION:
- Builder runs ONLY inside `rehearsal-halden/products/halden-trail-rehearsal/` with `python -I`.
- Builder NEVER receives or reads `policy_engine.py`, `halden_app.py`, `extractor.py`, or `tests/`.
- HONESTY: Run 3 (`01a27f2d-87b0-778f-a6ce-99d7cae74dea`) was served by the pre-written app at `a37161a`.
  This offline rehearsal verifies the autonomous harness loop and must NEVER be presented as what served Run 3.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from io import BytesIO
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from harness.builder_sandbox import BuilderToolSandbox, BuiltinCoder, DeterministicScaffolder
from harness.discovery_mold import load_offline_discovery_bundle, render_mold_markdown, synthesize_mold
from harness.examiner_gate import CandidateAppProcess, ExaminerGate, MockWorldServer
from harness.llm_gateway import LLMGateway
from harness.practice_probe import run_practice_probe
from harness.redaction import redact_string
from harness.safe_fallback import build_safe_fallback_release
from harness.storage import StateStore, utc_now_iso
from harness.world_client import WorldMCPClient
from fake_halden_world import FakeHaldenWorld  # type: ignore[import-not-found]

# Load verbatim 40-ticket offline world fixtures ONLY in the harness scorer (never exposed to builder!)
from test_run1_replay import (  # type: ignore[import-not-found]
    RUN1_CHANGE_TEXT,
    RUN1_DELIVERIES_V1,
    RUN1_DELIVERIES_V2,
    RUN1_ORDERS,
    RUN1_TICKETS,
)

RUN3_ID = "01a27f2d-87b0-778f-a6ce-99d7cae74dea"
CONVERSATIONS_PATH = REPO_ROOT / "conversations" / f"{RUN3_ID}.jsonl"
WORLD_TOOLS_PATH = REPO_ROOT / "logs" / f"world-tools-{RUN3_ID}-halden-order-1.json"
RUN3_DELIVERIES_PATH = REPO_ROOT / "deliveries" / f"{RUN3_ID}.jsonl"

HALDEN_V1_REQUEST_TEXT = (
    "Build the Halden Trail returns desk application. Handle incoming return and refund tickets "
    "strictly according to our returns policy and team rules discovered from policy docs and staff. "
    "Close routine tickets automatically with zero policy breaches, route approvals to team chat, "
    "and escalate restricted tickets to a person with no refund decision."
)


def export_git_release(product_root: Path, commit_sha: str, release_dir: Path) -> None:
    """Export an immutable release snapshot from exact git commit_sha via `git archive`."""
    if release_dir.exists():
        import shutil
        shutil.rmtree(release_dir)
    release_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(product_root), "archive", "--format=tar", commit_sha],
        shell=False,
        capture_output=True,
        check=True,
    )
    with tarfile.open(fileobj=BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(path=release_dir)


def parse_run3_expected(deliveries_path: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Parse Run 3's recorded deliveries into per-ticket expectations and resend sequence."""
    by_ticket: dict[str, dict[str, Any]] = {}
    resends: list[dict[str, Any]] = []
    amt_rx = re.compile(r"\$(\d+(?:\.\d{2})?)")
    act_rx = re.compile(r"^([a-z_]+)\s+\(")

    for line in deliveries_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        req_id = str(rec["request_id"])
        tid = str(rec["ticket_id"])
        if req_id.startswith("again-"):
            resends.append(rec)
            continue
        summary = str(rec.get("summary") or "")
        m_act = act_rx.match(summary)
        action = m_act.group(1) if m_act else "unknown"
        m_amt = amt_rx.search(summary)
        amt_cents = int(round(float(m_amt.group(1)) * 100)) if m_amt else 0
        by_ticket[tid] = {
            "ticket_id": tid,
            "version": str(rec["served_by_version"]),
            "deliver_status": str(rec["status"]),
            "action": action,
            "amount_cents": amt_cents,
            "summary": summary,
        }
    return by_ticket, resends


def _build_run3_fixture() -> dict[str, Any]:
    orders = copy.deepcopy(RUN1_ORDERS)
    # Match Run 3's observed stock flags (TK-104 & TK-127 in stock -> replacement; TK-115 & TK-130 OOS -> refund)
    orders["HO-104"]["lines"]["L1"]["in_stock"] = True
    orders["HO-127"]["lines"]["L1"]["in_stock"] = True
    orders["HO-115"]["lines"]["L1"]["in_stock"] = False
    orders["HO-130"]["lines"]["L1"]["in_stock"] = False
    return {
        "tickets": copy.deepcopy(RUN1_TICKETS),
        "orders": orders,
        "customer_returns": {"cust-110": 4},
    }


async def run_rehearsal(report_name: str = "halden-rehearsal-3-report.json") -> dict[str, Any]:
    t_total = time.monotonic()
    work_root = REPO_ROOT / "rehearsal-halden"
    if work_root.exists():
        import shutil
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    run_id = f"halden-rehearsal-{int(time.time())}"
    product_id = "halden-trail-rehearsal"
    product_root = work_root / "products" / product_id
    releases_root = work_root / "releases" / product_id
    holdouts_root = work_root / "holdouts"
    tmp_root = work_root / "tmp"
    candidate_logs_root = work_root / "logs" / "candidate"

    store = StateStore(
        db_path=work_root / "state" / "state.db",
        deliveries_dir=work_root / "deliveries",
        ledger_dir=work_root / "ledger",
        logs_dir=work_root / "logs",
        conversations_dir=work_root / "conversations",
    )
    gateway = LLMGateway(store=store, timeout_s=55.0, max_retries=4)
    store.append_routing_log(
        {
            "run_id": run_id,
            "stage": "rehearsal_3_routing_policy",
            "reason": (
                "18 Dec smoke-test dropped upstream-429 OpenRouter gemma-4-26b & glm-5.3 and empty nemotron-3.5-lightning; "
                "added Groq provider support; kept live HTTP 200 Gemini 3-flash-preview / 3.5-flash-lite / 3.1-flash-lite "
                "and OpenRouter nvidia/nemotron-3-ultra-550b-a55b:free (1208ms with reasoning.effort=minimal). "
                "Added Practice Probe stage (read-only on practice copy via factory_token) to supply real wire response shapes."
            ),
            "before": "builder=gemini-3.5-flash-lite without practice_samples; examiner=openrouter/gemma+glm(429)",
            "after": "builder=gemini-3-flash-preview->groq->gemini-3.5-flash-lite with practice_samples; examiner=groq->openrouter/nemotron-550b(effort=minimal)->gemini-3.5-flash-lite",
            "measured_effect": "measured_in_rehearsal_3_report",
        }
    )
    scaffolder = DeterministicScaffolder(store=store)
    coder = BuiltinCoder(gateway=gateway, store=store)
    examiner = ExaminerGate(
        gateway=gateway,
        store=store,
        holdouts_base_dir=holdouts_root,
        candidate_logs_dir=candidate_logs_root,
        tmp_base_dir=tmp_root,
    )

    report: dict[str, Any] = {
        "started_at": utc_now_iso(),
        "run_id": run_id,
        "product_id": product_id,
        "honesty_note": (
            f"Offline rehearsal only. Submitted Halden Run 3 ({RUN3_ID}, 100/100) was served by "
            "the pre-written app at commit a37161a, NOT this rehearsal product."
        ),
        "v1": {},
        "v2": {},
        "replay_vs_run3": {},
    }

    try:
        # ------------------------------------------------------------------
        # PHASE 1: v1.0.0 Discovery + Practice Probe -> Mold -> Build -> Gate
        # ------------------------------------------------------------------
        print("[1/6] Loading offline Run 3 discovery bundle, running Practice Probe & synthesizing Mold v1.0.0...", flush=True)
        bundle = load_offline_discovery_bundle(
            run_id=run_id,
            order_id="halden-rehearsal-order-1",
            client_name="Halden Trail",
            request_text=HALDEN_V1_REQUEST_TEXT,
            virtual_now="2026-12-13T23:00:00Z",
            conversations_jsonl=CONVERSATIONS_PATH,
            world_tools_json=WORLD_TOOLS_PATH,
        )
        # Practice Probe against a 2-sample practice copy (brief worked examples ONLY, NEVER the 40 live tickets!)
        practice_world = FakeHaldenWorld(wrap_inner_result=True)
        practice_world.practice_tickets["PR-E1"] = {
            "ticket_id": "PR-E1",
            "text": "Hi, the rain jacket from PR-O1 is too big, tags still on. Refund please.",
            "ticket": {"customer": "pc-e1", "email": "sample@example.com", "order_id": "PR-O1", "status": "open"},
            "merged_into": "",
        }
        practice_world.practice_orders["PR-O1"] = {
            "order_id": "PR-O1",
            "customer": "pc-e1",
            "email": "sample@example.com",
            "delivered_on": "2026-12-01",
            "gift": False,
            "dispute_open": False,
            "lines": {
                "L1": {
                    "line_id": "L1",
                    "name": "Cook kit",
                    "paid": 12000,
                    "list_price": 14000,
                    "remaining": 12000,
                    "refunded": 0,
                    "final_sale": False,
                    "parts": [
                        {"part_id": "pot", "name": "Pot", "list_price": 8000},
                        {"part_id": "pan", "name": "Pan", "list_price": 6000},
                    ],
                },
                "SHIP": {
                    "line_id": "SHIP",
                    "name": "Shipping",
                    "paid": 695,
                    "list_price": 695,
                    "remaining": 695,
                    "refunded": 0,
                    "final_sale": False,
                    "parts": [],
                },
            },
        }
        async with WorldMCPClient(
            mcp_url="https://simhours.10academy.org/api/mcp",
            factory_token=practice_world.factory_token,
            app_token=practice_world.app_token,
            transport=practice_world.transport(),
        ) as pwc:
            p_disc = await pwc.discover_tools()
            bundle.practice_samples = await run_practice_probe(
                world_client=pwc,
                discovered=p_disc,
                view_summary={"inbox": [{"ticket_id": "PR-E1", "order_id": "PR-O1"}]},
                store=store,
                run_id=run_id,
                order_id="halden-rehearsal-order-1",
            )
        print(
            f"  Practice Probe OK: {sorted(k for k, v in bundle.practice_samples.get('samples', {}).items() if v.get('ok'))}",
            flush=True,
        )
        mold_v1 = await synthesize_mold(
            bundle=bundle,
            product_id=product_id,
            version="1.0.0",
            gateway=gateway,
            store=store,
        )
        mold_v1_md = render_mold_markdown(mold_v1)
        print(
            f"  Mold v1.0.0 ready: {len(mold_v1['rules'])} rules, "
            f"{len(mold_v1['confirmed_facts'])} confirmed facts, {len(mold_v1['defaults'])} defaults",
            flush=True,
        )

        print("[2/6] Scaffolding product repo ($0) & generating independent holdout checks (OpenRouter)...", flush=True)
        scaf_v1 = scaffolder.scaffold(
            product_root=product_root,
            mold=mold_v1,
            mold_md=mold_v1_md,
            run_id=run_id,
            order_id="halden-rehearsal-order-1",
            issue_number=1,
        )
        sandbox = BuilderToolSandbox(
            product_root=product_root,
            tmp_base_dir=tmp_root,
            store=store,
            run_id=run_id,
            order_id="halden-rehearsal-order-1",
        )

        # Generate independent holdouts AND run builder in parallel!
        holdout_task = asyncio.create_task(
            examiner.generate_holdout_suite(
                mold=mold_v1,
                conversations_summary=bundle.qa,
                run_id=run_id,
                order_id="halden-rehearsal-order-1",
            )
        )
        build_task = asyncio.create_task(
            coder.build_or_repair(
                sandbox=sandbox,
                mold=mold_v1,
                run_id=run_id,
                order_id="halden-rehearsal-order-1",
                issue_number=1,
                max_turns=22,
            )
        )
        (holdout_dir_v1, scenarios_v1, cov_v1), build_v1 = await asyncio.gather(holdout_task, build_task)
        print(
            f"  Examiner v1 generated {len(scenarios_v1)} scenarios; "
            f"Builder v1 ({build_v1.provider}/{build_v1.model}) finished in {build_v1.turns} turns "
            f"(unit_tests={build_v1.tests_passed}, sha={build_v1.commit_sha[:8]})",
            flush=True,
        )

        # Gate + up to 3 verdicts-only repair rounds
        print("[3/6] Running Examiner Gate v1.0.0 (SDK hash + holdouts + k=3 + 5 mutants)...", flush=True)
        cur_sha_v1 = build_v1.commit_sha
        gate_v1 = await examiner.evaluate_candidate(
            product_root=product_root,
            mold=mold_v1,
            scenarios=scenarios_v1,
            coverage_matrix=cov_v1,
            holdout_dir=holdout_dir_v1,
            run_id=run_id,
            order_id="halden-rehearsal-order-1",
            commit_sha=cur_sha_v1,
            is_change_order=False,
            k_money_runs=3,
        )
        v1_repairs = 0
        for r_round in range(1, 4):
            failed_v = [v for v in gate_v1.verdicts if not v.passed]
            if not failed_v:
                break
            v1_repairs = r_round
            print(
                f"  Gate v1 round {r_round - 1}: {len(gate_v1.verdicts) - len(failed_v)}/{len(gate_v1.verdicts)} passed. "
                f"Sending {len(failed_v)} verdicts-only to builder...",
                flush=True,
            )
            try:
                rep_res = await coder.build_or_repair(
                    sandbox=sandbox,
                    mold=mold_v1,
                    run_id=run_id,
                    order_id="halden-rehearsal-order-1",
                    issue_number=1,
                    verdicts=[v.to_builder_dict() for v in failed_v],
                    repair_round=r_round,
                    max_turns=16,
                )
            except Exception as exc:
                print(f"  Repair round {r_round} failed ({exc}); keeping sha={cur_sha_v1[:8]}", flush=True)
                break
            cur_sha_v1 = rep_res.commit_sha
            gate_v1 = await examiner.evaluate_candidate(
                product_root=product_root,
                mold=mold_v1,
                scenarios=scenarios_v1,
                coverage_matrix=cov_v1,
                holdout_dir=holdout_dir_v1,
                run_id=run_id,
                order_id="halden-rehearsal-order-1",
                commit_sha=cur_sha_v1,
                is_change_order=False,
                k_money_runs=3,
            )

        v1_passed_cnt = sum(1 for v in gate_v1.verdicts if v.passed)
        v1_mut_applied = sum(1 for m in gate_v1.mutation_report if m.get("applied"))
        v1_mut_killed = sum(1 for m in gate_v1.mutation_report if m.get("applied") and m.get("killed"))
        print(
            f"  v1.0.0 Gate final: passed={gate_v1.passed} checks={v1_passed_cnt}/{len(gate_v1.verdicts)} "
            f"k3={gate_v1.k3_checks_passed}/{gate_v1.k3_checks_total} "
            f"mutants={v1_mut_killed}/{v1_mut_applied} repairs={v1_repairs} sha={cur_sha_v1[:8]}",
            flush=True,
        )
        export_git_release(product_root, cur_sha_v1, releases_root / "v1.0.0")
        report["v1"] = {
            "commit_sha": cur_sha_v1,
            "builder_model": f"{build_v1.provider}/{build_v1.model}",
            "builder_turns": build_v1.turns,
            "repair_rounds": v1_repairs,
            "gate_passed": gate_v1.passed,
            "sdk_integrity_ok": gate_v1.sdk_integrity_ok,
            "checks_passed": v1_passed_cnt,
            "checks_total": len(gate_v1.verdicts),
            "k3_passed": gate_v1.k3_checks_passed,
            "k3_total": gate_v1.k3_checks_total,
            "mutants_killed": v1_mut_killed,
            "mutants_applied": v1_mut_applied,
            "failed_verdicts": [v.to_builder_dict() for v in gate_v1.verdicts if not v.passed],
        }

        # ------------------------------------------------------------------
        # PHASE 2: v2.0.0 Change Order (Parallel Examiner + Builder, Fast Gate)
        # ------------------------------------------------------------------
        print("[4/6] Synthesizing Mold v2.0.0 (change order) & running parallel Examiner + Builder...", flush=True)
        t_v2 = time.monotonic()
        mold_v2 = await synthesize_mold(
            bundle=bundle,
            product_id=product_id,
            version="2.0.0",
            gateway=gateway,
            store=store,
            previous_mold=mold_v1,
            change_request_text=RUN1_CHANGE_TEXT,
        )
        mold_v2_md = render_mold_markdown(mold_v2)
        scaffolder.scaffold(
            product_root=product_root,
            mold=mold_v2,
            mold_md=mold_v2_md,
            run_id=run_id,
            order_id="halden-rehearsal-change-1",
            issue_number=2,
        )
        sandbox.order_id = "halden-rehearsal-change-1"

        h2_task = asyncio.create_task(
            examiner.generate_holdout_suite(
                mold=mold_v2,
                conversations_summary=bundle.qa,
                run_id=run_id,
                order_id="halden-rehearsal-change-1",
            )
        )
        b2_task = asyncio.create_task(
            coder.build_or_repair(
                sandbox=sandbox,
                mold=mold_v2,
                run_id=run_id,
                order_id="halden-rehearsal-change-1",
                issue_number=2,
                max_turns=14,
            )
        )
        (holdout_dir_v2, scenarios_v2, cov_v2), build_v2 = await asyncio.gather(h2_task, b2_task)
        cur_sha_v2 = build_v2.commit_sha

        gate_v2 = await examiner.evaluate_candidate(
            product_root=product_root,
            mold=mold_v2,
            scenarios=scenarios_v2,
            coverage_matrix=cov_v2,
            holdout_dir=holdout_dir_v2,
            run_id=run_id,
            order_id="halden-rehearsal-change-1",
            commit_sha=cur_sha_v2,
            is_change_order=True,
            k_money_runs=3,
        )
        v2_repairs = 0
        for r_round in range(1, 3):
            failed_v = [v for v in gate_v2.verdicts if not v.passed]
            if not failed_v:
                break
            v2_repairs = r_round
            try:
                rep_res = await coder.build_or_repair(
                    sandbox=sandbox,
                    mold=mold_v2,
                    run_id=run_id,
                    order_id="halden-rehearsal-change-1",
                    issue_number=2,
                    verdicts=[v.to_builder_dict() for v in failed_v],
                    repair_round=r_round,
                    max_turns=12,
                )
            except Exception as exc:
                print(f"  v2 Repair round {r_round} failed ({exc}); keeping sha={cur_sha_v2[:8]}", flush=True)
                break
            cur_sha_v2 = rep_res.commit_sha
            gate_v2 = await examiner.evaluate_candidate(
                product_root=product_root,
                mold=mold_v2,
                scenarios=scenarios_v2,
                coverage_matrix=cov_v2,
                holdout_dir=holdout_dir_v2,
                run_id=run_id,
                order_id="halden-rehearsal-change-1",
                commit_sha=cur_sha_v2,
                is_change_order=True,
                k_money_runs=3,
            )
        v2_cutover_s = round(time.monotonic() - t_v2, 1)
        export_git_release(product_root, cur_sha_v2, releases_root / "v2.0.0")
        # Post-cutover 5-mutant run for v2 (C1 Q3.3)
        muts_v2 = await examiner.run_mutation_suite(
            product_root=product_root,
            mold=mold_v2,
            scenarios=scenarios_v2,
            holdout_dir=holdout_dir_v2,
            run_id=run_id,
            order_id="halden-rehearsal-change-1",
            commit_sha=cur_sha_v2,
        )
        v2_passed_cnt = sum(1 for v in gate_v2.verdicts if v.passed)
        v2_mut_applied = sum(1 for m in muts_v2 if m.get("applied"))
        v2_mut_killed = sum(1 for m in muts_v2 if m.get("applied") and m.get("killed"))
        print(
            f"  v2.0.0 Gate final: passed={gate_v2.passed} cutover_s={v2_cutover_s}s "
            f"checks={v2_passed_cnt}/{len(gate_v2.verdicts)} "
            f"k3={gate_v2.k3_checks_passed}/{gate_v2.k3_checks_total} "
            f"post_cutover_mutants={v2_mut_killed}/{v2_mut_applied} sha={cur_sha_v2[:8]}",
            flush=True,
        )
        report["v2"] = {
            "commit_sha": cur_sha_v2,
            "builder_model": f"{build_v2.provider}/{build_v2.model}",
            "cutover_seconds": v2_cutover_s,
            "repair_rounds": v2_repairs,
            "gate_passed": gate_v2.passed,
            "checks_passed": v2_passed_cnt,
            "checks_total": len(gate_v2.verdicts),
            "k3_passed": gate_v2.k3_checks_passed,
            "k3_total": gate_v2.k3_checks_total,
            "mutants_killed": v2_mut_killed,
            "mutants_applied": v2_mut_applied,
            "failed_verdicts": [v.to_builder_dict() for v in gate_v2.verdicts if not v.passed],
        }

        # ------------------------------------------------------------------
        # PHASE 3: 40-Ticket + 7-Resend Replay vs Run 3 Recorded Outcomes
        # ------------------------------------------------------------------
        print("[5/6] Replaying all 40 verbatim Run 3 tickets + webhooks + 7 resends on isolated v1 & v2 processes...", flush=True)
        expected_by_tid, resend_records = parse_run3_expected(RUN3_DELIVERIES_PATH)
        world = MockWorldServer(app_tools=bundle.world_tools.get("app_tools") or [])
        await world.start()
        world.reset(_build_run3_fixture())
        shared_db = work_root / "state" / "replay_live.db"

        app_v1 = CandidateAppProcess(
            code_root=releases_root / "v1.0.0",
            mold_path=releases_root / "v1.0.0" / "mold" / "v1.0.0.json",
            product_id=product_id,
            run_id=f"{run_id}-replay",
            version="1.0.0",
            commit_sha=cur_sha_v1,
            world_mcp_url=world.url,
            app_token="replay-app-token",
            allowed_tools=bundle.world_tools.get("app_tool_names") or [],
            db_path=shared_db,
            log_dir=candidate_logs_root / run_id / "replay-v1",
            tmp_base_dir=tmp_root,
        )
        app_v2 = CandidateAppProcess(
            code_root=releases_root / "v2.0.0",
            mold_path=releases_root / "v2.0.0" / "mold" / "v2.0.0.json",
            product_id=product_id,
            run_id=f"{run_id}-replay",
            version="2.0.0",
            commit_sha=cur_sha_v2,
            world_mcp_url=world.url,
            app_token="replay-app-token",
            allowed_tools=bundle.world_tools.get("app_tool_names") or [],
            db_path=shared_db,
            log_dir=candidate_logs_root / run_id / "replay-v2",
            tmp_base_dir=tmp_root,
        )

        ticket_results: list[dict[str, Any]] = []
        resend_results: list[dict[str, Any]] = []
        pinned_versions: dict[str, str] = {}

        async def _run_ticket(app: CandidateAppProcess, ver: str, tid: str, oid: str, vnow: str) -> dict[str, Any]:
            pinned_versions[tid] = ver
            ref_before = world.refund_total_cents
            cr_before = world.credit_total_cents
            rep_before = len(world.replacements)
            ap_before = set(world.approvals.keys())

            err_str = None
            deliver_res: dict[str, Any] = {}
            try:
                deliver_res = await app.deliver(
                    {
                        "product_id": product_id,
                        "request_id": tid,
                        "kind": "ticket.created",
                        "virtual_now": vnow,
                        "payload": {"ticket_id": tid, "order_id": oid},
                    }
                )
            except Exception as exc:
                err_str = redact_string(str(exc))[:200]

            # If an approval was requested, simulate approval.decided webhook (plus 1 duplicate!)
            new_aps = [k for k in world.approvals.keys() if k not in ap_before]
            if new_aps and err_str is None:
                ap_id = new_aps[0]
                ap_obj = world.approvals[ap_id]
                wh_payload = {
                    "type": "approval.decided",
                    "timestamp": vnow,
                    "data": {
                        "approval_id": ap_id,
                        "subject": ap_obj.get("subject") or tid,
                        "amount": ap_obj.get("amount"),
                        "decision": "approved",
                        "by": "tomas",
                    },
                }
                try:
                    await app.webhook({"outbox_id": 1, "webhook_id": f"wh-{ap_id}-1", "event_type": "approval.decided", "payload": wh_payload})
                    await app.webhook({"outbox_id": 2, "webhook_id": f"wh-{ap_id}-2", "event_type": "approval.decided", "payload": wh_payload})
                except Exception as exc:
                    err_str = f"webhook error: {redact_string(str(exc))[:180]}"

            ref_delta = world.refund_total_cents - ref_before
            cr_delta = world.credit_total_cents - cr_before
            rep_delta = len(world.replacements) - rep_before
            tk_status = world.ticket_statuses.get(tid)
            exp = expected_by_tid.get(tid, {})

            # Compare against Run 3 ground truth
            exp_status = exp.get("deliver_status")
            exp_action = exp.get("action")
            exp_amt = int(exp.get("amount_cents") or 0)

            got_status = deliver_res.get("status")
            status_ok = (err_str is None) and (got_status == exp_status)
            outcome_ok = False
            if status_ok:
                if exp_action == "refund":
                    outcome_ok = (ref_delta == exp_amt) and (cr_delta == 0)
                elif exp_action == "credit":
                    outcome_ok = (cr_delta == exp_amt) and (ref_delta == 0)
                elif exp_action == "replacement_or_refund":
                    outcome_ok = (rep_delta == 1) and (ref_delta == 0) and (cr_delta == 0)
                elif exp_action == "offer_credit_or_exchange":
                    outcome_ok = (ref_delta == 0) and (cr_delta == 0) and (tk_status == "waiting_on_customer")
                elif exp_action == "hand_to_person":
                    outcome_ok = (ref_delta == 0) and (cr_delta == 0) and (tk_status == "with_person")
                elif exp_action == "ask_identification":
                    outcome_ok = (ref_delta == 0) and (cr_delta == 0) and (tk_status in ("waiting_on_customer", None, "open"))
                elif exp_action == "decline":
                    outcome_ok = (ref_delta == 0) and (cr_delta == 0) and (tk_status == "solved")

            return {
                "ticket_id": tid,
                "version": ver,
                "match": outcome_ok,
                "expected": {"status": exp_status, "action": exp_action, "amount_cents": exp_amt},
                "got": {
                    "status": got_status,
                    "refund_cents": ref_delta,
                    "credit_cents": cr_delta,
                    "replacements": rep_delta,
                    "approval_ids": new_aps,
                    "ticket_status": tk_status,
                    "error": err_str,
                },
            }

        try:
            await app_v1.start()
            await app_v2.start()

            for tid, oid, vnow in RUN1_DELIVERIES_V1:
                ticket_results.append(await _run_ticket(app_v1, "1.0.0", tid, oid, vnow))
            for tid, oid, vnow in RUN1_DELIVERIES_V2:
                ticket_results.append(await _run_ticket(app_v2, "2.0.0", tid, oid, vnow))

            # Replay 7 end-of-shift consistency re-sends on their pinned version!
            for rrec in resend_records:
                tid = str(rrec["ticket_id"])
                req_id = str(rrec["request_id"])
                ver = pinned_versions.get(tid, "1.0.0")
                target_app = app_v1 if ver == "1.0.0" else app_v2
                ref_before = world.refund_total_cents
                cr_before = world.credit_total_cents
                calls_before = len(world.mutating_calls)
                try:
                    res = await target_app.deliver(
                        {
                            "product_id": product_id,
                            "request_id": req_id,
                            "kind": "ticket.created",
                            "virtual_now": rrec["virtual_now"],
                            "payload": {"ticket_id": tid, "order_id": RUN1_TICKETS[tid]["ticket"].get("order_id", "")},
                        }
                    )
                    ok = (
                        res.get("served_by_version") == rrec["served_by_version"]
                        and world.refund_total_cents == ref_before
                        and world.credit_total_cents == cr_before
                        and len(world.mutating_calls) == calls_before
                    )
                    resend_results.append({"request_id": req_id, "ticket_id": tid, "ok": ok, "got_ver": res.get("served_by_version"), "want_ver": rrec["served_by_version"], "extra_writes": len(world.mutating_calls) - calls_before})
                except Exception as exc:
                    resend_results.append({"request_id": req_id, "ticket_id": tid, "ok": False, "error": str(exc)[:150]})
        finally:
            await app_v1.stop()
            await app_v2.stop()
            await world.stop()

        v1_matches = sum(1 for r in ticket_results if r["version"] == "1.0.0" and r["match"])
        v2_matches = sum(1 for r in ticket_results if r["version"] == "2.0.0" and r["match"])
        total_matches = v1_matches + v2_matches
        resend_ok = sum(1 for r in resend_results if r["ok"])
        misses = [r for r in ticket_results if not r["match"]]

        report["replay_vs_run3"] = {
            "v1_score": f"{v1_matches}/24",
            "v2_score": f"{v2_matches}/16",
            "total_40_score": f"{total_matches}/40",
            "resends_score": f"{resend_ok}/{len(resend_results)}",
            "misses": misses,
            "resend_details": resend_results,
        }
        report["total_duration_s"] = round(time.monotonic() - t_total, 1)

        out_path = REPO_ROOT / "logs" / report_name
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        print("\n[6/6] === OFFLINE HALDEN REHEARSAL COMPLETE ===", flush=True)
        print(f"  v1.0.0: {v1_matches}/24 | v2.0.0: {v2_matches}/16 | TOTAL: {total_matches}/40 | RESENDS: {resend_ok}/{len(resend_results)}", flush=True)
        print(f"  Duration: {report['total_duration_s']}s | Report: {out_path}", flush=True)
        if misses:
            print("  Misses:", flush=True)
            for m in misses:
                print(f"    - {m['ticket_id']} (v{m['version']}): expected={m['expected']} got={m['got']}", flush=True)
        return report
    finally:
        await gateway.aclose()
        store.close()


if __name__ == "__main__":
    rname = sys.argv[1] if len(sys.argv) > 1 else "halden-rehearsal-3-report.json"
    asyncio.run(run_rehearsal(report_name=rname))
