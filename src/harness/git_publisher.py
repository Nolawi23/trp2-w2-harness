"""Bot-identity Product Repo & Issue Publisher (separate GitHub bot account + fine-grained PAT, or local bare remote)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from harness.backoff import backoff_delay, parse_retry_after
from harness.redaction import redact_string
from harness.storage import StateStore, utc_now_iso

logger = logging.getLogger(__name__)

# Hard Friday 09:00 EAT (06:00 UTC) guard for non-dev GitHub publishing
FRIDAY_OPEN_UTC = datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)
FORBIDDEN_PERSONAL_LOGINS: frozenset[str] = frozenset({"nolawi23"})
GITHUB_TIMEOUT_S = 30.0
GITHUB_MAX_ATTEMPTS = 4
_RETRY_STATUSES = frozenset({429, 502, 503, 504})


class PublisherSafetyError(RuntimeError):
    """Raised when a personal token or pre-Friday publish violates hard safety rules."""


@dataclass(slots=True)
class PublishedRepo:
    mode: str  # "local" | "github"
    repo_url: str
    owner: str
    repo_name: str
    issue_number: int


def _safe_repo_name(product_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", product_id.strip().lower()).strip("-")
    return slug[:80] or "trp2-product"


class BotGitPublisher:
    """Creates per-product repo + tracked issues under a dedicated GitHub bot account (NEVER personal Nolawi23)."""

    def __init__(
        self,
        *,
        store: StateStore,
        mode: str = "local",
        local_remotes_dir: Path | None = None,
        bot_token: str | None = None,
        bot_login: str | None = None,
        bot_email: str | None = None,
        allow_pre_friday_github: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store = store
        self.mode = mode.strip().lower()
        if self.mode not in ("local", "github"):
            raise ValueError(f"Unsupported publish mode {self.mode!r}; expected 'local' or 'github'")
        self.local_remotes_dir = (local_remotes_dir or (store.logs_dir / "local-remotes")).resolve()
        # Explicitly ONLY read dedicated bot env var — NEVER inherit personal GH_TOKEN / GITHUB_TOKEN!
        self._bot_token = (bot_token if bot_token is not None else os.environ.get("HARNESS_BOT_GH_TOKEN", "")).strip()
        self.bot_login = (bot_login or os.environ.get("HARNESS_BOT_LOGIN") or "trp2-delivery-bot").strip()
        self.bot_email = (
            bot_email
            or os.environ.get("HARNESS_BOT_EMAIL")
            or f"{self.bot_login}@users.noreply.github.com"
        ).strip()
        self.allow_pre_friday_github = allow_pre_friday_github
        self._transport = transport
        self._verified_login: str | None = None
        self._issue_counters: dict[str, int] = {}

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="https://api.github.com",
            headers={
                "Authorization": f"Bearer {self._bot_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=httpx.Timeout(GITHUB_TIMEOUT_S, connect=10.0),
            transport=self._transport,
        )

    async def _gh(self, client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One GitHub API call: ~30 s timeout; 429/502/503/504 and timeouts retried with the shared backoff."""
        for attempt in range(1, GITHUB_MAX_ATTEMPTS + 1):
            try:
                resp = await client.request(method, url, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= GITHUB_MAX_ATTEMPTS:
                    raise
                delay = backoff_delay(attempt)
                logger.warning("GitHub %s %s: %s (attempt %d, retry in %.1fs)", method, url, type(exc).__name__, attempt, delay)
                await asyncio.sleep(delay)
                continue
            if resp.status_code in _RETRY_STATUSES and attempt < GITHUB_MAX_ATTEMPTS:
                delay = backoff_delay(attempt, retry_after_s=parse_retry_after(resp.headers.get("retry-after")))
                logger.warning("GitHub %s %s: HTTP %d (attempt %d, retry in %.1fs)", method, url, resp.status_code, attempt, delay)
                await asyncio.sleep(delay)
                continue
            return resp
        raise RuntimeError("unreachable")

    async def verify_bot_identity(self) -> str:
        """Verify GitHub bot token via /user and HARD-FAIL if it belongs to personal Nolawi23 account."""
        if self.mode != "github":
            return self.bot_login
        if not self._bot_token:
            raise PublisherSafetyError(
                "Missing HARNESS_BOT_GH_TOKEN. Never use personal GH_TOKEN/GITHUB_TOKEN."
            )
        if not self.allow_pre_friday_github and datetime.now(timezone.utc) < FRIDAY_OPEN_UTC:
            raise PublisherSafetyError(
                "Refusing GitHub product publish before Fri 18 Dec 2026 09:00 EAT (06:00 UTC) without explicit dev flag."
            )
        if self._verified_login is not None:
            return self._verified_login

        async with self._client() as client:
            resp = await self._gh(client, "GET", "/user")
            if resp.status_code != 200:
                raise PublisherSafetyError(f"GitHub /user auth failed (HTTP {resp.status_code}): {resp.text[:200]}")
            login = str(resp.json().get("login") or "").strip()
            if not login:
                raise PublisherSafetyError("GitHub /user returned empty login")
            if login.lower() in FORBIDDEN_PERSONAL_LOGINS:
                raise PublisherSafetyError(
                    f"SAFETY REFUSAL: HARNESS_BOT_GH_TOKEN belongs to personal account {login!r}. "
                    "Must use a dedicated bot GitHub account."
                )
            self._verified_login = login
            self.bot_login = login
            return login

    async def ensure_repo_and_open_issue(
        self,
        *,
        product_id: str,
        product_root: Path,
        client_name: str,
        version: str,
        run_id: str,
        order_id: str,
        title: str,
        body: str,
        force_local: bool = False,
    ) -> PublishedRepo:
        """Ensure per-product repo exists and open a tracked issue (GitHub API or local `.issues/` mirror).

        force_local=True uses the local bare remote + `.issues/` mirror even in github mode (fallback).
        """
        repo_name = _safe_repo_name(product_id)
        if self.mode == "local" or force_local:
            bare_dir = self.local_remotes_dir / f"{repo_name}.git"
            bare_dir.parent.mkdir(parents=True, exist_ok=True)
            if not bare_dir.exists():
                subprocess.run(
                    ["git", "init", "--bare", str(bare_dir)],
                    shell=False,
                    check=True,
                    capture_output=True,
                )
            issue_num = self._issue_counters.get(product_id, 0) + 1
            self._issue_counters[product_id] = issue_num
            self._write_local_issue(product_root, issue_num, title, body, state="open")
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=f"issue_opened_v{version}",
                status="ok",
                details={
                    "mode": "local",
                    "repo_path": str(bare_dir),
                    "issue_number": issue_num,
                    "issue_file": str(product_root / ".issues" / f"issue-{issue_num:03d}.md"),
                    "repo_name": repo_name,
                },
            )
            return PublishedRepo(
                mode="local",
                repo_url=bare_dir.as_uri(),
                owner=self.bot_login,
                repo_name=repo_name,
                issue_number=issue_num,
            )

        owner = await self.verify_bot_identity()
        async with self._client() as client:
            # Create repo if it does not already exist
            check = await self._gh(client, "GET", f"/repos/{owner}/{repo_name}")
            if check.status_code == 404:
                cr = await self._gh(
                    client,
                    "POST",
                    "/user/repos",
                    json={
                        "name": repo_name,
                        "description": f"Autonomous delivery product for {client_name} ({product_id})",
                        "private": False,
                        "has_issues": True,
                        "auto_init": False,
                    },
                )
                if cr.status_code not in (200, 201):
                    raise RuntimeError(f"POST /user/repos failed (HTTP {cr.status_code}): {cr.text[:250]}")
                repo_url = str(cr.json().get("html_url") or f"https://github.com/{owner}/{repo_name}")
            elif check.status_code == 200:
                repo_url = str(check.json().get("html_url") or f"https://github.com/{owner}/{repo_name}")
            else:
                raise RuntimeError(f"GET /repos/{owner}/{repo_name} failed (HTTP {check.status_code}): {check.text[:200]}")

            # Open tracked issue
            ir = await self._gh(
                client,
                "POST",
                f"/repos/{owner}/{repo_name}/issues",
                json={"title": title, "body": body},
            )
            if ir.status_code not in (200, 201):
                raise RuntimeError(f"POST issues failed (HTTP {ir.status_code}): {ir.text[:250]}")
            issue_num = int(ir.json()["number"])

        self._write_local_issue(product_root, issue_num, title, body, state="open")
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=f"issue_opened_v{version}",
            status="ok",
            details={"mode": "github", "repo_url": repo_url, "issue_number": issue_num, "owner": owner, "repo_name": repo_name},
        )
        return PublishedRepo(mode="github", repo_url=repo_url, owner=owner, repo_name=repo_name, issue_number=issue_num)

    async def push_and_close_issue(
        self,
        *,
        published: PublishedRepo,
        product_root: Path,
        version: str,
        commit_sha: str,
        run_id: str,
        order_id: str,
        closing_note: str,
    ) -> dict[str, Any]:
        """Tag v<version>, push to remote using ephemeral auth (no token in .git/config), and close issue."""
        tag = f"v{version}"
        git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
            "GIT_AUTHOR_NAME": self.bot_login,
            "GIT_AUTHOR_EMAIL": self.bot_email,
            "GIT_COMMITTER_NAME": self.bot_login,
            "GIT_COMMITTER_EMAIL": self.bot_email,
            "GIT_TERMINAL_PROMPT": "0",
        }
        subprocess.run(
            ["git", "-C", str(product_root), "tag", "-f", tag, commit_sha],
            shell=False,
            env=git_env,
            check=True,
            capture_output=True,
        )

        if published.mode == "local":
            push_url = published.repo_url
            subprocess.run(
                ["git", "-C", str(product_root), "push", push_url, "HEAD:refs/heads/main", f"refs/tags/{tag}"],
                shell=False,
                env=git_env,
                check=True,
                capture_output=True,
            )
            self._write_local_issue(product_root, published.issue_number, f"[v{version}] closed", closing_note, state="closed")
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=f"published_v{version}",
                status="ok",
                details={
                    "mode": "local",
                    "repo_url": published.repo_url,
                    "commit_sha": commit_sha,
                    "tag": tag,
                    "issue_number": published.issue_number,
                },
            )
            return {"mode": "local", "pushed": True, "repo_url": published.repo_url, "commit_sha": commit_sha, "tag": tag}

        owner = await self.verify_bot_identity()
        push_url = f"https://github.com/{owner}/{published.repo_name}.git"
        # Pass PAT ephemerally via GIT_ASKPASS script in temp dir — NEVER written to .git/config or logs!
        with tempfile.TemporaryDirectory(prefix="gh_askpass_") as td:
            askpass = Path(td) / "askpass.sh"
            askpass.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                '  *Username*) printf "%s\\n" "$HARNESS_ASKPASS_USER" ;;\n'
                '  *) printf "%s\\n" "$HARNESS_ASKPASS_TOKEN" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            askpass.chmod(0o700)
            push_env = dict(git_env)
            push_env["GIT_ASKPASS"] = str(askpass)
            push_env["HARNESS_ASKPASS_USER"] = owner
            push_env["HARNESS_ASKPASS_TOKEN"] = self._bot_token
            # Ignore OS/user credential helpers (e.g. macOS osxkeychain, gh) so a personal
            # GitHub login can never be used for the push: only the bot token via GIT_ASKPASS.
            push_env["GIT_CONFIG_NOSYSTEM"] = "1"
            proc = subprocess.run(
                [
                    "git",
                    "-c", "credential.helper=",
                    "-c", "credential.https://github.com.helper=",
                    "-C", str(product_root),
                    "push", push_url, "HEAD:refs/heads/main", f"refs/tags/{tag}",
                ],
                shell=False,
                env=push_env,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git push failed: {redact_string(proc.stderr)[:300]}")

        async with self._client() as client:
            cm = await self._gh(
                client,
                "POST",
                f"/repos/{owner}/{published.repo_name}/issues/{published.issue_number}/comments",
                json={"body": closing_note},
            )
            cl = await self._gh(
                client,
                "PATCH",
                f"/repos/{owner}/{published.repo_name}/issues/{published.issue_number}",
                json={"state": "closed"},
            )
            for what, r in (("comment", cm), ("close", cl)):
                if r.status_code >= 400:
                    raise RuntimeError(f"Issue {what} failed (HTTP {r.status_code}) after push of {tag}")

        self._write_local_issue(product_root, published.issue_number, f"[v{version}] closed", closing_note, state="closed")
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=f"published_v{version}",
            status="ok",
            details={
                "mode": "github",
                "repo_url": published.repo_url,
                "commit_sha": commit_sha,
                "tag": tag,
                "issue_number": published.issue_number,
            },
        )
        return {"mode": "github", "pushed": True, "repo_url": published.repo_url, "commit_sha": commit_sha, "tag": tag}

    @staticmethod
    def _write_local_issue(product_root: Path, issue_num: int, title: str, body: str, *, state: str) -> None:
        issues_dir = product_root / ".issues"
        issues_dir.mkdir(parents=True, exist_ok=True)
        path = issues_dir / f"issue-{issue_num:03d}.md"
        if state == "open" or not path.exists():
            path.write_text(f"# Issue #{issue_num}: {title}\n\n- **State:** `{state}`\n\n{body}\n", encoding="utf-8")
        else:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n---\n**Closed ({utc_now_iso()}):**\n\n{body}\n")
