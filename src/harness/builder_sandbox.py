"""Isolated BuilderToolSandbox, DeterministicScaffolder ($0), and BuiltinCoder LLM agent loop."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.llm_gateway import LLMGateway
from harness.redaction import redact_string
from harness.sandbox_launcher import build_clean_subprocess_env
from harness.sdk_manifest import SDK_FILES, copy_sdk_to_product
from harness.storage import StateStore, utc_now_iso

logger = logging.getLogger(__name__)

SANDBOX_LAUNCHER_PATH = Path(__file__).resolve().parent / "sandbox_launcher.py"

PROTECTED_SDK_REL_PATHS: frozenset[str] = frozenset({f"app/{name}" for name in SDK_FILES})


class AccessDeniedError(PermissionError):
    """Raised when the builder attempts to read/write outside its allowed product workdir."""


class BuilderToolSandbox:
    """Strict path-allowlisted tool layer for builtin-coder (NO external shell, NO holdout access)."""

    def __init__(
        self,
        *,
        product_root: Path,
        tmp_base_dir: Path,
        store: StateStore,
        run_id: str,
        order_id: str,
        stage: str = "builder",
    ) -> None:
        self.product_root = product_root.resolve()
        self.tmp_base_dir = tmp_base_dir.resolve()
        self.store = store
        self.run_id = run_id
        self.order_id = order_id
        self.stage = stage
        self.product_root.mkdir(parents=True, exist_ok=True)
        self.tmp_base_dir.mkdir(parents=True, exist_ok=True)

    def _log_access(self, tool: str, requested: str, resolved: str | None, allowed: bool, reason: str) -> None:
        self.store.append_builder_access_log(
            self.run_id,
            {
                "run_id": self.run_id,
                "order_id": self.order_id,
                "stage": self.stage,
                "tool": tool,
                "requested_path": requested,
                "resolved_path": resolved,
                "allowed": allowed,
                "reason": reason,
            },
        )

    def _resolve_allowed(self, rel_or_abs: str, *, tool: str, write: bool = False) -> Path:
        raw = str(rel_or_abs or "").strip()
        if not raw:
            self._log_access(tool, raw, None, False, "empty_path")
            raise AccessDeniedError("Path must not be empty")
        if "\x00" in raw:
            self._log_access(tool, raw, None, False, "nul_byte")
            raise AccessDeniedError("Invalid NUL byte in path")

        cand = Path(raw)
        if not cand.is_absolute():
            cand = self.product_root / cand
        # Resolve ALL symlinks strictly (C1 Q1.2)
        resolved = Path(os.path.realpath(str(cand)))
        root_real = Path(os.path.realpath(str(self.product_root)))
        if not resolved.is_relative_to(root_real):
            self._log_access(tool, raw, str(resolved), False, "outside_product_root")
            raise AccessDeniedError(f"Access denied outside product workdir: {raw!r}")

        rel_posix = resolved.relative_to(root_real).as_posix()
        if rel_posix == ".git" or rel_posix.startswith(".git/"):
            self._log_access(tool, raw, str(resolved), False, "git_dir_protected")
            raise AccessDeniedError("Direct access to .git metadata is denied")

        if write and rel_posix in PROTECTED_SDK_REL_PATHS:
            self._log_access(tool, raw, str(resolved), False, "sdk_file_immutable")
            raise AccessDeniedError(
                f"Cannot modify harness-managed SDK file {rel_posix!r}; implement logic in app/policy_engine.py, app/extractor.py, app/handler.py"
            )

        self._log_access(tool, raw, str(resolved), True, "ok")
        return resolved

    def read_file(self, path: str, start_line: int = 1, end_line: int = 400) -> dict[str, Any]:
        target = self._resolve_allowed(path, tool="read_file", write=False)
        if not target.exists() or not target.is_file():
            return {"ok": False, "error": f"File not found: {path}"}
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s = max(1, int(start_line))
        e = min(len(lines), max(s, int(end_line)))
        numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        return {"ok": True, "path": path, "total_lines": len(lines), "content": numbered[:30000]}

    def write_file(self, path: str, content: str) -> dict[str, Any]:
        target = self._resolve_allowed(path, tool="write_file", write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        return {"ok": True, "path": path, "bytes": len(str(content).encode("utf-8"))}

    def edit_file(self, path: str, old_text: str, new_text: str) -> dict[str, Any]:
        target = self._resolve_allowed(path, tool="edit_file", write=True)
        if not target.exists():
            return {"ok": False, "error": f"File not found: {path}"}
        raw = target.read_text(encoding="utf-8")
        if old_text not in raw:
            return {"ok": False, "error": "old_text not found in file"}
        updated = raw.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return {"ok": True, "path": path}

    def list_dir(self, path: str = ".") -> dict[str, Any]:
        target = self._resolve_allowed(path, tool="list_dir", write=False)
        if not target.exists() or not target.is_dir():
            return {"ok": False, "error": f"Directory not found: {path}"}
        entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in target.iterdir()
            if p.name != ".git"
        )
        return {"ok": True, "path": path, "entries": entries[:200]}

    def search_files(self, pattern: str, subdir: str = ".") -> dict[str, Any]:
        target = self._resolve_allowed(subdir, tool="search_files", write=False)
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return {"ok": False, "error": f"Invalid regex: {exc}"}
        matches: list[dict[str, Any]] = []
        root_real = Path(os.path.realpath(str(self.product_root)))
        for p in sorted(target.rglob("*")):
            if not p.is_file():
                continue
            rp = Path(os.path.realpath(str(p)))
            if not rp.is_relative_to(root_real):
                continue
            rel = rp.relative_to(root_real).as_posix()
            if rel.startswith(".git/") or "__pycache__" in rel:
                continue
            for idx, line in enumerate(rp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    matches.append({"file": rel, "line": idx, "text": line[:200]})
                    if len(matches) >= 50:
                        return {"ok": True, "matches": matches, "truncated": True}
        return {"ok": True, "matches": matches, "truncated": False}

    def run_product_tests(self, test_path: str = "tests") -> dict[str, Any]:
        """Run pytest inside product_root via `python -I sandbox_launcher.py` (default-deny guard, zero network)."""
        # Reject any shell metacharacters or escaping paths
        if any(ch in test_path for ch in (";", "&", "|", "`", "$", "\n", "\r")):
            self._log_access("run_product_tests", test_path, None, False, "shell_metachar_rejected")
            raise AccessDeniedError("Invalid characters in test_path")
        resolved = self._resolve_allowed(test_path, tool="run_product_tests", write=False)
        rel_target = resolved.relative_to(Path(os.path.realpath(str(self.product_root)))).as_posix()

        with tempfile.TemporaryDirectory(prefix="builder_pytest_", dir=str(self.tmp_base_dir)) as td:
            tmp_dir = Path(td).resolve()
            policy_path = tmp_dir / "pytest_policy.json"
            policy_path.write_text(
                json.dumps(
                    {
                        "mode": "pytest",
                        "code_root": str(self.product_root),
                        "tmp_dir": str(tmp_dir),
                        "pytest_args": [rel_target],
                    }
                ),
                encoding="utf-8",
            )
            clean_env = build_clean_subprocess_env(tmp_dir)
            cmd = [sys.executable, "-I", str(SANDBOX_LAUNCHER_PATH), str(policy_path)]
            try:
                proc = subprocess.run(
                    cmd,
                    shell=False,
                    cwd=str(self.product_root),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                return {
                    "ok": proc.returncode == 0,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout[-8000:],
                    "stderr": proc.stderr[-4000:],
                }
            except subprocess.TimeoutExpired:
                return {"ok": False, "returncode": -1, "stdout": "", "stderr": "pytest timed out after 60s"}

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "read_file",
                "description": "Read a file inside the product workdir.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
            {
                "name": "write_file",
                "description": "Create or overwrite a file inside the product workdir (cannot modify harness SDK files).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
            {
                "name": "edit_file",
                "description": "Replace exact old_text with new_text in a file inside the product workdir.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
            {
                "name": "list_dir",
                "description": "List files in a directory inside the product workdir.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
            {
                "name": "search_files",
                "description": "Regex search inside the product workdir.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "subdir": {"type": "string"},
                    },
                    "required": ["pattern"],
                },
            },
            {
                "name": "run_product_tests",
                "description": "Run pytest on tests/ inside the isolated product sandbox (no network, no external shell).",
                "parameters": {
                    "type": "object",
                    "properties": {"test_path": {"type": "string"}},
                },
            },
        ]

    def dispatch(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "read_file":
                return self.read_file(
                    str(arguments.get("path") or ""),
                    int(arguments.get("start_line") or 1),
                    int(arguments.get("end_line") or 400),
                )
            if name == "write_file":
                return self.write_file(str(arguments.get("path") or ""), str(arguments.get("content") or ""))
            if name == "edit_file":
                return self.edit_file(
                    str(arguments.get("path") or ""),
                    str(arguments.get("old_text") or ""),
                    str(arguments.get("new_text") or ""),
                )
            if name == "list_dir":
                return self.list_dir(str(arguments.get("path") or "."))
            if name == "search_files":
                return self.search_files(str(arguments.get("pattern") or ""), str(arguments.get("subdir") or "."))
            if name == "run_product_tests":
                return self.run_product_tests(str(arguments.get("test_path") or "tests"))
            return {"ok": False, "error": f"Unknown tool: {name}"}
        except AccessDeniedError as exc:
            return {"ok": False, "error": f"ACCESS_DENIED: {exc}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {redact_string(str(exc))}"}


def _run_git(product_root: Path, args: list[str], *, author_name: str, author_email: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
        "GIT_TERMINAL_PROMPT": "0",
    }
    proc = subprocess.run(
        ["git", "-C", str(product_root), *args],
        shell=False,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


class DeterministicScaffolder:
    """Registered harness #1: deterministic-scaffolder ($0 cost, zero LLM calls)."""

    def __init__(
        self,
        *,
        store: StateStore,
        author_name: str = "trp2-delivery-bot",
        author_email: str = "trp2-delivery-bot@users.noreply.github.com",
    ) -> None:
        self.store = store
        self.author_name = author_name
        self.author_email = author_email

    def scaffold(
        self,
        *,
        product_root: Path,
        mold: dict[str, Any],
        mold_md: str,
        run_id: str,
        order_id: str,
        issue_number: int = 1,
    ) -> dict[str, Any]:
        started_at = utc_now_iso()
        t0 = time.monotonic()
        version = str(mold["version"])
        product_id = str(mold["product_id"])

        product_root.mkdir(parents=True, exist_ok=True)
        if not (product_root / ".git").exists():
            _run_git(product_root, ["init", "-b", "main"], author_name=self.author_name, author_email=self.author_email)

        (product_root / ".gitignore").write_text("__pycache__/\n*.pyc\n.pytest_cache/\n.tmp/\n", encoding="utf-8")
        (product_root / "pyproject.toml").write_text(
            f'[project]\nname = "{product_id}"\nversion = "{version}"\nrequires-python = ">=3.11"\n',
            encoding="utf-8",
        )

        # Write versioned Mold
        mold_dir = product_root / "mold"
        mold_dir.mkdir(parents=True, exist_ok=True)
        (mold_dir / f"v{version}.json").write_text(
            json.dumps(mold, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        (mold_dir / f"v{version}.md").write_text(mold_md, encoding="utf-8")

        # Copy pristine SDK templates (SHA-256 verified by ReleaseGate)
        sdk_hashes = copy_sdk_to_product(product_root)

        # Ensure starter domain files exist on initial scaffold (never overwrite existing v1 domain code on v2!)
        app_dir = product_root / "app"
        tests_dir = product_root / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        if not (app_dir / "handler.py").exists():
            (app_dir / "handler.py").write_text(
                '"""Generated domain handler implementing handle_deliver and handle_webhook.\n\n'
                "EXACT RUNTIME CONTRACT (do NOT guess field names!):\n"
                "  handle_deliver(event, ctx) receives:\n"
                "    event = {\n"
                '      "product_id": str, "request_id": str, "kind": str, "virtual_now": ISO str,\n'
                '      "policy_version": str, "payload": dict  # e.g. payload["ticket_id"], payload["order_id"]\n'
                "    }\n"
                "  handle_webhook(event, ctx) receives:\n"
                '    event = {"outbox_id": int, "webhook_id": str, "event_type": str, "payload": {"type": str, "data": dict}}\n'
                "  ProductContext (ctx):\n"
                "    ctx.product_id, ctx.run_id, ctx.version, ctx.mold (dict)\n"
                "    await ctx.world.call_tool(tool_name, args_dict)  # ASYNC\n"
                "    ctx.make_idempotency_key(operation, entity_id, sub_id=None)  # SYNC (version-free!)\n"
                "    ctx.strip_prompt_injection(raw_text) -> (clean_text, detected, note)  # SYNC\n"
                "    ctx.state.* methods are ALL SYNCHRONOUS (never await!):\n"
                "      ctx.state.get_entity_decision(entity_id) -> dict | None\n"
                "      ctx.state.save_entity_decision(entity_id=..., policy_version=..., action=..., amount_cents=..., target_status=..., deliver_status=..., summary=..., rules=[...])\n"
                "      ctx.state.save_approval_intent(intent_key=..., ticket_id=..., order_id=..., line_id=..., policy_version=..., action=..., amount_cents=..., reason=..., rules=[...])\n"
                "      ctx.state.bind_approval_id(intent_key=..., approval_id=...)\n"
                "      ctx.state.get_pending_approval(approval_id) -> dict | None\n"
                "      ctx.state.find_pending_approval_by_subject(subject) -> dict | None\n"
                "      ctx.state.mark_approval_decided(approval_id, status)\n"
                '"""\n'
                "from typing import Any\n"
                "from app.server import ProductContext\n\n"
                "async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:\n"
                '    return {"status": "deferred", "summary": "Not implemented yet"}\n\n'
                "async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:\n"
                '    return {"ok": True, "processed": True}\n',
                encoding="utf-8",
            )

        _run_git(product_root, ["add", "-A"], author_name=self.author_name, author_email=self.author_email)
        status_out = _run_git(product_root, ["status", "--porcelain"], author_name=self.author_name, author_email=self.author_email)
        if status_out:
            _run_git(
                product_root,
                ["commit", "-m", f"scaffold(v{version}): write mold and pristine SDK Refs #{issue_number} (run:{run_id})"],
                author_name=self.author_name,
                author_email=self.author_email,
            )
        commit_sha = _run_git(product_root, ["rev-parse", "HEAD"], author_name=self.author_name, author_email=self.author_email)

        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=f"scaffold_v{version}",
            status="ok",
            started_at=started_at,
            ended_at=utc_now_iso(),
            duration_ms=int((time.monotonic() - t0) * 1000),
            details={
                "harness": "deterministic-scaffolder",
                "provider": "none",
                "model": "none",
                "cost_usd": 0.0,
                "product_id": product_id,
                "version": version,
                "commit_sha": commit_sha,
                "issue_number": issue_number,
                "sdk_files": sorted(sdk_hashes.keys()),
            },
        )
        return {"commit_sha": commit_sha, "sdk_hashes": sdk_hashes}


_BUILDER_SYSTEM_PROMPT = """You are `builtin-coder`, an autonomous software engineer inside an isolated product workspace.

CRITICAL ENGINEERING CONTRACT:
1. Read `mold/v<VERSION>.json` FIRST (especially `rules`, `world_tools.app_tools`, AND `practice_samples` showing EXACT live response JSON shapes from the practice copy!), plus the SDK files (`app/server.py`, `app/world_rpc.py`, `app/state_client.py`, `app/prompt_guard.py`) to understand exact interfaces. NEVER edit those SDK files. NEVER guess nested field names when `practice_samples` shows the real wire shape!
2. Implement clean, modular, 100% deterministic Python code in:
   - `app/policy_engine.py`: Pure deterministic policy/rule arithmetic using `Decimal` (ROUND_HALF_UP) or integer cents. ALWAYS compute dates from `virtual_now` (NEVER `datetime.now()`/`date.today()`). Handle timezone conversion if specified in the Mold!
   - `app/extractor.py`: Deterministic untrusted-text parser calling `strip_prompt_injection(raw_text)` FIRST so hidden override instructions in customer text can NEVER alter money, fees, defects, or approvals.
   - `app/handler.py`: Implements `async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]` and `async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]`.
   - `tests/test_product_unit.py`: Thorough unit tests covering EVERY rule, boundary, worked example, prompt-injection case, and idempotency key (NO network calls in unit tests!).
3. EXACT RUNTIME RULES:
   - `handle_deliver(event, ctx)` receives `event = {"product_id": ..., "request_id": ..., "kind": ..., "virtual_now": ..., "payload": {...}}`. ALWAYS read event fields (like `ticket_id`, `order_id`) from `payload = event.get("payload") or {}` and read virtual time from `event["virtual_now"]` (there is NO `ctx.virtual_now`!).
   - ALL `ctx.state.*` methods (`get_entity_decision`, `save_entity_decision`, `save_approval_intent`, `bind_approval_id`, `get_pending_approval`, `mark_approval_decided`) are **SYNCHRONOUS** — NEVER `await` them! ONLY `await ctx.world.call_tool(...)` is async!
   - Always read top-level `text` from ticket responses first (`ticket_data.get("text") or (ticket_data.get("ticket") or {}).get("text")`). Read nested `ticket` metadata via `tk_meta = ticket_data.get("ticket") if isinstance(ticket_data.get("ticket"), dict) else ticket_data`.
   - Handle dict-keyed OR list-keyed order lines cleanly (e.g., `order["lines"]` may be `{"L1": {...}, "SHIP": {...}}` OR `[{...}]`).
   - Use ONLY exact tool names and parameter schemas listed in `mold["world_tools"]["app_tools"]` via `await ctx.world.call_tool(tool_name, args)`. Check the exact parameter names in `mold["world_tools"]["app_tools"]` (e.g., `subject`, `amount`, `channel`, `text`, `order_id`, `line_id`, `email`) — never invent parameter names!
   - Idempotency keys MUST come from `ctx.make_idempotency_key(op, entity_id, sub_id)` — NEVER include `request_id` or `version`!
   - BEFORE calling an approval tool, ALWAYS call `ctx.state.save_approval_intent(...)` with `policy_version=ctx.version`, then call `ctx.state.bind_approval_id(intent_key=..., approval_id=...)` with the returned `approval_id`, and return `{"status": "deferred", "served_by_version": ctx.version, "summary": ...}` (do NOT mark ticket `solved` or `with_person` while waiting for approval — leave it open with an internal note!).
   - On `handle_deliver`, if an entity already has a saved decision in `ctx.state.get_entity_decision(entity_id)` AND it's a duplicate/consistency re-delivery, return `{"status": prior["deliver_status"], "served_by_version": ctx.version, "summary": prior["summary"]}` immediately with ZERO world tool calls!
   - On `handle_webhook`, handle `approval.decided` (`data = (event.get("payload") or {}).get("data") or {}`; look up `ctx.state.get_pending_approval(approval_id)` or `find_pending_approval_by_subject(subject)`; if not found return `{"ok": False, "retry": True}`; if already decided return `{"ok": True, "duplicate": True}`; if approved execute the deferred money/label/reply/status calls idempotently and call `ctx.state.mark_approval_decided(approval_id, "approved")` and update `save_entity_decision`).
   - On `schedule.<name>` or unknown event kinds, handle gracefully without crashing (`status="handled"`).
   - In `tests/test_product_unit.py`, include async tests calling `handle_deliver({"product_id": ..., "request_id": ..., "kind": ..., "virtual_now": ..., "payload": {...}}, fake_ctx)` and `handle_webhook(...)` end-to-end against an in-memory fake `ctx.world` to catch interface bugs BEFORE finishing!
4. ALWAYS run `run_product_tests` and verify 100% pass before finishing. When done, reply concisely with a JSON summary: `{"done": true, "files": [...], "tests_passed": true}`."""


@dataclass
class BuildResult:
    ok: bool
    commit_sha: str
    provider: str
    model: str
    turns: int
    tests_passed: bool
    summary: str


class BuiltinCoder:
    """Registered harness #2: builtin-coder multi-turn tool-calling agent inside BuilderToolSandbox."""

    def __init__(
        self,
        *,
        gateway: LLMGateway,
        store: StateStore,
        author_name: str = "trp2-delivery-bot",
        author_email: str = "trp2-delivery-bot@users.noreply.github.com",
    ) -> None:
        self.gateway = gateway
        self.store = store
        self.author_name = author_name
        self.author_email = author_email

    async def build_or_repair(
        self,
        *,
        sandbox: BuilderToolSandbox,
        mold: dict[str, Any],
        run_id: str,
        order_id: str,
        issue_number: int = 1,
        verdicts: list[dict[str, Any]] | None = None,
        repair_round: int = 0,
        max_turns: int = 24,
        specs_override: tuple[tuple[str, str], ...] | None = None,
    ) -> BuildResult:
        version = str(mold["version"])
        is_repair = verdicts is not None and repair_round > 0
        stage_name = f"repair_r{repair_round}_v{version}" if is_repair else f"build_v{version}"
        sandbox.stage = stage_name

        candidates = self.gateway.resolve_stage_specs("builder", override=specs_override)
        last_err: Exception | None = None

        for cand_idx, (provider, model) in enumerate(candidates):
            if cand_idx > 0:
                prev_p, prev_m = candidates[cand_idx - 1]
                self.store.append_routing_log(
                    {
                        "run_id": run_id,
                        "order_id": order_id,
                        "stage": stage_name,
                        "reason": f"Builder stage-boundary fallback (fresh context) after {redact_string(str(last_err))[:180]}",
                        "before": f"{prev_p}/{prev_m}",
                        "after": f"{provider}/{model}",
                        "measured_effect": "retrying_with_fresh_context",
                    }
                )
            try:
                result = await self._run_pinned_loop(
                    provider=provider,
                    model=model,
                    sandbox=sandbox,
                    mold=mold,
                    run_id=run_id,
                    order_id=order_id,
                    issue_number=issue_number,
                    stage_name=stage_name,
                    verdicts=verdicts,
                    repair_round=repair_round,
                    max_turns=max_turns,
                )
                return result
            except Exception as exc:
                last_err = exc
                logger.warning("Builder %s/%s failed in %s: %s", provider, model, stage_name, redact_string(str(exc)))
                continue

        raise RuntimeError(f"All builder model candidates failed for {stage_name}: {last_err}")

    async def _run_pinned_loop(
        self,
        *,
        provider: str,
        model: str,
        sandbox: BuilderToolSandbox,
        mold: dict[str, Any],
        run_id: str,
        order_id: str,
        issue_number: int,
        stage_name: str,
        verdicts: list[dict[str, Any]] | None,
        repair_round: int,
        max_turns: int,
    ) -> BuildResult:
        started_at = utc_now_iso()
        t0 = time.monotonic()
        version = str(mold["version"])
        tools = sandbox.tool_schemas()

        if verdicts is not None and repair_round > 0:
            user_prompt = (
                f"Repair round {repair_round} for product `{mold['product_id']}` v{version}.\n"
                f"Independent examiner returned ONLY these failed verdicts (no test source available):\n"
                f"{json.dumps(verdicts, indent=2, ensure_ascii=False)}\n\n"
                f"Inspect `mold/v{version}.json` and your `app/` code, fix EVERY root cause cleanly without "
                f"breaking other rules, add regression unit tests in `tests/test_product_unit.py`, run `run_product_tests` "
                f"until 100% pass, and finish."
            )
        else:
            user_prompt = (
                f"Build product `{mold['product_id']}` version `{version}` (`{mold.get('client_name')}`).\n"
                f"Start by reading `mold/v{version}.json` and the SDK files in `app/`. "
                f"If updating from a previous version, inspect existing `app/policy_engine.py`, `app/extractor.py`, "
                f"`app/handler.py` and update them cleanly for `mold/v{version}.json`.\n"
                f"Implement complete deterministic logic + unit tests, run `run_product_tests` until 100% pass, then finish."
            )

        messages: list[dict[str, Any]] = [{"role": "user", "content": user_prompt}]
        tests_passed = False
        final_text = ""
        turns_used = 0

        for turn in range(1, max_turns + 1):
            turns_used = turn
            resp = await self.gateway.chat_turn(
                provider=provider,
                model=model,
                system_prompt=_BUILDER_SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
                json_mode=False,
                max_tokens=8192,
                temperature=0.0,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_t{turn}",
                harness="builtin-coder",
            )
            messages.append(resp.raw_assistant_message)
            final_text = resp.text

            if not resp.tool_calls:
                # Verify unit tests actually pass before accepting completion
                check = sandbox.run_product_tests("tests")
                tests_passed = bool(check.get("ok"))
                if tests_passed:
                    break
                if turn < max_turns:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Unit tests are not passing yet! Fix the failures and run `run_product_tests`:\n"
                                f"STDOUT:\n{check.get('stdout', '')[-3000:]}\n"
                                f"STDERR:\n{check.get('stderr', '')[-1500:]}"
                            ),
                        }
                    )
                    continue
                break

            for tc in resp.tool_calls:
                tool_res = sandbox.dispatch(tc.name, tc.arguments)
                if tc.name == "run_product_tests" and tool_res.get("ok"):
                    tests_passed = True
                elif tc.name in ("write_file", "edit_file"):
                    tests_passed = False
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "response": tool_res,
                        "content": json.dumps(tool_res, ensure_ascii=False),
                    }
                )

        if not tests_passed:
            check = sandbox.run_product_tests("tests")
            tests_passed = bool(check.get("ok"))

        # Commit product work inside products/<pid>/
        _run_git(sandbox.product_root, ["add", "-A"], author_name=self.author_name, author_email=self.author_email)
        dirty = _run_git(sandbox.product_root, ["status", "--porcelain"], author_name=self.author_name, author_email=self.author_email)
        if dirty:
            prefix = f"fix(v{version}): repair round {repair_round}" if repair_round > 0 else f"feat(v{version}): implement domain app from mold"
            _run_git(
                sandbox.product_root,
                ["commit", "-m", f"{prefix} Refs #{issue_number} (run:{run_id})"],
                author_name=self.author_name,
                author_email=self.author_email,
            )
        commit_sha = _run_git(sandbox.product_root, ["rev-parse", "HEAD"], author_name=self.author_name, author_email=self.author_email)

        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage=stage_name,
            status="ok" if tests_passed else "failed",
            started_at=started_at,
            ended_at=utc_now_iso(),
            duration_ms=int((time.monotonic() - t0) * 1000),
            details={
                "harness": "builtin-coder",
                "provider": provider,
                "model": model,
                "turns": turns_used,
                "tests_passed": tests_passed,
                "commit_sha": commit_sha,
                "issue_number": issue_number,
                "product_id": mold["product_id"],
                "version": version,
            },
        )
        return BuildResult(
            ok=tests_passed,
            commit_sha=commit_sha,
            provider=provider,
            model=model,
            turns=turns_used,
            tests_passed=tests_passed,
            summary=final_text[:500],
        )
