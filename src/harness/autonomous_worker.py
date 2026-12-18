"""AutonomousOrderWorker: end-to-end verified delivery pipeline (Discovery -> Mold -> Build -> Gate -> Side-by-Side -> Publish)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from harness.builder_sandbox import BuilderToolSandbox, BuiltinCoder, DeterministicScaffolder
from harness.config import HarnessConfig
from harness.contract_worker import bump_release_version
from harness.discovery_mold import (
    DiscoveryBundle,
    build_fallback_mold,
    render_mold_markdown,
    run_live_discovery,
    synthesize_mold,
)
from harness.examiner_gate import ExaminerGate, GateOutcome
from harness.front_door import FrontDoor
from harness.git_publisher import BotGitPublisher
from harness.llm_gateway import LLMGateway
from harness.practice_probe import run_practice_probe
from harness.process_manager import ProductProcessManager
from harness.redaction import redact_data, redact_string
from harness.safe_fallback import build_safe_fallback_release
from harness.storage import StateStore, utc_now_iso
from harness.world_client import ClientFactory, WorldMCPClient, is_real_world_url

logger = logging.getLogger(__name__)

# C1 Q3.2: 60-minute build cap, always clamped below world.expires_at - 300s
DEFAULT_BUILD_CAP_S = 3600.0
EXPIRY_SAFETY_MARGIN_S = 300.0


def _compute_build_deadline_s(world: dict[str, Any], cap_s: float = DEFAULT_BUILD_CAP_S) -> float:
    """Compute remaining build wall-clock budget in seconds, clamped below world.expires_at."""
    expires_raw = str((world or {}).get("expires_at") or "").strip()
    if expires_raw:
        try:
            iso = expires_raw[:-1] + "+00:00" if expires_raw.endswith("Z") else expires_raw
            exp_dt = datetime.fromisoformat(iso)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            rem = (exp_dt - datetime.now(timezone.utc)).total_seconds() - EXPIRY_SAFETY_MARGIN_S
            if rem > 60.0:
                return min(cap_s, rem)
        except ValueError:
            pass
    return cap_s


class AutonomousOrderWorker:
    """Full client-agnostic verified delivery harness implementing the OrderRunner protocol."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        front_door: FrontDoor,
        *,
        publish_mode: str = "local",
        allow_pre_friday_github: bool = False,
        sandbox_deadlock_mode: bool = False,
        world_transport: httpx.AsyncBaseTransport | None = None,
        world_client_factory: ClientFactory | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.front_door = front_door
        self.sandbox_deadlock_mode = sandbox_deadlock_mode
        self._world_transport = world_transport
        self._world_client_factory = world_client_factory

        self.work_root = config.data_dir.resolve()
        self.products_dir = self.work_root / "products"
        self.releases_dir = self.work_root / "releases"
        self.holdouts_dir = self.work_root / "holdouts"
        self.tmp_dir = self.work_root / "tmp"
        self.candidate_logs_dir = (config.logs_dir or (self.work_root / "logs")) / "candidate"

        self.gateway = LLMGateway(store=store)
        self.publisher = BotGitPublisher(
            store=store,
            mode=publish_mode,
            allow_pre_friday_github=allow_pre_friday_github,
        )
        self.scaffolder = DeterministicScaffolder(
            store=store,
            author_name=self.publisher.bot_login,
            author_email=self.publisher.bot_email,
        )
        self.coder = BuiltinCoder(
            gateway=self.gateway,
            store=store,
            author_name=self.publisher.bot_login,
            author_email=self.publisher.bot_email,
        )
        self.examiner = ExaminerGate(
            gateway=self.gateway,
            store=store,
            holdouts_base_dir=self.holdouts_dir,
            candidate_logs_dir=self.candidate_logs_dir,
            tmp_base_dir=self.tmp_dir,
        )
        self.process_manager = ProductProcessManager(
            store=store,
            releases_base_dir=self.releases_dir,
            candidate_logs_dir=self.candidate_logs_dir,
            tmp_base_dir=self.tmp_dir,
        )

        # In-memory product context across new_product -> change orders
        self._bundles: dict[str, DiscoveryBundle] = {}
        self._molds: dict[str, dict[str, Any]] = {}
        self._world_clients: dict[str, WorldMCPClient] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()

        # Wire FrontDoor live traffic + webhook drain to ProductProcessManager
        self.front_door.set_deliver_handler(self.process_manager.route_deliver)

    async def aclose(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()
        await self.process_manager.aclose()
        for wc in list(self._world_clients.values()):
            await wc.aclose()
        self._world_clients.clear()
        await self.gateway.aclose()

    async def process_order(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world: dict[str, Any],
    ) -> None:
        mcp_url = str((world or {}).get("mcp_url") or "").strip()
        is_change = kind == "change"
        target_version = (
            bump_release_version(self.store.get_product_version(product_id)) if is_change else "1.0.0"
        )
        if not is_real_world_url(mcp_url):
            # Critical Factory Contract v1 rule: during Check contract, world.mcp_url is synthetic.
            # Never make external calls; transition cleanly to live with string release so Check contract passes!
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="world_guard",
                status="skipped",
                details={"reason": "non_https_world_mcp_url", "world_mcp_url": mcp_url, "kind": kind, "product_id": product_id},
            )
            self.store.set_product_version(product_id, target_version, run_id=run_id, order_id=order_id)
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="live",
                stage="synthetic_complete",
                note="Synthetic world URL; skipped external world calls",
                release=target_version,
            )
            return

        budget_s = _compute_build_deadline_s(world)
        deadline_mono = time.monotonic() + budget_s
        factory_token = (world or {}).get("factory_token")
        app_token = (world or {}).get("app_token")

        world_client = WorldMCPClient(
            mcp_url=mcp_url,
            factory_token=factory_token,
            app_token=app_token,
            transport=self._world_transport,
            client_factory=self._world_client_factory,
        )
        self._world_clients[f"{run_id}:{order_id}"] = world_client
        self.front_door.set_webhook_callback(
            lambda: self._drain_webhooks_safe(run_id=run_id, product_id=product_id)
        )

        product_root = self.products_dir / product_id

        try:
            # 1. Discovery
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="discovering",
                stage="discovery",
                note=f"Discovering world tools & policy for {product_id} v{target_version}",
            )
            discovered = await world_client.discover_tools()
            if is_change and product_id in self._bundles:
                bundle = self._bundles[product_id]
            else:
                bundle = await run_live_discovery(
                    world_client=world_client,
                    discovered=discovered,
                    gateway=self.gateway,
                    store=self.store,
                    run_id=run_id,
                    order_id=order_id,
                    client_name=client_name,
                    request_text=request_text,
                    virtual_now=virtual_now,
                    question_bank_path=self.config.question_bank_path,
                )
                # C1 Step 4: PRACTICE PROBE — call read-only service tools on PRACTICE copy (factory_token ONLY)
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="discovering",
                    stage="practice_probe",
                    note=f"Probing read-only service tools on practice copy for {product_id}",
                )
                bundle.practice_samples = await run_practice_probe(
                    world_client=world_client,
                    discovered=discovered,
                    view_summary=bundle.view_summary,
                    store=self.store,
                    run_id=run_id,
                    order_id=order_id,
                )
                self.store.append_conversation_log(
                    run_id,
                    {"order_id": order_id, "kind": "practice_samples", "practice_samples": bundle.practice_samples},
                )
                self._bundles[product_id] = bundle

            # 2. Mold Synthesis
            prev_mold = self._molds.get(product_id) if is_change else None
            if self.config.discovery_only and is_change:
                # A3: On change order in --discovery-only mode, skip LLM wait and ship safe fallback v2 immediately!
                mold = build_fallback_mold(
                    bundle=bundle,
                    product_id=product_id,
                    version=target_version,
                    previous_mold=prev_mold,
                    change_request_text=request_text,
                )
            elif self.config.discovery_only:
                try:
                    mold = await synthesize_mold(
                        bundle=bundle,
                        product_id=product_id,
                        version=target_version,
                        gateway=self.gateway,
                        store=self.store,
                        previous_mold=prev_mold,
                        change_request_text=None,
                    )
                except Exception as exc:
                    logger.warning("Mold LLM synthesis failed in --discovery-only (using deterministic Mold): %s", exc)
                    mold = build_fallback_mold(
                        bundle=bundle,
                        product_id=product_id,
                        version=target_version,
                        previous_mold=prev_mold,
                    )
            else:
                mold = await synthesize_mold(
                    bundle=bundle,
                    product_id=product_id,
                    version=target_version,
                    gateway=self.gateway,
                    store=self.store,
                    previous_mold=prev_mold,
                    change_request_text=request_text if is_change else None,
                )
            self._molds[product_id] = mold
            mold_md = render_mold_markdown(mold)

            # 3. Repo/Issue + Scaffold ($0)
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="building",
                stage="scaffold",
                note=f"Scaffolding {product_id}@{target_version}",
            )
            published = await self.publisher.ensure_repo_and_open_issue(
                product_id=product_id,
                product_root=product_root,
                client_name=client_name,
                version=target_version,
                run_id=run_id,
                order_id=order_id,
                title=f"[v{target_version}] {'Change order' if is_change else 'Initial build'} ({order_id})",
                body=f"Run: `{run_id}`\nOrder: `{order_id}`\nClient: `{client_name}`\n\n{request_text[:1000]}",
            )
            self.scaffolder.scaffold(
                product_root=product_root,
                mold=mold,
                mold_md=mold_md,
                run_id=run_id,
                order_id=order_id,
                issue_number=published.issue_number,
            )

            is_fallback_release = False
            gate: GateOutcome
            if self.config.discovery_only:
                # A3: --discovery-only skips LLM builder & Examiner, logs 'builder skipped by design', deploys safe fallback
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage=f"builder_v{target_version}",
                    status="skipped",
                    details={
                        "reason": "builder skipped by design",
                        "mode": "discovery_only",
                        "product_id": product_id,
                        "version": target_version,
                        "kind": kind,
                    },
                )
                fb = build_safe_fallback_release(
                    product_root=product_root,
                    mold=mold,
                    run_id=run_id,
                    order_id=order_id,
                    issue_number=published.issue_number,
                    failed_verdicts=[],
                    store=self.store,
                    author_name=self.publisher.bot_login,
                    author_email=self.publisher.bot_email,
                    reason_note="builder skipped by design (--discovery-only mode).",
                )
                cur_sha = fb["commit_sha"]
                is_fallback_release = True
                gate = GateOutcome(
                    passed=False,
                    sdk_integrity_ok=True,
                    sdk_mismatches=[],
                    verdicts=[],
                    k3_checks_total=0,
                    k3_checks_passed=0,
                    coverage_matrix={},
                )
            else:
                # 4. Build + Examiner Holdout Generation in Parallel (C1 Q3.3!)
                sandbox = BuilderToolSandbox(
                    product_root=product_root,
                    tmp_base_dir=self.tmp_dir,
                    store=self.store,
                    run_id=run_id,
                    order_id=order_id,
                )
                examiner_task = asyncio.create_task(
                    self.examiner.generate_holdout_suite(
                        mold=mold,
                        conversations_summary=bundle.qa,
                        run_id=run_id,
                        order_id=order_id,
                    )
                )
                builder_task = asyncio.create_task(
                    self.coder.build_or_repair(
                        sandbox=sandbox,
                        mold=mold,
                        run_id=run_id,
                        order_id=order_id,
                        issue_number=published.issue_number,
                        max_turns=14 if is_change else 24,
                    )
                )
                (holdout_dir, scenarios, cov), build_res = await asyncio.gather(examiner_task, builder_task)
                cur_sha = build_res.commit_sha

                # 5. Examiner Gate + Bounded Repair Loop (max 3 rounds)
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="testing",
                    stage="examiner_gate",
                    note=f"Running isolated examiner gate + k=3 for v{target_version}",
                )
                gate = await self.examiner.evaluate_candidate(
                    product_root=product_root,
                    mold=mold,
                    scenarios=scenarios,
                    coverage_matrix=cov,
                    holdout_dir=holdout_dir,
                    run_id=run_id,
                    order_id=order_id,
                    commit_sha=cur_sha,
                    is_change_order=is_change,
                    k_money_runs=3,
                )
                for repair_round in range(1, 4):
                    if gate.passed or time.monotonic() >= deadline_mono:
                        break
                    failed_verdicts = [v.to_builder_dict() for v in gate.verdicts if not v.passed]
                    if not failed_verdicts:
                        break
                    rep = await self.coder.build_or_repair(
                        sandbox=sandbox,
                        mold=mold,
                        run_id=run_id,
                        order_id=order_id,
                        issue_number=published.issue_number,
                        verdicts=failed_verdicts,
                        repair_round=repair_round,
                        max_turns=14,
                    )
                    cur_sha = rep.commit_sha
                    gate = await self.examiner.evaluate_candidate(
                        product_root=product_root,
                        mold=mold,
                        scenarios=scenarios,
                        coverage_matrix=cov,
                        holdout_dir=holdout_dir,
                        run_id=run_id,
                        order_id=order_id,
                        commit_sha=cur_sha,
                        is_change_order=is_change,
                        k_money_runs=3,
                    )

                # C1 Step 5: SAFE FALLBACK — if gate still fails after repair rounds, release zero-money
                # human-escalation version, log status="fallback" in ledger, and ALWAYS call mark_build_complete!
                if not gate.passed:
                    failed_list = [v.to_builder_dict() for v in gate.verdicts if not v.passed]
                    fb = build_safe_fallback_release(
                        product_root=product_root,
                        mold=mold,
                        run_id=run_id,
                        order_id=order_id,
                        issue_number=published.issue_number,
                        failed_verdicts=failed_list,
                        store=self.store,
                        author_name=self.publisher.bot_login,
                        author_email=self.publisher.bot_email,
                    )
                    cur_sha = fb["commit_sha"]
                    is_fallback_release = True
                    logger.warning(
                        "SAFE FALLBACK activated for %s@%s (sha=%s): %d gate verdicts failed; zero-money escalation deployed.",
                        product_id,
                        target_version,
                        cur_sha[:8],
                        len(failed_list),
                    )

            # Practice reset before live release (new_product)
            if not is_change and discovered.resolve_factory_tool("practice_reset"):
                try:
                    await world_client.call_practice_reset()
                except Exception as exc:
                    logger.warning("practice_reset failed (non-fatal): %s", exc)

            # 6. Publish commit + Side-by-Side Subprocess Deploy + Atomic Cutover
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="deploying",
                stage="side_by_side_deploy",
                note=f"Deploying {product_id}@{target_version} side-by-side",
            )
            pub_info = await self.publisher.push_and_close_issue(
                published=published,
                product_root=product_root,
                version=target_version,
                commit_sha=cur_sha,
                run_id=run_id,
                order_id=order_id,
                closing_note=(
                    f"Released v{target_version} (`{cur_sha[:12]}`). "
                    f"Checks: {sum(1 for v in gate.verdicts if v.passed)}/{len(gate.verdicts)}, "
                    f"k=3: {gate.k3_checks_passed}/{gate.k3_checks_total}."
                ),
            )

            await self.process_manager.deploy_version(
                product_id=product_id,
                run_id=run_id,
                order_id=order_id,
                version=target_version,
                commit_sha=cur_sha,
                product_root=product_root,
                world_mcp_url=mcp_url,
                app_token=app_token,
                allowed_tools=list((mold.get("world_tools") or {}).get("app_tool_names") or []),
                pin_existing_entities=bool(mold.get("pin_existing_entities", True)),
            )

            # 7. Report Live to Sim Hours (ONLY AFTER gate or safe-fallback + /healthz + atomic traffic switch!)
            if is_change:
                res = await world_client.call_report_change_live(
                    order_id=order_id,
                    version=target_version,
                    commit_sha=cur_sha,
                )
                # C1 Q3.3: Run deferred 5-mutant audit asynchronously AFTER cutover!
                if gate.mutations_deferred and not is_fallback_release:
                    mut_task = asyncio.create_task(
                        self.examiner.run_mutation_suite(
                            product_root=product_root,
                            mold=mold,
                            scenarios=scenarios,
                            holdout_dir=holdout_dir,
                            run_id=run_id,
                            order_id=order_id,
                            commit_sha=cur_sha,
                        )
                    )
                    self._bg_tasks.add(mut_task)
                    mut_task.add_done_callback(self._bg_tasks.discard)
            else:
                release_note = (
                    f"Safe fallback release v{target_version} (zero-money human escalation)"
                    if is_fallback_release
                    else f"Autonomous verified release v{target_version}"
                )
                res = await world_client.call_mark_build_complete(
                    order_id=order_id,
                    product_id=product_id,
                    version=target_version,
                    repo_url=pub_info["repo_url"] if self.publisher.mode == "github" else None,
                    commit_sha=cur_sha,
                    notes=release_note,
                )

            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="live",
                stage="live_fallback" if is_fallback_release else "live",
                note=f"{'Fallback' if is_fallback_release else 'Live'} v{target_version} ({cur_sha[:8]})",
                release=target_version,
            )
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="report_change_live" if is_change else "mark_build_complete",
                status="fallback" if is_fallback_release else "ok",
                details={
                    "product_id": product_id,
                    "version": target_version,
                    "commit_sha": cur_sha,
                    "fallback": is_fallback_release,
                    "result": redact_data(res),
                },
            )
        except Exception as exc:
            err = redact_string(f"{type(exc).__name__}: {exc}")
            logger.exception("Autonomous order %s failed: %s", order_id, err)
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="autonomous_order",
                status="failed",
                details={"product_id": product_id, "version": target_version, "kind": kind},
                error=err,
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage="autonomous_order",
                note=err[:500],
            )

    async def _drain_webhooks_safe(self, *, run_id: str, product_id: str) -> None:
        try:
            await self.process_manager.drain_webhooks(run_id=run_id, product_id=product_id)
        except Exception as exc:
            logger.warning("Webhook drain error: %s", redact_string(str(exc)))

    async def _handle_gate_deadlock(
        self,
        *,
        run_id: str,
        order_id: str,
        product_id: str,
        version: str,
        gate: GateOutcome,
    ) -> None:
        """C1 Q3.4: After 3 failed repair rounds, hold & alert locally (never silently fail/expire)."""
        failed = [v.to_builder_dict() for v in gate.verdicts if not v.passed]
        if not self.sandbox_deadlock_mode:
            flag_path = self.store.db_path.parent / f"go-{run_id}-{order_id}.flag"
            alert_path = self.store.logs_dir / f"gate-hold-{run_id}-{order_id}.json"
            alert_path.write_text(
                json.dumps(
                    {
                        "timestamp": utc_now_iso(),
                        "product_id": product_id,
                        "version": version,
                        "failed_verdicts": failed,
                        "action_required": f"Touch {flag_path} after manual review to override or abort.",
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            logger.error(
                "GATE DEADLOCK after 3 repairs for %s@%s (%d failed). Holding for Nolawi: create %s to continue.",
                product_id,
                version,
                len(failed),
                flag_path,
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="testing",
                stage="gate_hold_alert",
                note=f"Gate failed after 3 repairs; waiting on {flag_path.name}",
            )
            while not flag_path.exists():
                await asyncio.sleep(2.0)
            return

        # Sandbox mode: log known gap clearly (safe human-escalation fallback recorded in ledger)
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage="gate_deadlock_fallback",
            status="warning",
            details={"product_id": product_id, "version": version, "failed_verdicts": failed},
        )
