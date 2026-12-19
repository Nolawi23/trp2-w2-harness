"""World-outage resilience + restart resume (C1, 18 Dec, after Larkspur Run 2 01a28a96 died on a 4-min world hang)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from fake_halden_world import FakeHaldenWorld
from harness.autonomous_worker import (
    AutonomousOrderWorker,
    _is_transient_world_error,
    _world_wait_until_epoch,
)
from harness.config import HarnessConfig
from harness.front_door import FrontDoor
from harness.llm_gateway import LLMGateway
from harness.mcp_client import MCPError
from harness.storage import StateStore


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


class _FlakyTransport(httpx.AsyncBaseTransport):
    """Times out the first `fail` requests (like the 18 Dec Sim Hours hang), then passes through."""

    def __init__(self, inner: httpx.AsyncBaseTransport, fail: int) -> None:
        self.inner = inner
        self.fail = fail
        self.timeouts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.fail > 0:
            self.fail -= 1
            self.timeouts += 1
            raise httpx.ReadTimeout("simulated world hang", request=request)
        return await self.inner.handle_async_request(request)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _bank(tmp_path: Path) -> Path:
    f = tmp_path / "mini_bank.yaml"
    f.write_text(
        '- persona: rosa\n  topic: tone\n  question: "How should we sign replies?"\n  why: "sig"\n  allow_followup: false\n',
        encoding="utf-8",
    )
    return f


def _make_worker(tmp_path: Path, store: StateStore, transport: httpx.AsyncBaseTransport) -> tuple[AutonomousOrderWorker, FrontDoor]:
    cfg = HarnessConfig(
        env="dev", mode="runtime", data_dir=tmp_path, discovery_only=True, question_bank_path=_bank(tmp_path)
    )
    fd = FrontDoor(cfg, store)
    worker = AutonomousOrderWorker(cfg, store, fd, publish_mode="local", world_transport=transport)
    worker.gateway = LLMGateway(store=store, environ={})
    worker._world_wait_backoff_s = (0.01,)

    async def _fake_deploy(**kwargs: Any) -> dict[str, Any]:
        store.set_product_version(kwargs["product_id"], kwargs["version"], run_id=kwargs["run_id"], order_id=kwargs["order_id"])
        return {"version": kwargs["version"], "commit_sha": kwargs["commit_sha"], "port": 0}

    worker.process_manager.deploy_version = _fake_deploy  # type: ignore[method-assign]
    fd.order_runner = worker
    return worker, fd


def _ledger(tmp_path: Path, run_id: str) -> list[dict[str, Any]]:
    p = tmp_path / "ledger" / f"{run_id}.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def test_transient_error_classification() -> None:
    req = httpx.Request("POST", "https://simhours.10academy.org/api/mcp")
    assert _is_transient_world_error(httpx.ReadTimeout("t", request=req))
    assert _is_transient_world_error(httpx.ConnectError("c", request=req))
    assert _is_transient_world_error(MCPError("MCP HTTP 504 from https://x: gateway"))
    assert not _is_transient_world_error(MCPError("MCP HTTP 401 from https://x: bad token"))
    assert not _is_transient_world_error(ValueError("bug"))


def test_wait_until_reserves_phase2_and_build() -> None:
    now = 1_000_000.0
    exp = datetime.fromtimestamp(now + 7200, tz=timezone.utc)
    assert _world_wait_until_epoch({"expires_at": _iso(exp)}, now=now) == now + 7200 - 55 * 60 - 10 * 60
    assert _world_wait_until_epoch({}, now=now) == now + 30 * 60


def test_order_survives_world_hang_then_completes(tmp_path: Path) -> None:
    world = FakeHaldenWorld(wrap_inner_result=True)
    flaky = _FlakyTransport(world.transport(), fail=5)  # one full discover_tools attempt (5 MCP tries) times out

    async def _run() -> None:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, flaky)
        try:
            await fd.submit_order(
                {
                    "order_id": "ord-1",
                    "run_id": "run-hang",
                    "kind": "new_product",
                    "client_name": "Demo Co",
                    "request_text": "Build desk",
                    "virtual_now": "2026-03-08T18:00:00Z",
                    "world": {
                        "mcp_url": "https://simhours.10academy.org/api/mcp",
                        "factory_token": world.factory_token,
                        "app_token": world.app_token,
                        "expires_at": _iso(datetime.now(timezone.utc) + timedelta(hours=2)),
                    },
                }
            )
            await fd.drain_background_tasks(timeout=90.0)
            st = store.get_order("ord-1", run_id="run-hang")
            assert st is not None and st.state == "live"
            assert len(world.build_completes) == 1
            assert flaky.timeouts == 5
            stages = [(r.get("stage"), r.get("status")) for r in _ledger(tmp_path, "run-hang")]
            assert ("waiting_for_world", "retry") in stages
            assert ("waiting_for_world", "ok") in stages
            assert not list((tmp_path / "state").glob("pending-autonomous-*.json"))  # cleared on success
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def test_gives_up_only_when_no_time_left_and_keeps_pending_file(tmp_path: Path) -> None:
    world = FakeHaldenWorld(wrap_inner_result=True)
    flaky = _FlakyTransport(world.transport(), fail=10_000)

    async def _run() -> None:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, flaky)
        try:
            await fd.submit_order(
                {
                    "order_id": "ord-2",
                    "run_id": "run-late",
                    "kind": "new_product",
                    "client_name": "Demo Co",
                    "request_text": "Build desk",
                    "virtual_now": "2026-03-08T18:00:00Z",
                    "world": {
                        "mcp_url": "https://simhours.10academy.org/api/mcp",
                        "factory_token": world.factory_token,
                        "app_token": world.app_token,
                        # 60 min left < Phase 2 reserve + min build -> no waiting allowed
                        "expires_at": _iso(datetime.now(timezone.utc) + timedelta(minutes=60)),
                    },
                }
            )
            await fd.drain_background_tasks(timeout=90.0)
            st = store.get_order("ord-2", run_id="run-late")
            assert st is not None and st.state == "failed"
            files = list((tmp_path / "state").glob("pending-autonomous-*.json"))
            assert len(files) == 1
            assert stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def test_resume_pending_order_after_restart(tmp_path: Path) -> None:
    world = FakeHaldenWorld(wrap_inner_result=True)

    async def _run() -> None:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, world.transport())
        try:
            state_dir = tmp_path / "state"
            state_dir.mkdir(parents=True, exist_ok=True)

            def _seed(order_id: str, run_id: str, expires: datetime) -> None:
                store.create_order_if_absent(
                    order_id=order_id,
                    run_id=run_id,
                    kind="new_product",
                    product_id=f"demo-{order_id}",
                    client_name="Demo Co",
                    request_text="Build desk",
                    virtual_now="2026-03-08T18:00:00Z",
                    world_mcp_url="https://simhours.10academy.org/api/mcp",
                    submit_response={"accepted": True, "product_id": f"demo-{order_id}"},
                    initial_state="queued",
                    stage="accepted",
                    note="seeded",
                    release=None,
                )
                worker._save_pending_order(
                    {
                        "order_id": order_id,
                        "run_id": run_id,
                        "kind": "new_product",
                        "product_id": f"demo-{order_id}",
                        "client_name": "Demo Co",
                        "request_text": "Build desk",
                        "virtual_now": "2026-03-08T18:00:00Z",
                        "world": {
                            "mcp_url": "https://simhours.10academy.org/api/mcp",
                            "factory_token": world.factory_token,
                            "app_token": world.app_token,
                            "expires_at": _iso(expires),
                        },
                        "env": "dev",
                    }
                )

            now = datetime.now(timezone.utc)
            _seed("ord-ok", "run-resume", now + timedelta(hours=2))
            _seed("ord-old", "run-expired", now + timedelta(minutes=30))  # too late for Phase 2 -> not resumed

            # 7 questions were already asked before the restart -> cap drops to 48
            conv = tmp_path / "conversations" / "run-resume.jsonl"
            conv.parent.mkdir(parents=True, exist_ok=True)
            conv.write_text(
                "".join(json.dumps({"kind": "ask_person", "order_id": "ord-ok"}) + "\n" for _ in range(7)),
                encoding="utf-8",
            )
            assert worker._discovery_cap("run-resume", "ord-ok") == 48

            resumed = await worker.resume_pending_orders()
            assert resumed == ["ord-ok"]
            await fd.drain_background_tasks(timeout=60.0)
            st = store.get_order("ord-ok", run_id="run-resume")
            assert st is not None and st.state == "live"
            assert len(world.build_completes) == 1
            names = sorted(p.name for p in state_dir.glob("pending-autonomous-*.json"))
            assert names == ["pending-autonomous-run-expired-ord-old.json"]
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def _pending(order_id: str, run_id: str, world: Any, env: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "order_id": order_id,
        "run_id": run_id,
        "kind": "change",
        "product_id": f"demo-{order_id}",
        "client_name": "Demo Co",
        "request_text": "Change something",
        "virtual_now": "2026-03-08T18:00:00Z",
        "world": {
            "mcp_url": "https://simhours.10academy.org/api/mcp",
            "factory_token": world.factory_token,
            "app_token": world.app_token,
            "expires_at": _iso(datetime.now(timezone.utc) + timedelta(hours=2)),
        },
    }
    if env is not None:
        out["env"] = env
    return out


def test_terminal_run_error_classification() -> None:
    from harness.autonomous_worker import _is_terminal_run_error

    ended = MCPError(
        'MCPToolError: MCP tool \'report_change_live\' failed: {"data":null,"error":{"code":"run_ended","message":"the run has ended"}}'
    )
    assert _is_terminal_run_error(ended)
    assert _is_terminal_run_error(MCPError("MCP HTTP 401 from https://x: bad token"))
    assert _is_terminal_run_error(RuntimeError("token_expired"))
    assert not _is_terminal_run_error(MCPError("MCP HTTP 503 from https://x"))


def test_run_ended_marks_order_and_run_terminal_and_never_resumes(tmp_path: Path) -> None:
    world = FakeHaldenWorld(wrap_inner_result=True)

    async def _run() -> None:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, world.transport())

        async def _ended(*args: Any, **kwargs: Any) -> Any:
            raise MCPError('MCP tool failed: {"data":null,"error":{"code":"run_ended","message":"the run has ended"}}')

        worker._discover_with_wait = _ended  # type: ignore[method-assign]
        try:
            await fd.submit_order(
                {
                    "order_id": "ord-end",
                    "run_id": "run-ended",
                    "kind": "new_product",
                    "client_name": "Demo Co",
                    "request_text": "Build desk",
                    "virtual_now": "2026-03-08T18:00:00Z",
                    "world": _pending("x", "y", world, None)["world"],
                }
            )
            await fd.drain_background_tasks(timeout=30.0)
            assert worker.is_run_terminal("run-ended")
            rec = store.get_order("ord-end", run_id="run-ended")
            assert rec is not None and rec.stage == "run_ended"
            # pending file is kept (nothing deleted) but never resumed
            assert list((tmp_path / "state").glob("pending-autonomous-run-ended-*.json"))
            assert await worker.resume_pending_orders() == []
            assert any(r["stage"] == "run_terminal" for r in _ledger(tmp_path, "run-ended"))
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())


def test_resume_skips_other_env_missing_env_and_terminal_runs(tmp_path: Path) -> None:
    world = FakeHaldenWorld(wrap_inner_result=True)

    async def _run() -> None:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, world.transport())  # env=dev
        try:
            worker._save_pending_order(_pending("ord-graded", "run-g", world, "graded"))
            worker._save_pending_order(_pending("ord-noenv", "run-n", world, None))
            worker._save_pending_order(_pending("ord-ended", "run-e", world, "dev"))
            worker.mark_run_terminal("run-e", order_id=None, reason="run_ended")
            assert await worker.resume_pending_orders() == []
            assert len(list((tmp_path / "state").glob("pending-autonomous-*.json"))) == 3  # nothing deleted
        finally:
            await worker.aclose()
            store.close()

    asyncio.run(_run())
