"""AutonomousOrderWorker: end-to-end verified delivery pipeline (Discovery -> Mold -> Build -> Gate -> Side-by-Side -> Publish)."""

from __future__ import annotations

import asyncio
import random
import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from harness.builder_sandbox import BuilderToolSandbox, BuiltinCoder, DeterministicScaffolder
from harness.config import HarnessConfig
from harness.contract_worker import bump_release_version
from harness.discovery_mold import (
    DEFAULT_DISCOVERY_CALL_CAP,
    DiscoveryBundle,
    apply_mold_change_diff,
    build_fallback_mold,
    render_mold_markdown,
    run_live_discovery,
    synthesize_mold,
)
from harness.examiner_gate import ClassifyProxyServer, ExaminerGate, GateOutcome
from harness.front_door import FrontDoor
from harness.git_publisher import BotGitPublisher, PublishedRepo
from harness.llm_gateway import BudgetExceededError, LLMGateway
from harness.practice_probe import run_practice_probe
from harness.process_manager import ProductProcessManager
from harness.redaction import redact_data, redact_string
from harness.safe_fallback import build_safe_fallback_release
from harness.sdk_manifest import verify_sdk_integrity
from harness.mcp_client import MCPError
from harness.storage import StateStore, _safe_filename, utc_now_iso
from harness.world_client import ClientFactory, WorldMCPClient, is_real_world_url

logger = logging.getLogger(__name__)

# C1 Q3.2: 60-minute build cap, always clamped below world.expires_at - 300s
DEFAULT_BUILD_CAP_S = 3600.0
EXPIRY_SAFETY_MARGIN_S = 300.0

# World-outage resilience (C1, 18 Dec): never fail an order because the run's world is slow to answer.
# Keep retrying discovery until there is only just enough time left for Phase 2 (~47 min observed) plus a short build.
PHASE2_RESERVE_S = 55 * 60.0
MIN_BUILD_S = 10 * 60.0
WORLD_WAIT_DEFAULT_S = 30 * 60.0
WORLD_WAIT_BACKOFF_S: tuple[float, ...] = (10.0, 20.0, 30.0, 30.0)
_MCP_5XX_RE = re.compile(r"MCP HTTP 5\d\d")


def _parse_expires_epoch(world: dict[str, Any]) -> float | None:
    raw = str((world or {}).get("expires_at") or "").strip()
    if not raw:
        return None
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _world_wait_until_epoch(world: dict[str, Any], *, now: float | None = None) -> float:
    """Latest wall-clock time (epoch s) to keep waiting for an unresponsive world."""
    now = time.time() if now is None else now
    exp = _parse_expires_epoch(world)
    if exp is None:
        return now + WORLD_WAIT_DEFAULT_S
    return exp - PHASE2_RESERVE_S - MIN_BUILD_S


_TERMINAL_RUN_RE = re.compile(
    r'"code"\s*:\s*"run_ended"|\brun_ended\b|MCP HTTP 401\b|\btoken[_ ]expired\b|\bexpired[_ ]token\b|\binvalid_token\b',
    re.IGNORECASE,
)
TERMINAL_RUNS_FILE = "terminal-runs.json"


def _is_terminal_run_error(exc: BaseException) -> bool:
    """True when the run is over for good: error code run_ended, or a 401 / expired token."""
    return bool(_TERMINAL_RUN_RE.search(str(exc)))


