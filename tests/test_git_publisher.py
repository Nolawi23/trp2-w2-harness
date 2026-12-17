"""Tests for BotGitPublisher: anti-Nolawi23 guard, pre-Friday guard, and local bare repo push."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from harness.builder_sandbox import DeterministicScaffolder
from harness.git_publisher import BotGitPublisher, PublisherSafetyError
from harness.storage import StateStore


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


@pytest.mark.asyncio
async def test_bot_publisher_refuses_personal_nolawi23_token(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/user":
                return httpx.Response(200, json={"login": "Nolawi23"})
            return httpx.Response(404)

        pub = BotGitPublisher(
            store=store,
            mode="github",
            bot_token="fake-pat",
            allow_pre_friday_github=True,
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(PublisherSafetyError, match="Nolawi23"):
            await pub.verify_bot_identity()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_bot_publisher_local_bare_repo_and_issues(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        product_root = tmp_path / "products" / "demo-pub"
        scaffolder = DeterministicScaffolder(store=store)
        pub = BotGitPublisher(store=store, mode="local", local_remotes_dir=tmp_path / "remotes")
        repo = await pub.ensure_repo_and_open_issue(
            product_id="demo-pub",
            product_root=product_root,
            client_name="Demo",
            version="1.0.0",
            run_id="r-pub",
            order_id="o-1",
            title="[v1.0.0] Build Demo",
            body="Initial build",
        )
        assert repo.issue_number == 1
        sc = scaffolder.scaffold(
            product_root=product_root,
            mold={"product_id": "demo-pub", "version": "1.0.0", "client_name": "Demo", "world_tools": {}},
            mold_md="# Mold\n",
            run_id="r-pub",
            order_id="o-1",
            issue_number=repo.issue_number,
        )
        res = await pub.push_and_close_issue(
            published=repo,
            product_root=product_root,
            version="1.0.0",
            commit_sha=sc["commit_sha"],
            run_id="r-pub",
            order_id="o-1",
            closing_note="Released v1.0.0",
        )
        assert res["pushed"] is True
        bare_dir = tmp_path / "remotes" / "demo-pub.git"
        heads = subprocess.run(
            ["git", "--git-dir", str(bare_dir), "rev-parse", "refs/heads/main"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert heads == sc["commit_sha"]
    finally:
        store.close()
