"""Publishing never blocks build/gate/deploy: GitHub errors fall back to the local mirror and are ledgered."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

import harness.git_publisher as gp_mod
from fake_halden_world import FakeHaldenWorld
from harness.git_publisher import BotGitPublisher, PublishedRepo
from test_world_outage_resume import _iso, _ledger, _make_store, _make_worker

FAKE_TOKEN = "fake-bot-pat-for-tests"


def _github_publisher(store: Any, tmp_path: Path, handler: Any) -> BotGitPublisher:
    return BotGitPublisher(
        store=store,
        mode="github",
        local_remotes_dir=tmp_path / "remotes",
        bot_token=FAKE_TOKEN,
        bot_login="test-bot",
        allow_pre_friday_github=True,
        transport=httpx.MockTransport(handler),
    )


def _run_order(tmp_path: Path, configure: Any) -> tuple[list[dict[str, Any]], Any, list[str]]:
    world = FakeHaldenWorld(wrap_inner_result=True)
    deployed: list[str] = []

    async def _run() -> Any:
        store = _make_store(tmp_path)
        worker, fd = _make_worker(tmp_path, store, world.transport())
        orig_deploy = worker.process_manager.deploy_version

        async def _deploy(**kw: Any) -> Any:
            deployed.append(kw["version"])
            return await orig_deploy(**kw)

        worker.process_manager.deploy_version = _deploy  # type: ignore[method-assign]
        configure(worker, store)
        try:
            await fd.submit_order(
                {
                    "order_id": "ord-pub",
                    "run_id": "run-pub",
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
            return store.get_order("ord-pub", run_id="run-pub")
        finally:
            await worker.aclose()
            store.close()

    rec = asyncio.run(_run())
    return _ledger(tmp_path, "run-pub"), rec, deployed


def _no_token_anywhere(tmp_path: Path) -> None:
    for f in (tmp_path / "ledger").glob("*.jsonl"):
        assert FAKE_TOKEN not in f.read_text(encoding="utf-8")


def test_github_failure_on_open_still_deploys_and_ledgers(tmp_path: Path, monkeypatch: Any) -> None:
    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(gp_mod.asyncio, "sleep", _no_sleep)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/user":
            return httpx.Response(200, json={"login": "test-bot"})
        return httpx.Response(503, text="unavailable")

    def configure(worker: Any, store: Any) -> None:
        worker.publisher = _github_publisher(store, tmp_path, handler)

    rows, rec, deployed = _run_order(tmp_path, configure)
    assert rec is not None and rec.state == "live"
    assert deployed == ["1.0.0"]
    stages = [(r["stage"], r["status"]) for r in rows]
    assert ("publish_failed_v1.0.0", "failed") in stages
    fail = next(r for r in rows if r["stage"] == "publish_failed_v1.0.0")
    assert fail["details"]["step"] == "open_issue" and fail["details"]["fallback"] == "local_mirror"
    assert ("issue_opened_v1.0.0", "ok") in stages  # local mirror issue
    pub = next(r for r in rows if r["stage"] == "published_v1.0.0")
    assert pub["details"]["mode"] == "local" and pub["details"]["commit_sha"]
    _no_token_anywhere(tmp_path)


def test_github_failure_on_push_still_deploys_and_ledgers(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/user":
            return httpx.Response(200, json={"login": "test-bot"})
        if req.method == "GET":
            return httpx.Response(200, json={"html_url": "https://github.com/test-bot/repo"})
        if req.url.path.endswith("/issues"):
            return httpx.Response(201, json={"number": 7})
        return httpx.Response(500)

    def configure(worker: Any, store: Any) -> None:
        pub = _github_publisher(store, tmp_path, handler)
        orig_push = pub.push_and_close_issue

        async def _push(*, published: PublishedRepo, **kw: Any) -> dict[str, Any]:
            if published.mode == "github":  # never a real git push to GitHub in tests
                raise RuntimeError("git push failed: simulated 403")
            return await orig_push(published=published, **kw)

        pub.push_and_close_issue = _push  # type: ignore[method-assign]
        worker.publisher = pub

    rows, rec, deployed = _run_order(tmp_path, configure)
    assert rec is not None and rec.state == "live"
    assert deployed == ["1.0.0"]
    fails = [r for r in rows if r["stage"] == "publish_failed_v1.0.0"]
    assert [f["details"]["step"] for f in fails] == ["push_close"]
    assert "RuntimeError" in fails[0]["error"]
    opened = [r for r in rows if r["stage"] == "issue_opened_v1.0.0"]
    assert {o["details"]["mode"] for o in opened} == {"github", "local"}
    pub = next(r for r in rows if r["stage"] == "published_v1.0.0")
    assert pub["details"]["mode"] == "local"
    _no_token_anywhere(tmp_path)


def test_local_mode_writes_issue_and_publish_ledger_entries(tmp_path: Path) -> None:
    rows, rec, deployed = _run_order(tmp_path, lambda worker, store: None)  # _make_worker uses local mode
    assert rec is not None and rec.state == "live"
    opened = next(r for r in rows if r["stage"] == "issue_opened_v1.0.0")
    assert opened["details"]["mode"] == "local"
    assert opened["details"]["repo_path"].endswith(".git") and opened["details"]["issue_number"] == 1
    pub = next(r for r in rows if r["stage"] == "published_v1.0.0")
    assert pub["details"]["commit_sha"] and pub["details"]["tag"] == "v1.0.0"
    assert not any(r["stage"].startswith("publish_failed") for r in rows)


def test_github_calls_retry_502_with_backoff_and_30s_timeout(tmp_path: Path, monkeypatch: Any) -> None:
    slept: list[float] = []

    async def _sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(gp_mod.asyncio, "sleep", _sleep)
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(502)
        return httpx.Response(200, json={"login": "test-bot"})

    store = _make_store(tmp_path)
    try:
        pub = _github_publisher(store, tmp_path, handler)
        assert pub._client().timeout.read == 30.0
        assert asyncio.run(pub.verify_bot_identity()) == "test-bot"
        assert calls["n"] == 3 and len(slept) == 2 and slept[1] > slept[0] > 0
    finally:
        store.close()