def _is_transient_world_error(exc: BaseException) -> bool:
    """Timeouts, connection errors and HTTP 5xx from the world are outages, not order failures."""
    if isinstance(exc, (httpx.TransportError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, MCPError) and _MCP_5XX_RE.search(str(exc)):
        return True
    return False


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
        self._classify_proxies: dict[str, ClassifyProxyServer] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._world_wait_backoff_s: tuple[float, ...] = WORLD_WAIT_BACKOFF_S

        # Wire FrontDoor live traffic + webhook drain to ProductProcessManager
        self.front_door.set_deliver_handler(self.process_manager.route_deliver)

    async def _ensure_classify_proxy(self, run_id: str, order_id: str) -> ClassifyProxyServer:
        proxy = self._classify_proxies.get(run_id)
        if proxy is None:
            proxy = ClassifyProxyServer(gateway=self.gateway, run_id=run_id, order_id=order_id)
            await proxy.start()
            self._classify_proxies[run_id] = proxy
        return proxy

    async def aclose(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()
        await self.process_manager.aclose()
        for cp in list(self._classify_proxies.values()):
            await cp.stop()
        self._classify_proxies.clear()
        for wc in list(self._world_clients.values()):
            await wc.aclose()
        self._world_clients.clear()
        await self.gateway.aclose()

    # ---- World-outage resilience & restart resume (C1, 18 Dec) ----
    def _pending_order_path(self, order_id: str, run_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{run_id}-{order_id}")
        return self.store.db_path.parent / f"pending-autonomous-{safe}.json"

    def _save_pending_order(self, payload: dict[str, Any]) -> None:
        """Persist the order (incl. short-lived world tokens) so a restart can resume it. File mode 0600, under gitignored state/."""
        try:
            path = self._pending_order_path(str(payload["order_id"]), str(payload["run_id"]))
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.chmod(path, 0o600)
        except Exception as exc:
            logger.warning("Could not save pending order (resume disabled for it): %s", type(exc).__name__)

    def _clear_pending_order(self, order_id: str, run_id: str) -> None:
        try:
            self._pending_order_path(order_id, run_id).unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("Could not clear pending order file: %s", type(exc).__name__)

    # ---- Publishing never blocks build, gate or deploy ----
    def _log_publish_failed(self, *, run_id: str, order_id: str, version: str, step: str, exc: BaseException) -> None:
        msg = redact_string(str(exc))[:200]
        logger.warning("Publish %s failed for v%s (%s); continuing with local mirror", step, version, type(exc).__name__)
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=f"publish_failed_v{version}",
            status="failed",
            details={"step": step, "mode": self.publisher.mode, "error_class": type(exc).__name__, "fallback": "local_mirror"},
            error=f"{type(exc).__name__}: {msg}",
        )

    async def _publish_open_issue(self, issue_args: dict[str, Any]) -> PublishedRepo | None:
        try:
            return await self.publisher.ensure_repo_and_open_issue(**issue_args)
        except Exception as exc:
            self._log_publish_failed(
                run_id=issue_args["run_id"], order_id=issue_args["order_id"], version=issue_args["version"], step="open_issue", exc=exc
            )
        try:
            return await self.publisher.ensure_repo_and_open_issue(**issue_args, force_local=True)
        except Exception as exc:
            self._log_publish_failed(
                run_id=issue_args["run_id"], order_id=issue_args["order_id"], version=issue_args["version"], step="open_issue_local", exc=exc
            )
            return None

    async def _publish_push_and_close(
        self, *, issue_args: dict[str, Any], published: PublishedRepo | None, **push_args: Any
    ) -> dict[str, Any]:
        run_id, order_id, version = push_args["run_id"], push_args["order_id"], push_args["version"]
        if published is not None:
            try:
                return await self.publisher.push_and_close_issue(published=published, **push_args)
            except Exception as exc:
                self._log_publish_failed(run_id=run_id, order_id=order_id, version=version, step="push_close", exc=exc)
        try:
            local = published if (published is not None and published.mode == "local") else None
            if local is None:
                local = await self.publisher.ensure_repo_and_open_issue(**issue_args, force_local=True)
            return await self.publisher.push_and_close_issue(published=local, **push_args)
        except Exception as exc:
            self._log_publish_failed(run_id=run_id, order_id=order_id, version=version, step="push_close_local", exc=exc)
            return {"mode": "none", "pushed": False, "repo_url": None, "commit_sha": push_args.get("commit_sha")}

    def _terminal_runs_path(self) -> Path:
        return self.store.db_path.parent / TERMINAL_RUNS_FILE

    def _load_terminal_runs(self) -> dict[str, Any]:
        path = self._terminal_runs_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except Exception as exc:
            logger.warning("Unreadable %s (%s); treating as empty", path.name, type(exc).__name__)
            data = {}
        return data if isinstance(data, dict) else {}

    def is_run_terminal(self, run_id: str) -> bool:
        return str(run_id) in self._load_terminal_runs()

    def mark_run_terminal(self, run_id: str, *, order_id: str | None, reason: str) -> None:
        """Record a run as ended (never resumed or called again) and its order as failed/run_ended. Adds state only."""
        data = self._load_terminal_runs()
        entry = data.setdefault(str(run_id), {"reason": reason[:200], "marked_at": utc_now_iso(), "orders": []})
        if order_id and order_id not in entry.setdefault("orders", []):
            entry["orders"].append(order_id)
        try:
            path = self._terminal_runs_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:
            logger.warning("Could not persist terminal run %s: %s", run_id, type(exc).__name__)
        if order_id:
            try:
                self.store.update_order_status(
                    order_id, run_id=run_id, state="failed", stage="run_ended", note=reason[:300]
                )
            except Exception as exc:
                logger.warning("Could not mark order %s terminal: %s", order_id, type(exc).__name__)
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage="run_terminal",
            status="ok",
            details={"reason": reason[:200]},
        )

    def _discovery_cap(self, run_id: str, order_id: str) -> int:
        """55 minus ask_person calls already logged for this order (so a resumed order never exceeds the cap)."""
        prior = 0
        path = self.store.conversations_dir / f"{_safe_filename(run_id, fallback='synthetic')}.jsonl"
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") == "ask_person" and rec.get("order_id") == order_id:
                    prior += 1
        return max(0, DEFAULT_DISCOVERY_CALL_CAP - prior)

    async def _discover_with_wait(
        self,
        world_client: WorldMCPClient,
        *,
        run_id: str,
        order_id: str,
        world: dict[str, Any],
    ) -> Any:
        """discover_tools(), retrying world outages until only Phase 2 + a short build fit before world expiry."""
        wait_until = _world_wait_until_epoch(world)
        attempt = 0
        while True:
            attempt += 1
            try:
                discovered = await world_client.discover_tools()
                if attempt > 1:
                    logger.info("World answered after %d attempts; continuing order %s", attempt, order_id)
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage="waiting_for_world",
                        status="ok",
                        details={"attempts": attempt},
                    )
                return discovered
            except Exception as exc:
                if not _is_transient_world_error(exc):
                    raise
                remaining = wait_until - time.time()
                if remaining <= 0:
                    logger.error(
                        "World still not answering for order %s after %d attempts; no time left before Phase 2 reserve",
                        order_id,
                        attempt,
                    )
                    raise
                backoff = self._world_wait_backoff_s
                step = backoff[min(attempt - 1, len(backoff) - 1)]
                delay = min(step + step * 0.25 * random.random(), max(0.0, remaining))
                logger.warning(
                    "World not answering (%s) for order %s, attempt %d; retrying in %.0f s (will keep trying %.0f more min)",
                    type(exc).__name__,
                    order_id,
                    attempt,
                    delay,
                    remaining / 60.0,
                )
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="discovering",
                    stage="waiting_for_world",
                    note=f"World not answering ({type(exc).__name__}); attempt {attempt}, retrying",
                )
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage="waiting_for_world",
                    status="retry",
                    details={
                        "attempt": attempt,
                        "exception_type": type(exc).__name__,
                        "next_delay_s": round(delay, 1),
                        "minutes_left_to_wait": round(remaining / 60.0, 1),
                    },
                )
                await asyncio.sleep(delay)

    async def resume_pending_orders(self) -> list[str]:
        """On startup: resume orders saved before a crash/restart whose world still has time for Phase 2."""
        resumed: list[str] = []
        state_dir = self.store.db_path.parent
        if not state_dir.exists():
            return resumed
        for path in sorted(state_dir.glob("pending-autonomous-*.json")):
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                order_id = str(saved["order_id"])
                run_id = str(saved["run_id"])
                world = dict(saved.get("world") or {})
            except Exception as exc:
                logger.warning("Skipping unreadable pending order file %s: %s", path.name, type(exc).__name__)
                continue
            saved_env = str(saved.get("env") or "").strip()
            if not saved_env:
                logger.warning(
                    "Not resuming order %s (run %s): no env recorded in %s; skipping", order_id, run_id, path.name
                )
                continue
            if saved_env != self.config.env:
                logger.info(
                    "Not resuming order %s (run %s): saved for env=%s, worker env=%s",
                    order_id, run_id, saved_env, self.config.env,
                )
                continue
            if self.is_run_terminal(run_id):
                logger.info("Not resuming order %s: run %s has ended", order_id, run_id)
                continue
            rec = self.store.get_order(order_id, run_id=run_id)
            if rec is not None and rec.stage == "run_ended":
                logger.info("Not resuming order %s: marked run_ended", order_id)
                continue
            if rec is not None and rec.state == "live":
                self._clear_pending_order(order_id, run_id)
                continue
            if _parse_expires_epoch(world) is not None and time.time() >= _world_wait_until_epoch(world):
                logger.warning(
                    "Not resuming order %s (run %s): too close to world expiry for Phase 2", order_id, run_id
                )
                continue
            logger.info("Resuming order %s (run %s, kind=%s)", order_id, run_id, saved.get("kind"))
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="resume_order",
                status="ok",
                details={"kind": saved.get("kind"), "prior_state": rec.state if rec else None},
            )
            resumed.append(order_id)
            self.front_door._track_task(
                self.process_order(
                    order_id=order_id,
                    run_id=run_id,
                    kind=str(saved["kind"]),
                    product_id=str(saved["product_id"]),
                    client_name=str(saved["client_name"]),
                    request_text=str(saved["request_text"]),
                    virtual_now=str(saved["virtual_now"]),
                    world=world,
                )
            )
        return resumed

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
        if self.is_run_terminal(run_id):
            logger.warning("Ignoring order %s: run %s has ended", order_id, run_id)
            return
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
        self._save_pending_order(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": kind,
                "product_id": product_id,
                "client_name": client_name,
                "request_text": request_text,
                "virtual_now": virtual_now,
                "world": dict(world or {}),
                "env": self.config.env,
                "saved_at": utc_now_iso(),
            }
        )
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
            discovered = await self._discover_with_wait(
                world_client, run_id=run_id, order_id=order_id, world=world
            )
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
                    max_questions=self._discovery_cap(run_id, order_id),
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

            # 2. Mold Synthesis (with B5 fast change hot-swap <= 30s when rules.py already exists!)
            t_order_start = time.monotonic()
            prev_mold = self._molds.get(product_id) if is_change else None
            if is_change and prev_mold is None and (product_root / "mold").exists():
                mold_files = sorted((product_root / "mold").glob("v*.json"))
                if mold_files:
                    try:
                        prev_mold = json.loads(mold_files[-1].read_text(encoding="utf-8"))
                    except Exception:
                        prev_mold = None

            fast_hotswap_active = False
            needs_bg_code_repair = False
            budget_exceeded_reason: str | None = None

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
            elif (
                is_change
                and prev_mold is not None
                and (product_root / "app" / "rules.py").exists()
                and not (product_root / "FALLBACK_NOTICE.md").exists()
            ):
                # B5: Change hot-swap <= 30s — LLM JSON diff over Mold values -> deterministic validation ->
                # same verified rules.py + new Mold side-by-side -> report_change_live!
                try:
                    mold, needs_bg_code_repair = await apply_mold_change_diff(
                        previous_mold=prev_mold,
                        change_request_text=request_text,
                        new_version=target_version,
                        gateway=self.gateway,
                        store=self.store,
                        run_id=run_id,
                        order_id=order_id,
                    )
                    fast_hotswap_active = True
                except BudgetExceededError as exc:
                    budget_exceeded_reason = str(exc)
                    mold = build_fallback_mold(
                        bundle=bundle,
                        product_id=product_id,
                        version=target_version,
                        previous_mold=prev_mold,
                        change_request_text=request_text,
                    )
            else:
                try:
                    mold = await synthesize_mold(
                        bundle=bundle,
                        product_id=product_id,
                        version=target_version,
                        gateway=self.gateway,
                        store=self.store,
                        previous_mold=prev_mold,
                        change_request_text=request_text if is_change else None,
                    )
                except BudgetExceededError as exc:
                    budget_exceeded_reason = str(exc)
                    mold = build_fallback_mold(
                        bundle=bundle,
                        product_id=product_id,
                        version=target_version,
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
                stage="change_hotswap" if fast_hotswap_active else "scaffold",
                note=f"{'Hot-swapping Mold' if fast_hotswap_active else 'Scaffolding'} {product_id}@{target_version}",
            )
            issue_args: dict[str, Any] = dict(
                product_id=product_id,
                product_root=product_root,
                client_name=client_name,
                version=target_version,
                run_id=run_id,
                order_id=order_id,
                title=f"[v{target_version}] {'Change order' if is_change else 'Initial build'} ({order_id})",
                body=f"Run: `{run_id}`\nOrder: `{order_id}`\nClient: `{client_name}`\n\n{request_text[:1000]}",
            )
            published = await self._publish_open_issue(issue_args)

            is_fallback_release = False
            gate: GateOutcome
            scenarios: list[dict[str, Any]] = []
            holdout_dir: Path | None = None

            if fast_hotswap_active:
                # B5 critical path: write ONLY mold/v<ver>.{json,md}, keep verified rules.py & SDK intact, commit!
                mold_dir = product_root / "mold"
                mold_dir.mkdir(parents=True, exist_ok=True)
                (mold_dir / f"v{target_version}.json").write_text(
                    json.dumps(mold, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                (mold_dir / f"v{target_version}.md").write_text(mold_md, encoding="utf-8")
                sdk_ok, sdk_mismatches = verify_sdk_integrity(product_root)
                if not sdk_ok:
                    raise RuntimeError(f"SDK integrity failed before hot-swap: {sdk_mismatches}")
                cur_sha = self._git_commit_mold(
                    product_root=product_root,
                    version=target_version,
                    issue_number=published.issue_number,
                )
                gate = GateOutcome(
                    passed=True,
                    sdk_integrity_ok=True,
                    sdk_mismatches=[],
                    verdicts=[],
                    k3_checks_total=0,
                    k3_checks_passed=0,
                    coverage_matrix={},
                    mutations_deferred=True,
                )
            else:
                self.scaffolder.scaffold(
                    product_root=product_root,
                    mold=mold,
                    mold_md=mold_md,
                    run_id=run_id,
                    order_id=order_id,
                    issue_number=published.issue_number,
                )

            if fast_hotswap_active:
                pass
            elif self.config.discovery_only or budget_exceeded_reason is not None:
                # A3 / B8: --discovery-only or $1.00 budget cap -> log cleanly and deploy safe fallback
                skip_reason = (
                    f"run budget cap reached: {budget_exceeded_reason}"
                    if budget_exceeded_reason is not None
                    else "builder skipped by design"
                )
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage=f"builder_v{target_version}",
                    status="fallback" if budget_exceeded_reason is not None else "skipped",
                    details={
                        "reason": skip_reason,
                        "mode": "budget_cap" if budget_exceeded_reason is not None else "discovery_only",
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
                    reason_note=skip_reason,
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
                try:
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
                except BudgetExceededError as exc:
                    budget_exceeded_reason = str(exc)
                    logger.warning("Run budget cap reached during build/gate: %s", exc)
                    gate = GateOutcome(
                        passed=False,
                        sdk_integrity_ok=True,
                        sdk_mismatches=[],
                        verdicts=[],
                        k3_checks_total=0,
                        k3_checks_passed=0,
                        coverage_matrix={},
                    )

                # C1 Step 5: SAFE FALLBACK — if gate still fails after repair rounds or budget cap hit, release zero-money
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
                        reason_note=(
                            f"Run budget cap exceeded ({budget_exceeded_reason})."
                            if budget_exceeded_reason
                            else None
                        ),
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
            pub_info = await self._publish_push_and_close(
                issue_args=issue_args,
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

            classify_proxy: ClassifyProxyServer | None = None
            if not is_fallback_release and not self.config.discovery_only:
                classify_proxy = await self._ensure_classify_proxy(run_id=run_id, order_id=order_id)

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
                classify_url=classify_proxy.url if classify_proxy else None,
                classify_secret=classify_proxy.secret if classify_proxy else None,
            )

            # 7. Report Live to Sim Hours (ONLY AFTER gate or safe-fallback + /healthz + atomic traffic switch!)
            if is_change:
                res = await world_client.call_report_change_live(
                    order_id=order_id,
                    version=target_version,
                    commit_sha=cur_sha,
                )
                swap_elapsed_s = round(time.monotonic() - t_order_start, 3)
                if fast_hotswap_active:
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage=f"change_hotswap_v{target_version}",
                        status="ok",
                        details={
                            "product_id": product_id,
                            "version": target_version,
                            "commit_sha": cur_sha,
                            "elapsed_s": swap_elapsed_s,
                            "needs_bg_code_repair": needs_bg_code_repair,
                        },
                    )
                    if needs_bg_code_repair:
                        bg_task = asyncio.create_task(
                            self._repair_hotswapped_change_bg(
                                run_id=run_id,
                                order_id=order_id,
                                product_id=product_id,
                                product_root=product_root,
                                base_version=target_version,
                                mold=mold,
                                bundle=bundle,
                                issue_number=published.issue_number,
                                mcp_url=mcp_url,
                                app_token=app_token,
                                classify_proxy=classify_proxy,
                            )
                        )
                        self._bg_tasks.add(bg_task)
                        bg_task.add_done_callback(self._bg_tasks.discard)
                elif gate.mutations_deferred and not is_fallback_release and holdout_dir is not None:
                    # C1 Q3.3: Run deferred 5-mutant audit asynchronously AFTER cutover!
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
                    repo_url=pub_info.get("repo_url") if pub_info.get("mode") == "github" else None,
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
            self._clear_pending_order(order_id, run_id)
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
            if _is_terminal_run_error(exc):
                logger.error("Run %s has ended or its token is invalid; order %s is terminal: %s", run_id, order_id, err[:200])
                self.mark_run_terminal(run_id, order_id=order_id, reason=err)
                return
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

    def _git_commit_mold(self, *, product_root: Path, version: str, issue_number: int | None) -> str:
        """Commit a validated Mold hot-swap update without touching app/ code."""
        def _git(*args: str) -> str:
            proc = subprocess.run(
                ["git", "-C", str(product_root), *args],
                shell=False,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout.strip()

        _git("add", "mold")
        ref_suffix = f" (refs #{issue_number})" if issue_number else ""
        msg = f"mold: hot-swap v{version}{ref_suffix}"
        if _git("status", "--porcelain"):
            _git(
                "-c",
                f"user.name={self.publisher.bot_login}",
                "-c",
                f"user.email={self.publisher.bot_email}",
                "commit",
                "-m",
                msg,
            )
        return _git("rev-parse", "HEAD")

    async def _repair_hotswapped_change_bg(
        self,
        *,
        run_id: str,
        order_id: str,
        product_id: str,
        product_root: Path,
        base_version: str,
        mold: dict[str, Any],
        bundle: DiscoveryBundle,
        issue_number: int | None,
        mcp_url: str,
        app_token: str | None,
        classify_proxy: ClassifyProxyServer | None,
    ) -> None:
        """B5 background path: if a change needs logic beyond Mold values, repair rules.py and switch ONLY after gate pass."""
        try:
            parts = base_version.split(".")
            patch_ver = f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}" if len(parts) == 3 and parts[2].isdigit() else f"{base_version}.1"
            patch_mold = dict(mold)
            patch_mold["version"] = patch_ver
            mold_dir = product_root / "mold"
            (mold_dir / f"v{patch_ver}.json").write_text(
                json.dumps(patch_mold, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            (mold_dir / f"v{patch_ver}.md").write_text(render_mold_markdown(patch_mold), encoding="utf-8")

            sandbox = BuilderToolSandbox(
                product_root=product_root,
                tmp_base_dir=self.tmp_dir,
                store=self.store,
                run_id=run_id,
                order_id=order_id,
            )
            holdout_dir, scenarios, cov = await self.examiner.generate_holdout_suite(
                mold=patch_mold,
                conversations_summary=bundle.qa,
                run_id=run_id,
                order_id=order_id,
            )
            rep = await self.coder.build_or_repair(
                sandbox=sandbox,
                mold=patch_mold,
                run_id=run_id,
                order_id=order_id,
                issue_number=issue_number,
                repair_round=1,
                max_turns=10,
            )
            gate = await self.examiner.evaluate_candidate(
                product_root=product_root,
                mold=patch_mold,
                scenarios=scenarios,
                coverage_matrix=cov,
                holdout_dir=holdout_dir,
                run_id=run_id,
                order_id=order_id,
                commit_sha=rep.commit_sha,
                is_change_order=True,
                k_money_runs=3,
            )
            if gate.passed:
                await self.process_manager.deploy_version(
                    product_id=product_id,
                    run_id=run_id,
                    order_id=order_id,
                    version=patch_ver,
                    commit_sha=rep.commit_sha,
                    product_root=product_root,
                    world_mcp_url=mcp_url,
                    app_token=app_token,
                    allowed_tools=list((patch_mold.get("world_tools") or {}).get("app_tool_names") or []),
                    pin_existing_entities=bool(patch_mold.get("pin_existing_entities", True)),
                    classify_url=classify_proxy.url if classify_proxy else None,
                    classify_secret=classify_proxy.secret if classify_proxy else None,
                )
                self._molds[product_id] = patch_mold
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage=f"change_bg_repair_v{patch_ver}",
                    status="ok",
                    details={"product_id": product_id, "version": patch_ver, "commit_sha": rep.commit_sha},
                )
            else:
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage=f"change_bg_repair_v{patch_ver}",
                    status="skipped",
                    details={"reason": "bg_repair_failed_gate; keeping_hotswapped_mold_version", "base_version": base_version},
                )
        except Exception as exc:
            logger.warning("Background change repair failed (keeping hot-swapped v%s): %s", base_version, redact_string(str(exc)))

    async def _drain_webhooks_safe(self, *, run_id: str, product_id: str) -> None:
        if self.is_run_terminal(run_id):
            return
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
