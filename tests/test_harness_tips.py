"""Sim Hours harness tips: fast ack, growing jittered retries with Retry-After, 30 s call timeout, deferred finished."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx

import harness.mcp_client as mcp_mod
from harness.backoff import backoff_delay, parse_retry_after
from harness.config import HarnessConfig
from harness.front_door import FrontDoor
from harness.mcp_client import DEFAULT_MCP_TIMEOUT, MCPHttpClient
from harness.storage import StateStore


def _store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def test_backoff_grows_caps_jitters_and_respects_retry_after() -> None:
    assert [backoff_delay(n, rng=lambda: 0.0) for n in range(1, 8)] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert backoff_delay(3, rng=lambda: 1.0) == 5.0  # at most +25 % jitter
    assert backoff_delay(1, rng=lambda: 0.0, retry_after_s=7.0) == 7.0
    assert backoff_delay(1, rng=lambda: 0.0, retry_after_s=10_000.0) == 120.0
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("soon") is None
    assert parse_retry_after(None) is None


def test_world_call_timeout_is_about_30_seconds() -> None:
    assert DEFAULT_MCP_TIMEOUT.read == 30.0


def test_mcp_client_retries_503_with_growing_waits_and_retry_after(monkeypatch: Any) -> None:
    slept: list[float] = []

    async def _fake_sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(mcp_mod.asyncio, "sleep", _fake_sleep)
    calls = {"n": 0}

    def _handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "6"}, text="busy")
        if calls["n"] == 2:
            return httpx.Response(503, text="busy")
        body = json.loads(req.content)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}})

    async def _run() -> None:
        client = MCPHttpClient("https://world.example/mcp", transport=httpx.MockTransport(_handler))
        try:
            out = await client._post_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}})
            assert out["result"] == {"ok": True}
        finally:
            await client._client.aclose()

    asyncio.run(_run())
    assert calls["n"] == 3
    assert slept[0] >= 6.0  # Retry-After respected
    assert 2.0 <= slept[1] <= 2.5  # second retry waits longer (2 s + jitter), never instant
    assert all(s > 0 for s in slept)


class _SlowRunner:
    async def process_order(self, **kwargs: Any) -> None:
        await asyncio.sleep(5.0)


def test_submit_order_acks_before_background_build(tmp_path: Path) -> None:
    async def _run() -> None:
        store = _store(tmp_path)
        fd = FrontDoor(HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path), store)
        fd.order_runner = _SlowRunner()  # type: ignore[assignment]
        t0 = time.monotonic()
        await fd.submit_order(
            {
                "order_id": "o-ack",
                "run_id": "r-ack",
                "kind": "new_product",
                "client_name": "Test Co",
                "request_text": "build a desk",
                "virtual_now": "2026-03-09T09:00:00Z",
                "world": {"mcp_url": "https://world.example/mcp", "factory_token": "f", "app_token": "a"},
            }
        )
        assert time.monotonic() - t0 < 1.0
        assert fd._background_tasks  # build still running in the background
        for t in list(fd._background_tasks):
            t.cancel()
        store.close()

    asyncio.run(_run())


def test_guard_deferred_delivery_is_finished_in_background(tmp_path: Path) -> None:
    done: list[str] = []

    async def _run() -> None:
        store = _store(tmp_path)
        store.set_product_version("p-def", "1.0.0", run_id="r-def", order_id="o-1")
        fd = FrontDoor(HarnessConfig(env="dev", mode="runtime", data_dir=tmp_path), store)

        async def _slow(args: dict[str, Any], ver: str) -> dict[str, Any]:
            await asyncio.sleep(0.5)
            done.append(args["request_id"])
            return {"status": "handled", "summary": "ok"}

        fd.set_deliver_handler(_slow)
        r = await fd.deliver(
            {"product_id": "p-def", "request_id": "REQ-D", "kind": "ticket.created", "virtual_now": "2026-03-09T09:00:00Z", "payload": {"ticket_id": "T9"}},
            sent_wall_ms=int(time.time() * 1000),
            receipt_wall_ms=int(time.time() * 1000),
            guard_ms=100,
        )
        assert r["status"] == "deferred"
        assert done == []
        await fd.drain_background_tasks(timeout=5.0)
        assert done == ["REQ-D"]  # not cancelled by the guard: finished in the background
        rows = [json.loads(l) for f in (tmp_path / "ledger").glob("*.jsonl") for l in f.read_text().splitlines() if l.strip()]
        fin = [x for x in rows if x.get("stage") == "deferred_finish"]
        assert fin and fin[0]["status"] == "ok" and fin[0]["details"]["final_status"] == "handled"
        store.close()

    asyncio.run(_run())
