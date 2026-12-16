"""Background order processor for contract_check and pluggable runtime order pipelines."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Protocol

import httpx

from harness.config import HarnessConfig
from harness.redaction import redact_data, redact_string
from harness.storage import StateStore, utc_now_iso
from harness.world_client import ClientFactory, WorldMCPClient, is_real_world_url

logger = logging.getLogger(__name__)

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def bump_release_version(current_version: str | None) -> str:
    """Return the next semver string (e.g. None -> '1.0.0', '1.0.0' -> '2.0.0')."""
    if not current_version:
        return "1.0.0"
    match = _SEMVER_RE.match(current_version.strip())
    if match:
        major = int(match.group(1))
        return f"{major + 1}.0.0"
    return f"{current_version.strip()}.1"


class OrderRunner(Protocol):
    """Protocol for background order execution (contract_check or full harness builder)."""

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
    ) -> None: ...


class ContractCheckOrderWorker:
    """Handles background order execution with https:// guard, dynamic tools/list, and contract_check lifecycle."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        *,
        world_transport: httpx.AsyncBaseTransport | None = None,
        world_client_factory: ClientFactory | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._world_transport = world_transport
        self._world_client_factory = world_client_factory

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

        # Critical spec rule: during Check contract, world.mcp_url is synthetic.
        # Guard ALL background world calls strictly on mcp_url.startswith("https://").
        if not is_real_world_url(mcp_url):
            started_at = utc_now_iso()
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="world_guard",
                status="skipped",
                started_at=started_at,
                ended_at=utc_now_iso(),
                details={
                    "reason": "non_https_world_mcp_url",
                    "world_mcp_url": mcp_url,
                    "mode": self.config.mode,
                    "kind": kind,
                    "product_id": product_id,
                },
            )
            if self.config.mode == "contract_check":
                target_version = (
                    "1.0.0"
                    if kind == "new_product"
                    else bump_release_version(self.store.get_product_version(product_id))
                )
                self.store.set_product_version(
                    product_id,
                    target_version,
                    run_id=run_id,
                    order_id=order_id,
                )
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="live",
                    stage="synthetic_complete",
                    note="Synthetic world URL; skipped external world calls",
                    release=target_version,
                )
            else:
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="failed",
                    stage="world_guard",
                    note="Non-HTTPS world.mcp_url skipped by safety guard",
                )
            return

        factory_token = (world or {}).get("factory_token")
        app_token = (world or {}).get("app_token")

        current_stage = "world_discovery"
        stage_t0 = time.monotonic()
        stage_started_at = utc_now_iso()
        try:
            async with WorldMCPClient(
                mcp_url=mcp_url,
                factory_token=factory_token,
                app_token=app_token,
                transport=self._world_transport,
                client_factory=self._world_client_factory,
            ) as world_client:
                # 1. Dynamic tools/list discovery (never hardcode tool schemas)
                self.store.update_order_status(
                    order_id,
                    run_id=run_id,
                    state="discovering",
                    stage="tools_list",
                    note="Discovering world tools dynamically",
                )
                discovered = await world_client.discover_tools()
                tools_summary = discovered.summary_for_log()
                self._write_tools_snapshot(run_id, order_id, mcp_url, tools_summary)
                self.store.append_ledger_log(
                    run_id=run_id,
                    order_id=order_id,
                    stage="world_discovery",
                    status="ok",
                    started_at=stage_started_at,
                    ended_at=utc_now_iso(),
                    duration_ms=int((time.monotonic() - stage_t0) * 1000),
                    details={
                        "world_mcp_url": mcp_url,
                        "factory_tool_names": discovered.factory_tool_names,
                        "app_tool_names": discovered.app_tool_names,
                        "factory_tools": tools_summary["factory_tools"],
                        "app_tools": tools_summary["app_tools"],
                    },
                )

                # 2. Call view (if exposed in tools/list)
                current_stage = "world_view"
                stage_t0 = time.monotonic()
                stage_started_at = utc_now_iso()
                if discovered.resolve_factory_tool("view", aliases=("world_view", "world_brief")):
                    view_result = await world_client.call_view()
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage="world_view",
                        status="ok",
                        started_at=stage_started_at,
                        ended_at=utc_now_iso(),
                        duration_ms=int((time.monotonic() - stage_t0) * 1000),
                        details={"view": redact_data(view_result)},
                    )
                else:
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage="world_view",
                        status="skipped",
                        started_at=stage_started_at,
                        ended_at=utc_now_iso(),
                        details={"reason": "view tool not listed in tools/list"},
                    )

                if self.config.mode != "contract_check":
                    # In full runtime mode, Milestone 2+ replaces or extends this worker.
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="building",
                        stage="awaiting_runtime_builder",
                        note="World discovery complete; runtime builder not yet attached",
                    )
                    return

                # 3. Contract-check completion flow
                if kind == "new_product":
                    target_version = "1.0.0"
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="building",
                        stage="contract_check_build",
                        note="Preparing contract_check release",
                    )
                    current_stage = "mark_build_complete"
                    stage_t0 = time.monotonic()
                    stage_started_at = utc_now_iso()
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="deploying",
                        stage="mark_build_complete",
                        note=f"Reporting build complete for {product_id}@{target_version}",
                    )
                    # Explicitly pass product_id and omit webhook_url & endpoints over Relay.
                    mbc_result = await world_client.call_mark_build_complete(
                        order_id=order_id,
                        product_id=product_id,
                        version=target_version,
                        notes="contract_check release (Relay transport)",
                    )
                    self.store.set_product_version(
                        product_id,
                        target_version,
                        run_id=run_id,
                        order_id=order_id,
                    )
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="live",
                        stage="live",
                        note="mark_build_complete succeeded",
                        release=target_version,
                    )
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage="mark_build_complete",
                        status="ok",
                        started_at=stage_started_at,
                        ended_at=utc_now_iso(),
                        duration_ms=int((time.monotonic() - stage_t0) * 1000),
                        details={
                            "product_id": product_id,
                            "version": target_version,
                            "result": redact_data(mbc_result),
                        },
                    )
                elif kind == "change":
                    current_ver = self.store.get_product_version(product_id)
                    target_version = bump_release_version(current_ver)
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="building",
                        stage="contract_check_change",
                        note=f"Preparing change release {target_version}",
                    )
                    current_stage = "report_change_live"
                    stage_t0 = time.monotonic()
                    stage_started_at = utc_now_iso()
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="deploying",
                        stage="report_change_live",
                        note=f"Reporting change live for {product_id}@{target_version}",
                    )
                    rcl_result = await world_client.call_report_change_live(
                        order_id=order_id,
                        version=target_version,
                    )
                    self.store.set_product_version(
                        product_id,
                        target_version,
                        run_id=run_id,
                        order_id=order_id,
                    )
                    self.store.update_order_status(
                        order_id,
                        run_id=run_id,
                        state="live",
                        stage="live",
                        note="report_change_live succeeded",
                        release=target_version,
                    )
                    self.store.append_ledger_log(
                        run_id=run_id,
                        order_id=order_id,
                        stage="report_change_live",
                        status="ok",
                        started_at=stage_started_at,
                        ended_at=utc_now_iso(),
                        duration_ms=int((time.monotonic() - stage_t0) * 1000),
                        details={
                            "product_id": product_id,
                            "previous_version": current_ver,
                            "version": target_version,
                            "result": redact_data(rcl_result),
                        },
                    )
                else:
                    raise ValueError(f"Unsupported order kind: {kind!r}")
        except Exception as exc:
            redacted_err = redact_string(str(exc))
            logger.exception(
                "Order %s failed during stage %s: %s", order_id, current_stage, redacted_err
            )
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=current_stage,
                status="failed",
                started_at=stage_started_at,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={"product_id": product_id, "kind": kind},
                error=redacted_err,
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage=current_stage,
                note=redacted_err[:500],
            )

    def _write_tools_snapshot(
        self, run_id: str, order_id: str, mcp_url: str, tools_summary: dict[str, Any]
    ) -> None:
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id.strip())[:80] or "run"
        safe_order = re.sub(r"[^A-Za-z0-9._-]+", "_", order_id.strip())[:80] or "order"
        out_path = self.store.logs_dir / f"world-tools-{safe_run}-{safe_order}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "timestamp": utc_now_iso(),
            "run_id": run_id,
            "order_id": order_id,
            "world_mcp_url": mcp_url,
            **tools_summary,
        }
        out_path.write_text(
            json.dumps(redact_data(payload), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
