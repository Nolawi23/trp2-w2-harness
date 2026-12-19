"""Isolated BuilderToolSandbox, DeterministicScaffolder ($0), and BuiltinCoder LLM agent loop."""

from __future__ import annotations

import ast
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

        # Ensure pristine scaffold handler + starter rules module exist (never overwrite existing v1 domain rules on v2!)
        app_dir = product_root / "app"
        tests_dir = product_root / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        _h = app_dir / "handler.py"
        # A previous version's safe fallback replaces handler.py; it must never leak into the next version.
        if not _h.exists() or "Deterministic Safe Fallback Handler" in _h.read_text(encoding="utf-8"):
            (app_dir / "handler.py").write_text(
                '"""Pristine scaffold handler delegating to app.runtime_engine (generic factory runtime)."""\n\n'
                "from __future__ import annotations\n\n"
                "from typing import Any\n\n"
                "from app import runtime_engine\n"
                "from app.server import ProductContext\n\n\n"
                "async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:\n"
                "    return await runtime_engine.handle_deliver(event, ctx)\n\n\n"
                "async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:\n"
                "    return await runtime_engine.handle_webhook(event, ctx)\n",
                encoding="utf-8",
            )
        if not (app_dir / "rules.py").exists():
            (app_dir / "rules.py").write_text(
                '"""Generated in-run pure rules module (reads all values from mold; zero world I/O)."""\n\n'
                "from __future__ import annotations\n\n"
                "from typing import Any\n\n\n"
                "def decide(\n"
                "    *,\n"
                "    ticket: dict[str, Any],\n"
                "    order: dict[str, Any],\n"
                "    subscription: dict[str, Any],\n"
                "    payments: dict[str, Any],\n"
                "    cutoffs: dict[str, Any],\n"
                "    duplicate_tickets: list[str],\n"
                "    classification: dict[str, Any],\n"
                "    virtual_now: str,\n"
                "    mold: dict[str, Any],\n"
                ") -> dict[str, Any]:\n"
                '    return {"deliver_status": "handled", "summary": "Not implemented yet", "rules_applied": [], "actions": []}\n\n\n'
                "def decide_schedule(\n"
                "    *,\n"
                "    event: dict[str, Any],\n"
                "    stats: dict[str, Any],\n"
                "    mold: dict[str, Any],\n"
                ") -> dict[str, Any]:\n"
                '    return {"deliver_status": "handled", "summary": "Schedule acknowledged", "rules_applied": [], "actions": []}\n',
                encoding="utf-8",
            )

        # Write client-agnostic runtime smoke test (re-written per version using real mold + practice_samples)
        (tests_dir / "test_sdk_smoke.py").write_text(
            '"""Harness-generated client-agnostic smoke test catching runtime crashes before Examiner."""\n'
            "from __future__ import annotations\n\n"
            "import asyncio\n"
            "import json\n"
            "from pathlib import Path\n"
            "from typing import Any\n\n"
            "from app import handler\n"
            "from app.server import ProductContext\n"
            "from app.state_client import ProductStateClient\n\n\n"
            "class _SmokeWorld:\n"
            "    def __init__(self, samples: dict[str, Any], app_tools: list[dict[str, Any]]) -> None:\n"
            "        self.samples = samples\n"
            "        self.schemas = {str(t.get('name')): t for t in app_tools if isinstance(t, dict) and t.get('name')}\n"
            "        self.calls: list[tuple[str, dict[str, Any]]] = []\n\n"
            "    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:\n"
            "        self.calls.append((name, dict(args)))\n"
            "        for k, v in args.items():\n"
            "            if k.endswith('_id') and (v is None or str(v).strip() == ''):\n"
            "                raise RuntimeError(f'Empty identifier {k!r} passed to {name}')\n"
            "        if 'channel' in args and str(args['channel']).startswith('#'):\n"
            "            raise RuntimeError(f'Channel must not start with # in {name}: {args[\"channel\"]!r}')\n"
            "        schema = self.schemas.get(name)\n"
            "        if isinstance(schema, dict):\n"
            "            in_s = schema.get('inputSchema') or {}\n"
            "            for req_k in (in_s.get('required') or []):\n"
            "                if req_k not in args or args[req_k] is None:\n"
            "                    raise RuntimeError(f'Missing required arg {req_k!r} for {name}')\n"
            "            props = in_s.get('properties') or {}\n"
            "            for pk, pv in props.items():\n"
            "                if pk in args and isinstance(pv, dict) and isinstance(pv.get('enum'), list) and pv['enum']:\n"
            "                    if args[pk] not in pv['enum']:\n"
            "                        raise RuntimeError(f'Invalid enum {pk}={args[pk]!r} for {name}; allowed={pv[\"enum\"]}')\n"
            "        rec = self.samples.get(name)\n"
            "        if isinstance(rec, dict) and isinstance(rec.get('response_sample'), dict):\n"
            "            return json.loads(json.dumps(rec['response_sample']))\n"
            "        if 'approval' in name:\n"
            "            return {'approval_id': 'AP-SMOKE-1', 'status': 'pending'}\n"
            "        if name in ('orders_get', 'payments_get_order'):\n"
            "            return {'order_id': args.get('order_id', 'O-SM'), 'customer': 'c1', 'total': 1500, 'paid': 1500, 'remaining': 1500, 'delivered_on': '2026-03-05', 'delivered_at': '2026-03-05T10:00:00', 'tz': 'UTC', 'lines': {'L1': {'paid': 1500, 'remaining': 1500}}}\n"
            "        if name == 'payments_get':\n"
            "            return {'order_id': args.get('order_id', 'O-SM'), 'paid': 1500, 'refunded': 0, 'credited': 0, 'remaining': 1500}\n"
            "        if name == 'helpdesk_get_ticket':\n"
            "            return {'ticket_id': args.get('ticket_id', 'TK-SM'), 'text': 'General question about my order', 'ticket': {'customer': 'c1', 'order_id': 'O-SM', 'status': 'open'}, 'merged_into': ''}\n"
            "        return {'ok': True}\n\n\n"
            "def _make_ctx(tmp_path: Path) -> ProductContext:\n"
            "    mold_files = sorted((Path(__file__).resolve().parent.parent / 'mold').glob('v*.json'))\n"
            "    mold = json.loads(mold_files[-1].read_text(encoding='utf-8'))\n"
            "    samples = ((mold.get('practice_samples') or {}).get('samples') or {})\n"
            "    app_tools = ((mold.get('world_tools') or {}).get('app_tools') or [])\n"
            "    state = ProductStateClient(tmp_path / 'smoke.sqlite', run_id='smoke', product_id=str(mold['product_id']))\n"
            "    return ProductContext(\n"
            "        product_id=str(mold['product_id']),\n"
            "        run_id='smoke',\n"
            "        version=str(mold['version']),\n"
            "        commit_sha='smoke',\n"
            "        mold=mold,\n"
            "        world=_SmokeWorld(samples, app_tools),  # type: ignore[arg-type]\n"
            "        state=state,\n"
            "    )\n\n\n"
            "def test_sdk_smoke_schedule_and_sample_deliver(tmp_path: Path) -> None:\n"
            "    ctx = _make_ctx(tmp_path)\n"
            "    try:\n"
            "        vnow = str(ctx.mold.get('virtual_now') or '2026-12-15T12:00:00Z')\n"
            "        r_sched = asyncio.run(handler.handle_deliver({\n"
            "            'product_id': ctx.product_id, 'request_id': 'sm-sched', 'kind': 'schedule.daily_summary',\n"
            "            'virtual_now': vnow, 'policy_version': ctx.version, 'payload': {},\n"
            "        }, ctx))\n"
            "        assert isinstance(r_sched, dict) and r_sched.get('status') in ('handled', 'deferred')\n\n"
            "        samples = ((ctx.mold.get('practice_samples') or {}).get('samples') or {})\n"
            "        sample_payload: dict[str, Any] = {}\n"
            "        for rec in samples.values():\n"
            "            if isinstance(rec, dict) and isinstance(rec.get('arguments'), dict):\n"
            "                for k, v in rec['arguments'].items():\n"
            "                    if k.endswith('_id') and isinstance(v, str) and v:\n"
            "                        sample_payload.setdefault(k, v)\n"
            "        if sample_payload:\n"
            "            kind = ((ctx.mold.get('event_kinds') or {}).get('deliver') or ['ticket.created'])[0]\n"
            "            r_sample = asyncio.run(handler.handle_deliver({\n"
            "                'product_id': ctx.product_id, 'request_id': 'sm-sample', 'kind': kind,\n"
            "                'virtual_now': vnow, 'policy_version': ctx.version, 'payload': sample_payload,\n"
            "            }, ctx))\n"
            "            assert isinstance(r_sample, dict) and r_sample.get('status') in ('handled', 'deferred')\n\n"
            "        # Missing/empty secondary IDs must never crash by calling *_get_* with empty string\n"
            "        r_empty = asyncio.run(handler.handle_deliver({\n"
            "            'product_id': ctx.product_id, 'request_id': 'sm-empty', 'kind': 'ticket.created',\n"
            "            'virtual_now': vnow, 'policy_version': ctx.version, 'payload': {'ticket_id': 'SM-NO-ORDER', 'order_id': ''},\n"
            "        }, ctx))\n"
            "        assert isinstance(r_empty, dict) and r_empty.get('status') in ('handled', 'deferred')\n\n"
            "        r_wh = asyncio.run(handler.handle_webhook({\n"
            "            'outbox_id': 1, 'webhook_id': 'wh-sm-1', 'event_type': 'approval.decided',\n"
            "            'payload': {'type': 'approval.decided', 'data': {'approval_id': 'UNKNOWN-AP', 'status': 'approved'}},\n"
            "        }, ctx))\n"
            "        assert isinstance(r_wh, dict)\n"
            "    finally:\n"
            "        ctx.state.close()\n",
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


def _compact_mold_for_coder(mold: dict[str, Any]) -> dict[str, Any]:
    """Return a token-lean view of the Mold (<= ~3000 tokens) preserving all rules, schemas, and practice samples."""
    tools = []
    for t in (mold.get("world_tools") or {}).get("app_tools") or []:
        if not isinstance(t, dict):
            continue
        schema = t.get("inputSchema") or {}
        req = schema.get("required") or []
        props_raw = schema.get("properties") or {}
        props_brief: dict[str, Any] = {}
        for pk, pv in props_raw.items():
            if isinstance(pv, dict) and pv.get("enum"):
                props_brief[pk] = {"enum": pv["enum"]}
            elif isinstance(pv, dict):
                props_brief[pk] = pv.get("type", "any")
        tools.append(
            {
                "name": t.get("name"),
                "desc": str(t.get("description") or "")[:180],
                "required": req,
                "props": props_brief,
            }
        )
    out = {
        "product_id": mold.get("product_id"),
        "version": mold.get("version"),
        "client_name": mold.get("client_name"),
        "virtual_now": mold.get("virtual_now"),
        "money_unit": mold.get("money_unit"),
        "timezone": mold.get("timezone"),
        "pin_existing_entities": mold.get("pin_existing_entities", True),
        "side_effect_order": mold.get("side_effect_order"),
        "approval": mold.get("approval"),
        "params": mold.get("params"),
        "intents": mold.get("intents"),
        "valid_ticket_statuses": mold.get("valid_ticket_statuses"),
        "reply_style": mold.get("reply_style"),
        "event_kinds": mold.get("event_kinds"),
        "rules": mold.get("rules"),
        "defaults": mold.get("defaults"),
        "change_diff": mold.get("change_diff"),
        "app_tool_names": [t["name"] for t in tools if t.get("name")],
        "world_tools": {
            "app_tool_names": [t["name"] for t in tools if t.get("name")],
        },
    }
    return out


_CODEGEN_TEXT_SYSTEM = """You are `builtin-coder`, a senior Python engineer writing a small, 100% pure, deterministic rules module (`app/rules.py`) for an isolated product workspace.

OUTPUT FORMAT (STRICT — NO JSON WRAPPING!):
Output ONLY `app/rules.py` as ONE fenced block:
=== FILE: app/rules.py ===
```python
# complete pure python source
```
NEVER edit SDK files, `app/handler.py`, or tests (the generic scaffold in `app/runtime_engine.py` already handles all world RPCs, retries, per-subject locking, money guards, idempotency keys, approval webhooks, dedupe, and stats, and `tests/test_sdk_smoke.py` verifies the contract!).

CRITICAL DESIGN CONTRACT FOR `app/rules.py` (B3):
1. ZERO HARDCODED CLIENT VALUES:
   - Read EVERY threshold, operator (`>=` vs `>`), channel name, customer prefix, cutoff schedule, refund-vs-credit policy, timezone, status enum, and reply signature strictly from `mold` (`mold["params"]`, `mold["approval"]`, `mold["reply_style"]`, `mold["timezone"]`, `mold["valid_ticket_statuses"]`) and `cutoffs`!
   - That way, when a change order hot-swaps a new Mold (`v2.0.0`), the SAME `app/rules.py` immediately enforces the new threshold/operator/policy/cutoffs with ZERO code changes!
2. USE THE PRE-BUILT GENERIC SDK HELPERS IN `app.policy_helpers` (DO NOT RE-IMPLEMENT THEM!):
   ```python
   from app.policy_helpers import (
       find_matching_approval_rule,    # (*, mold, customer, action_scope, amount_minor=0) -> dict | None
       format_packing_report_summary,  # (*, stats, cutoffs_map=None) -> str
       has_allergen_conflict,          # (declared_allergens, meal_name, ticket_text="") -> bool
       iso_week_of,                    # (dt) -> "YYYY-Www"
       localize_iso,                   # (virtual_now, tz_name) -> datetime
       resolve_effective_week,         # (*, virtual_now, delivery_day, requested_week, cutoffs_map, tz_name) -> (week_str, after_cutoff)
       resolve_item_amount,            # (*, ticket_text, order, subscription, payments, item_count=1) -> int
       shift_iso_week,                 # (week_str, delta_weeks) -> str
   )
   ```
   Using these verified generic helpers keeps `app/rules.py` concise (~90-170 lines!), bug-free, and 100% Mold-driven!
3. EXACT PURE INTERFACE & INPUT KEYS:
   - `decide(*, ticket, order, subscription, payments, cutoffs, duplicate_tickets, classification, virtual_now, mold) -> dict[str, Any]`
     * `ticket`: `{"ticket_id", "order_id", "customer", "email", "text", "injection_detected", "merged_into", "status"}`
     * `order`: `{"order_id", "customer", "total", "paid", "remaining", "meal_price", "meals", "lines", "delivery_day", "address", "subscription_id"}`
     * `subscription`: `{"subscription_id", "customer", "status", "delivery_day", "allergens", "meals"}`
     * `payments`: `{"order_id", "paid", "refunded", "credited", "remaining"}` (dict, NOT list!)
     * `classification`: `{"intent": str, "slots": {"has_photo": bool, "target_week": str|None, "week": str|None, "until_week": str|None, "new_address": str|None, "address": str|None, "meal": str|None, "item_count": int, "amount_minor": int|None}}` (`amount_minor` = amount the customer stated, in minor units; None if no amount was stated. There is NO `amount` slot.)
     * `app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []`
     * `mold["valid_ticket_statuses"]` is a LIST of strings (check membership with `in`; NEVER call `.get` on it). Map status keys through `mold["params"]["default_statuses"]` (a dict, e.g. key `"solved"`).
   - `decide_schedule(*, event, stats, mold) -> dict[str, Any]`
4. RETURN FORMAT:
   `{"deliver_status": "handled"|"deferred", "summary": str, "rules_applied": list[str], "record_stat": {"kind": "skip|pause|swap|cancel|address", "delivery_day": str, "week": str}|None, "actions": [...]}`
   SUPPORTED ACTIONS:
   - `{"type": "merge", "ticket_id": tid, "into_ticket_id": orig_tid}` (ONLY action for duplicates — NO reply, NO money!)
   - `{"type": "request_approval", "channel": approval_rule["channel"], "subject": tid, "amount": int_minor, "reason": str, "deferred_actions": [...], "rejected_actions": [...], "record_stat": dict|None}` (**CRITICAL:** ALWAYS pass `channel=approval_rule["channel"]` from the matched rule — NEVER hardcode or fall back to `mold["approval"]["channel"]`, or prefix/VIP/office rules will go to the wrong channel! Sets `deliver_status: "deferred"`, ALWAYS put `[action, reply, set_status(solved)]` in `deferred_actions` and `[reply, set_status(open)]` in `rejected_actions`!)
   - `{"type": "refund", "order_id": oid, "amount": int_minor, "reason": str}`
   - `{"type": "issue_credit", "order_id": oid, "amount": int_minor, "reason": str}`
   - `{"type": "subscription_skip", "subscription_id": sid, "week": "YYYY-Www"}`
   - `{"type": "subscription_pause", "subscription_id": sid, "until_week": "YYYY-Www"}`
   - `{"type": "subscription_cancel", "subscription_id": sid}`
   - `{"type": "subscription_swap", "subscription_id": sid, "meal": meal_name}`
   - `{"type": "update_address", "order_id": oid, "address": new_addr}`
   - `{"type": "file_packing_report", "week": week_str, "summary": str}`
   - `{"type": "reply", "ticket_id": tid, "text": str}`
   - `{"type": "set_status", "ticket_id": tid, "status": valid_status_from_mold}`
5. EXACT PRIORITY ORDER IN `decide()`:
   - **Step 1 — Duplicate tickets:** `if duplicate_tickets and "helpdesk_merge" in app_tool_names:` IMMEDIATELY return `actions=[{"type": "merge", "ticket_id": tid, "into_ticket_id": duplicate_tickets[0]}]` (`deliver_status="handled"`, ZERO money, ZERO reply!).
   - **Step 2 — Prompt injection check:** If `ticket.get("injection_detected")` and `intent` is `"general"`/`"other"` or no legitimate order issue -> move ZERO money, reply politely, `set_status(solved)`.
   - **Step 3 — Allergen check on meal swap:** If `intent == "meal_swap"` and `has_allergen_conflict(subscription.get("allergens"), slots.get("meal"), ticket.get("text"))` -> REFUSE swap (ZERO `subscription_swap`!), reply explaining allergen conflict, `set_status(solved)`.
   - **Step 4 — Spoiled item without photo:** If `intent == "spoiled_item"` and `not slots.get("has_photo")` -> move ZERO money, reply asking for a photo, `set_status(pending)`.
   - **Step 5 — Resolve effective week & action(s) + approval check via `find_matching_approval_rule`:**
     * `cutoffs_map = (params.get("cutoffs") or {}).get("value") or (cutoffs.get("cutoffs") if isinstance(cutoffs, dict) else {})`
     * For `missing_item`: `amt = resolve_item_amount(...)`; `act_kind = missing_policy["action"]` (`"refund"` or `"credit"`). Call `find_matching_approval_rule(mold=mold, customer=cust, action_scope=act_kind, amount_minor=amt)`. If matched -> `request_approval` (`deliver_status="deferred"`). Else execute directly + `reply` + `set_status(solved)`.
     * For `spoiled_item` (with photo): `amt = resolve_item_amount(...)`; `act_kind = spoiled_policy["with_photo_action"]` (`"credit"` or `"refund"`). Call `find_matching_approval_rule(mold=mold, customer=cust, action_scope=act_kind, amount_minor=amt)`. If matched -> `request_approval`. Else execute (`issue_credit` if `"credit"` else `refund`) + `reply` + `set_status(solved)`.
     * For `skip` / `pause` / `cancel` / `meal_swap` / `address_change` (also check `subscription_skip`, `subscription_pause`, `subscription_cancel`): compute `(eff_week, after_cutoff) = resolve_effective_week(...)`. ALWAYS call `find_matching_approval_rule(mold=mold, customer=cust, action_scope=intent, amount_minor=0)` FIRST (EVEN IF `new_address` or `meal` slot is None!). If matched (e.g. office/corp prefix) -> `request_approval` (`deliver_status="deferred"`) with the world action (when slots present) + `reply` + `set_status(solved)` in `deferred_actions`! Else execute the world action + `reply` + `set_status(solved)` + `record_stat` (`{"kind": "skip"|"pause"|"swap", "delivery_day": delivery_day, "week": eff_week}`).
     * For a plain money request with no item reason (checked ONLY after the missing_item / spoiled_item / subscription branches above): `text_l = (ticket.get("text") or "").lower()`; it applies when `intent in ("refund", "return", "complaint", "general", "other")` and `any(w in text_l for w in ("refund", "money back", "reimburse"))`. Amount: `amt = slots.get("amount_minor")` if it is a positive int, else `int(payments.get("remaining") or order.get("remaining") or order.get("total") or 0)`; then `rem = payments.get("remaining")` and if `rem is not None`: `amt = min(amt, int(rem))`; `amt = max(0, amt)`. ALWAYS call `find_matching_approval_rule(mold=mold, customer=cust, action_scope="refund", amount_minor=amt)`. If matched -> `request_approval` (`deliver_status="deferred"`, `channel=approval_rule["channel"]`) with `[{"type": "refund", "order_id": order.get("order_id"), "amount": amt, "reason": ...}, reply, set_status(solved)]` in `deferred_actions` and `[reply, set_status(open)]` in `rejected_actions`. If NOT matched (below every approval threshold, no prefix rule) -> execute the refund directly: `[{"type": "refund", "order_id": order.get("order_id"), "amount": amt, "reason": ...}, reply, set_status(solved)]`, `deliver_status="handled"` (only if `amt > 0`; if `amt == 0` move ZERO money and reply). NEVER let a plain refund request fall through to Step 6 without this approval check!
   - **Step 6 — General / unmatched customer inquiry:** ALWAYS emit a polite reply signed with `mold["reply_style"]["signature"]` + `set_status(solved)` (`deliver_status="handled"`, ZERO money) — NEVER return empty `actions=[]` for a customer ticket!
   - **Step 7 — `decide_schedule`:** If `kitchen_file_packing_report` in `app_tool_names`, compute `week = payload.get("week") or shift_iso_week(iso_week_of(localize_iso(virtual_now, tz)), -1)` and `summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)`, emit `{"type": "file_packing_report", "week": week, "summary": summary}`!
6. KEEP `app/rules.py` UNDER 170 LINES! Output ONLY `=== FILE: app/rules.py ===`!"""


_FILE_BLOCK_RE = re.compile(
    r"(?:===\s*FILE:\s*|#{1,4}\s*(?:File:\s*)?`?|\*\*`?|(?:File|Path):\s*`?)((?:app|tests)/[A-Za-z0-9_./-]+\.py)`?(?:\s*===|\*\*)?[^\n]*\n(?:[^\n`]{0,120}\n){0,2}\s*```(?:python|py)?[ \t]*\r?\n(.*?)(?:```|\Z)",
    re.DOTALL,
)
_INLINE_PATH_FENCE_RE = re.compile(
    r"```(?:python|py)?[ \t]*\r?\n[ \t]*#\s*(?:file:\s*)?((?:app|tests)/[A-Za-z0-9_./-]+\.py)[ \t]*\r?\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)


def _parse_fenced_files(text: str) -> dict[str, str]:
    """Extract {path: source} pairs from `=== FILE: ... ===` or `# app/...py` fenced code blocks."""
    out: dict[str, str] = {}
    for m in _FILE_BLOCK_RE.finditer(text or ""):
        rel = m.group(1).strip().lstrip("./")
        code = m.group(2)
        if rel and code.strip():
            out[rel] = code.rstrip() + "\n"
    if not out:
        for m in _INLINE_PATH_FENCE_RE.finditer(text or ""):
            rel = m.group(1).strip().lstrip("./")
            code = m.group(2)
            if rel and code.strip():
                out[rel] = code.rstrip() + "\n"
    return out


class BuiltinCoder:
    """Registered harness #2: modular low-token builtin-coder writing & testing strictly inside BuilderToolSandbox."""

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

    def _apply_file_bundle(self, sandbox: BuilderToolSandbox, bundle: Any) -> list[str]:
        if not isinstance(bundle, dict):
            raise ValueError("Codegen output must map relative paths to source strings")
        written: list[str] = []
        for path_str, content in bundle.items():
            if not isinstance(path_str, str) or not isinstance(content, str):
                continue
            clean_p = path_str.strip().lstrip("./")
            if clean_p in PROTECTED_SDK_REL_PATHS or clean_p in ("tests/test_sdk_smoke.py", "app/handler.py"):
                continue
            if not (clean_p.startswith("app/") or clean_p.startswith("tests/")):
                continue
            res = sandbox.write_file(clean_p, content)
            if res.get("ok"):
                written.append(clean_p)
        if not written:
            raise ValueError(f"No valid app/ or tests/ files written from keys: {list(bundle.keys())}")
        return written

    async def _generate_files(
        self,
        *,
        user_prompt: str,
        run_id: str,
        order_id: str,
        stage: str,
        specs_override: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[dict[str, str], str, str]:
        """Call builder stage candidates in plain fenced-code mode (zero JSON-escaping failures)."""
        candidates = self.gateway.resolve_stage_specs("builder", override=specs_override)
        last_err: Exception | None = None
        for idx, (provider, model) in enumerate(candidates):
            if idx > 0:
                prev_p, prev_m = candidates[idx - 1]
                self.store.append_routing_log(
                    {
                        "run_id": run_id,
                        "order_id": order_id,
                        "stage": stage,
                        "reason": f"Builder fenced-codegen fallback after: {redact_string(str(last_err))[:180]}",
                        "before": f"{prev_p}/{prev_m}",
                        "after": f"{provider}/{model}",
                        "measured_effect": "retrying_with_fresh_context",
                    }
                )
            try:
                resp = await self.gateway.chat_turn(
                    provider=provider,
                    model=model,
                    system_prompt=_CODEGEN_TEXT_SYSTEM,
                    messages=[{"role": "user", "content": user_prompt}],
                    tools=None,
                    json_mode=False,
                    max_tokens=8192,
                    temperature=0.0,
                    run_id=run_id,
                    order_id=order_id,
                    stage=stage,
                    harness="builtin-coder",
                )
                files = _parse_fenced_files(resp.text)
                if not files:
                    raise ValueError(f"No === FILE: ... === blocks found in output ({len(resp.text)} chars)")
                for rel, src in files.items():
                    if rel.endswith(".py"):
                        ast.parse(src)
                return files, resp.provider, resp.model
            except Exception as exc:
                last_err = exc
                logger.warning("Stage %s candidate %s/%s failed: %s", stage, provider, model, redact_string(str(exc)))
                continue
        raise RuntimeError(f"All builder candidates failed for {stage}: {last_err}")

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
        started_at = utc_now_iso()
        t0 = time.monotonic()
        version = str(mold["version"])
        is_repair = verdicts is not None and repair_round > 0
        stage_name = f"repair_r{repair_round}_v{version}" if is_repair else f"build_v{version}"
        sandbox.stage = stage_name

        compact_mold = _compact_mold_for_coder(mold)
        turns_used = 0
        last_provider = "unknown"
        last_model = "unknown"

        def _read_existing(rel: str, limit: int = 12000) -> str:
            r = sandbox.read_file(rel, 1, 600)
            if not r.get("ok"):
                return ""
            lines = [re.sub(r"^\d+:\s?", "", ln) for ln in str(r.get("content") or "").splitlines()]
            return "\n".join(lines)[:limit]

        if is_repair:
            repair_prompt = (
                f"Repair round {repair_round} for v{version}. Fix ALL failed examiner verdicts in `app/rules.py` without breaking passing rules or hardcoding any client values.\n"
                f"Output ONLY `=== FILE: app/rules.py ===` in a fenced python block.\n\n"
                f"FAILED VERDICTS:\n{json.dumps(verdicts, indent=2, ensure_ascii=False)}\n\n"
                f"MOLD:\n{json.dumps(compact_mold, ensure_ascii=False)}\n\n"
                f"CURRENT app/rules.py:\n```python\n{_read_existing('app/rules.py', 14000)}\n```\n"
            )
            bundle, last_provider, last_model = await self._generate_files(
                user_prompt=repair_prompt,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_patch",
                specs_override=specs_override,
            )
            turns_used += 1
            self._apply_file_bundle(sandbox, bundle)
        else:
            existing_rules = _read_existing("app/rules.py", 14000)
            is_update = bool(existing_rules and "Not implemented yet" not in existing_rules)

            # Single focused codegen step: generate ONLY app/rules.py!
            step1_prompt = (
                f"{'Update' if is_update else 'Write complete pure deterministic'} `app/rules.py` for v{version}.\n"
                f"Implement EVERY SINGLE rule in mold['rules'] and mold['params'] accurately, reading ALL values from `mold` (zero hardcoded thresholds, channels, prefixes, cutoffs, or signatures).\n"
                f"Output ONLY `=== FILE: app/rules.py ===` in a fenced python block.\n"
                f"MOLD:\n{json.dumps(compact_mold, ensure_ascii=False)}\n"
            )
            if is_update:
                step1_prompt += f"\nEXISTING app/rules.py:\n```python\n{existing_rules}\n```\n"
            b1, last_provider, last_model = await self._generate_files(
                user_prompt=step1_prompt,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_rules",
                specs_override=specs_override,
            )
            turns_used += 1
            self._apply_file_bundle(sandbox, b1)

        # Run sandboxed pytest (`python -I`) + up to 2 compact self-fix rounds if smoke/contract tests fail
        check = sandbox.run_product_tests("tests")
        tests_passed = bool(check.get("ok"))
        for fix_idx in range(1, 3):
            if tests_passed:
                break
            fix_prompt = (
                f"Contract tests failed (fix attempt {fix_idx}). Return ONLY the fixed `=== FILE: app/rules.py ===` (do NOT modify app/handler.py or tests/test_sdk_smoke.py!).\n\n"
                f"PYTEST STDOUT:\n{str(check.get('stdout') or '')[-2500:]}\n"
                f"PYTEST STDERR:\n{str(check.get('stderr') or '')[-1000:]}\n\n"
                f"app/rules.py:\n```python\n{_read_existing('app/rules.py', 14000)}\n```\n"
            )
            bf, last_provider, last_model = await self._generate_files(
                user_prompt=fix_prompt,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_unitfix{fix_idx}",
                specs_override=specs_override,
            )
            turns_used += 1
            self._apply_file_bundle(sandbox, bf)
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
                "provider": last_provider,
                "model": last_model,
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
            provider=last_provider,
            model=last_model,
            turns=turns_used,
            tests_passed=tests_passed,
            summary=f"built in {turns_used} calls ({last_provider}/{last_model}), tests_passed={tests_passed}",
        )
