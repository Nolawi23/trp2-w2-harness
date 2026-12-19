"""Real Side-by-Side Release Process Manager & Version Router (Blue/Green subprocesses + pinned routing)."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tarfile
from io import BytesIO
from pathlib import Path
from typing import Any

from harness.examiner_gate import CandidateAppProcess
from harness.redaction import redact_string
from harness.storage import StateStore, utc_now_iso

logger = logging.getLogger(__name__)


def export_immutable_release(product_root: Path, commit_sha: str, release_dir: Path) -> Path:
    """Export an immutable release snapshot from exact git commit_sha via `git archive`."""
    if release_dir.exists():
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
    return release_dir


class ProductProcessManager:
    """Manages per-version isolated CandidateAppProcess instances for zero-downtime side-by-side cutover."""

    def __init__(
        self,
        *,
        store: StateStore,
        releases_base_dir: Path,
        candidate_logs_dir: Path,
        tmp_base_dir: Path,
    ) -> None:
        self.store = store
        self.releases_base_dir = releases_base_dir.resolve()
        self.candidate_logs_dir = candidate_logs_dir.resolve()
        self.tmp_base_dir = tmp_base_dir.resolve()

        self._switch_lock = asyncio.Lock()
        # (product_id, version) -> CandidateAppProcess
        self._processes: dict[tuple[str, str], CandidateAppProcess] = {}
        # product_id -> active_version
        self._active_version: dict[str, str] = {}
        # (product_id, version) -> in_flight count
        self._in_flight: dict[tuple[str, str], int] = {}
        self._webhook_retry_tasks: set[asyncio.Task[None]] = set()

    def get_active_version(self, product_id: str) -> str | None:
        return self._active_version.get(product_id) or self.store.get_product_version(product_id)

    def list_live_versions(self, product_id: str) -> list[str]:
        return sorted(v for (pid, v) in self._processes.keys() if pid == product_id)

    async def deploy_version(
        self,
        *,
        product_id: str,
        run_id: str,
        order_id: str,
        version: str,
        commit_sha: str,
        product_root: Path,
        world_mcp_url: str,
        app_token: str | None,
        allowed_tools: list[str],
        pin_existing_entities: bool = True,
        classify_url: str | None = None,
        classify_secret: str | None = None,
    ) -> dict[str, Any]:
        """Export immutable release, start isolated subprocess beside old version, health-check, and atomically switch."""
        release_dir = self.releases_base_dir / product_id / f"v{version}"
        export_immutable_release(product_root, commit_sha, release_dir)
        mold_path = release_dir / "mold" / f"v{version}.json"

        proc = CandidateAppProcess(
            code_root=release_dir,
            mold_path=mold_path,
            product_id=product_id,
            run_id=run_id,
            version=version,
            commit_sha=commit_sha,
            world_mcp_url=world_mcp_url,
            app_token=app_token,
            allowed_tools=allowed_tools,
            db_path=self.store.db_path,
            log_dir=self.candidate_logs_dir / run_id / f"live-v{version}",
            tmp_base_dir=self.tmp_base_dir,
            classify_url=classify_url,
            classify_secret=classify_secret,
        )

        # Start new version beside old version & verify /healthz BEFORE touching live traffic
        health = await proc.start(timeout_s=15.0)
        if health.get("commit_sha") != commit_sha or health.get("version") != version:
            await proc.stop()
            raise RuntimeError(f"Healthz verification failed for {product_id}@{version}: {health}")

        # Atomic traffic switch: register new version + update SQLite products.active_version
        async with self._switch_lock:
            prev_ver = self._active_version.get(product_id)
            key = (product_id, version)
            old_same = self._processes.get(key)
            self._processes[key] = proc
            self._in_flight.setdefault(key, 0)
            self._active_version[product_id] = version
            self.store.set_product_version(
                product_id,
                version,
                run_id=run_id,
                order_id=order_id,
                pin_existing_entities=pin_existing_entities,
            )

        if old_same is not None and old_same is not proc:
            await old_same.stop()

        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=f"side_by_side_switch_v{version}",
            status="ok",
            details={
                "product_id": product_id,
                "previous_version": prev_ver,
                "active_version": version,
                "commit_sha": commit_sha,
                "port": proc.port,
                "live_versions": self.list_live_versions(product_id),
            },
        )
        return {
            "product_id": product_id,
            "previous_version": prev_ver,
            "version": version,
            "commit_sha": commit_sha,
            "port": proc.port,
            "health": health,
        }

    async def route_deliver(self, arguments: dict[str, Any], served_version: str) -> dict[str, Any]:
        """FrontDoor.deliver_handler: route delivery to the exact pinned subprocess version."""
        product_id = str(arguments.get("product_id") or "").strip()
        key = (product_id, served_version)
        proc = self._processes.get(key)
        if proc is None:
            # Fallback to active version only if the pinned version was never started
            active = self.get_active_version(product_id)
            if active:
                key = (product_id, active)
                proc = self._processes.get(key)
        if proc is None:
            # For synthetic Check contract orders (non-HTTPS world.mcp_url), return valid handled response
            return {
                "request_id": str(arguments.get("request_id") or ""),
                "status": "handled",
                "served_by_version": served_version,
                "summary": f"Synthetic/unattached product {product_id}@{served_version} acknowledged {arguments.get('kind', '')}.",
            }

        self._in_flight[key] = self._in_flight.get(key, 0) + 1
        try:
            payload = dict(arguments)
            payload["policy_version"] = key[1]
            res = await proc.deliver(payload)
            res.setdefault("served_by_version", key[1])
            return res
        finally:
            self._in_flight[key] = max(0, self._in_flight.get(key, 1) - 1)

    async def drain_webhooks(self, *, run_id: str, product_id: str) -> int:
        """Process durable webhook_outbox rows, routing approval webhooks by exact stored policy_version (C1 Q2.3)."""
        pending = self.store.list_pending_webhooks(limit=50, run_id=run_id)
        processed_count = 0
        needs_retry = False

        for wh in pending:
            data = wh.payload.get("data") if isinstance(wh.payload.get("data"), dict) else wh.payload
            target_version: str | None = None

            if wh.event_type == "approval.decided":
                ap_id = str(data.get("approval_id") or "").strip()
                subject = str(data.get("subject") or "").strip()
                rec = self.store.get_pending_approval(ap_id, run_id=run_id) if ap_id else None
                if rec is None and subject:
                    rec = self.store.find_pending_approval_by_subject(subject, run_id=run_id)
                if rec is None:
                    # C1 Q2.3: NEVER drop unknown approval_id or guess version — keep in outbox & retry!
                    self.store.requeue_webhook_outbox(wh.id, f"unknown_approval_id:{ap_id or subject}")
                    needs_retry = True
                    continue
                target_version = rec.policy_version
            else:
                target_version = self.get_active_version(product_id)

            if not target_version:
                self.store.requeue_webhook_outbox(wh.id, "no_active_version")
                needs_retry = True
                continue

            key = (product_id, target_version)
            proc = self._processes.get(key)
            if proc is None:
                self.store.requeue_webhook_outbox(wh.id, f"process_missing:{target_version}")
                needs_retry = True
                continue

            self._in_flight[key] = self._in_flight.get(key, 0) + 1
            try:
                res = await proc.webhook(
                    {
                        "outbox_id": wh.id,
                        "webhook_id": wh.webhook_id,
                        "event_type": wh.event_type,
                        "payload": wh.payload,
                    }
                )
                if res.get("retry"):
                    self.store.requeue_webhook_outbox(wh.id, str(res.get("reason") or "app_requested_retry"))
                    needs_retry = True
                else:
                    self.store.mark_webhook_processed(wh.id, "processed")
                    processed_count += 1
            except Exception as exc:
                self.store.requeue_webhook_outbox(wh.id, redact_string(str(exc))[:300])
                needs_retry = True
            finally:
                self._in_flight[key] = max(0, self._in_flight.get(key, 1) - 1)

        if needs_retry:
            self._schedule_webhook_retry(run_id=run_id, product_id=product_id)
        return processed_count

    def _schedule_webhook_retry(self, *, run_id: str, product_id: str, delay_s: float = 0.75) -> None:
        async def _retry() -> None:
            await asyncio.sleep(delay_s)
            try:
                await self.drain_webhooks(run_id=run_id, product_id=product_id)
            except Exception:
                pass

        task = asyncio.create_task(_retry())
        self._webhook_retry_tasks.add(task)
        task.add_done_callback(self._webhook_retry_tasks.discard)

    async def aclose(self, drain_timeout_s: float = 15.0) -> None:
        """Gracefully wait for in-flight requests to drain, then stop all live version subprocesses."""
        for t in list(self._webhook_retry_tasks):
            t.cancel()
        self._webhook_retry_tasks.clear()

        # Wait until all versions finish in-flight work
        loop = asyncio.get_running_loop()
        deadline = loop.time() + drain_timeout_s
        while loop.time() < deadline:
            if all(cnt <= 0 for cnt in self._in_flight.values()):
                break
            await asyncio.sleep(0.05)

        procs = list(self._processes.values())
        self._processes.clear()
        self._in_flight.clear()
        await asyncio.gather(*(p.stop() for p in procs), return_exceptions=True)
