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
                "    ctx.days_between(start_date_or_iso, virtual_now_iso) -> int | None  # SYNC, tz-safe!\n"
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
        "money_unit": mold.get("money_unit"),
        "timezone": mold.get("timezone"),
        "pin_existing_entities": mold.get("pin_existing_entities", True),
        "side_effect_order": mold.get("side_effect_order"),
        "approval": mold.get("approval"),
        "reply_style": mold.get("reply_style"),
        "rules": mold.get("rules"),
        "defaults": mold.get("defaults"),
        "change_diff": mold.get("change_diff"),
        "world_tools": {
            "app_tool_names": [t["name"] for t in tools if t.get("name")],
            "app_tools": tools,
        },
    }
    if mold.get("practice_samples"):
        out["practice_samples"] = mold["practice_samples"]
    return out


_CODEGEN_TEXT_SYSTEM = """You are `builtin-coder`, a senior Python software engineer writing deterministic production code for an isolated product workspace.

OUTPUT FORMAT (STRICT — NO JSON WRAPPING!):
Output each file as a fenced block prefixed by an exact header line:
=== FILE: app/policy_engine.py ===
```python
# complete python source
```
=== FILE: app/extractor.py ===
```python
# complete python source
```
NEVER wrap Python files inside JSON strings. Only output files under `app/` or `tests/`.

EXACT RUNTIME CONTRACT (MUST FOLLOW 100%):
1. NEVER modify SDK files (`app/server.py`, `app/world_rpc.py`, `app/state_client.py`, `app/prompt_guard.py`, `app/__init__.py`).
2. STRICT TWO-PHASE ARCHITECTURE (SAFETY-CRITICAL — ZERO UNSAFE MONEY MOVES):
   - `app/policy_engine.py` MUST be 100% PURE Python (ZERO `ctx.world.call_tool` calls!). It takes extracted ticket/order/history data + `mold` + `virtual_now`, evaluates EVERY SINGLE rule in `mold["rules"]` in priority order (including all fees, deductions, bonuses, caps, and thresholds), and returns a pure decision dict (action, net amount_cents after all deductions/caps, line_id(s), requires_approval, rules, reason).
   - `app/handler.py` ONLY orchestrates I/O: (a) read world data -> (b) call pure `policy_engine` -> (c) if escalation or identification needed, handle with ZERO money calls -> (d) if `requires_approval` (above threshold), save approval intent + request approval + return `deferred` with ZERO money calls -> (e) ONLY execute money tools if NO escalation AND NO approval is needed (or inside `handle_webhook` AFTER `approval.decided` = approved!). NEVER call a refund/credit tool inside a loop before checking the approval threshold!
   - IMPLEMENT EVERY SINGLE RULE in `mold["rules"]` completely and deterministically! NEVER write generic placeholders or skip rules (especially fee deductions, caps, and escalations). NEVER silently swallow exceptions with `except Exception: pass` around parsing!
3. `handle_deliver(event, ctx)` receives:
   `event = {"product_id": str, "request_id": str, "kind": str, "virtual_now": ISO str, "policy_version": str, "payload": dict}`
   - `event["kind"]` is the domain event type (e.g. `"ticket.created"`, `"schedule.packing_report"`, `"schedule.daily_summary"` — NEVER literally `"deliver"`!).
   - If `kind.startswith("schedule.")`: check if `mold["rules"]` or `world_tools` defines a matching scheduled-job tool (for example, `kitchen_file_packing_report` for `schedule.packing_report` using `payload.get("week")` and idempotency key `ctx.make_idempotency_key("schedule", kind, str(payload.get("week") or event["request_id"]))`). Execute it idempotently if applicable and return `{"status": "handled", "served_by_version": ctx.version, "summary": ...}`!
   - Otherwise, read fields from `payload = event.get("payload") or {}` (e.g. `payload.get("ticket_id")`, `payload.get("order_id")`) and time from `event["virtual_now"]` (NO `ctx.virtual_now`!).
   - STRICT `deliver_status` SEMANTICS: return `"handled"` for ALL completed tickets — INCLUDING declines, allergen blocks, escalations, missing-info/photo requests, and merges! Return `"deferred"` ONLY when waiting on an async `teamchat_request_approval` webhook! NEVER return `"rejected"` for business-rule declines/escalations!
   - STRICT STATUS ENUM COMPLIANCE: inspect `helpdesk_set_status` / `helpdesk_set_ticket_status` `props.status.enum` in `mold["world_tools"]["app_tools"]` and ONLY pass status strings that exist in that exact enum (e.g. if enum is `["open", "pending", "solved", "closed"]`, use `"pending"` when waiting on customer info/photo, `"open"` when escalating/deferring to a person, `"solved"` when resolved, NEVER `"with_person"` or `"waiting_on_customer"`!).
   - Read live Mold settings from `ctx.mold` (`ctx.mold["world_tools"]["app_tool_names"]`, `ctx.mold["approval"]`, `ctx.mold["reply_style"]`, etc. — note `app_tools` lives under `ctx.mold["world_tools"]`, NOT top-level `ctx.mold["app_tools"]`!).
4. `handle_webhook(event, ctx)` receives:
   `event = {"outbox_id": int, "webhook_id": str, "event_type": str, "payload": {"type": str, "data": dict}}`
5. ALL `ctx.state.*` methods are SYNCHRONOUS (NEVER `await` them!):
   - `ctx.state.get_entity_decision(entity_id) -> dict | None`
   - `ctx.state.save_entity_decision(entity_id=..., policy_version=..., action=..., amount_cents=..., target_status=..., deliver_status=..., summary=..., rules=[...])`
   - `ctx.state.save_approval_intent(intent_key=..., ticket_id=..., order_id=..., line_id=..., policy_version=..., action=..., amount_cents=..., reason=..., rules=[...])`
   - `ctx.state.bind_approval_id(intent_key=..., approval_id=...)`
   - `ctx.state.get_pending_approval(approval_id) -> dict | None`
   - `ctx.state.find_pending_approval_by_subject(subject) -> dict | None`
   - `ctx.state.mark_approval_decided(approval_id, status)`
6. `ctx.strip_prompt_injection(raw_text)` RETURNS A 3-TUPLE:
   `clean_text, injection_detected, injection_note = ctx.strip_prompt_injection(raw_text)`
   ALWAYS unpack all 3 elements — NEVER treat its return value as a `str`!
   AND for calendar-day differences, ALWAYS use `ctx.days_between(start_date_or_iso, event["virtual_now"])` (SYNC, returns `int | None`, timezone-aware using `ctx.mold["timezone"]`, day 0 = delivery day)! NEVER subtract a naive `YYYY-MM-DD` `datetime` from an aware `...Z` `datetime` (that raises `TypeError`!).
7. ONLY `await ctx.world.call_tool(tool_name, args_dict)` is ASYNC!
   - Use ONLY exact tool names & parameter names listed in `mold["world_tools"]["app_tools"]` (NEVER invent names like `slack_request_approval`!).
   - Fetch ALL relevant read-only records when those tools exist in `world_tools`: e.g. `helpdesk_get_ticket`, `orders_get` (or `payments_get_order`), `payments_get` (for paid/refunded/credited/remaining), `orders_get_subscription` (if subscription_id exists), and `kitchen_get_cutoffs` (if cutoffs apply).
   - Handle BOTH order-level `total`/`paid`/`remaining` AND `lines` dict/list (`{"L1": {...}, "SHIP": {...}}` or `[{...}]`) so money arithmetic works whether `orders_get` returns line items OR order-level totals!
   - READ `mold["practice_samples"]` CAREFULLY and match its EXACT JSON field names.
   - Defensively unwrap optional wrappers:
     * ticket text: `raw_text = tk.get("text") or (tk.get("ticket") or {}).get("text") or ""`
     * ticket meta: `tk_meta = tk.get("ticket") if isinstance(tk.get("ticket"), dict) else tk`
     * order object: `order = od.get("order") if isinstance(od.get("order"), dict) else od`
   - NEVER wrap mutating world calls (`payments_refund`, `payments_issue_credit`, `teamchat_request_approval`, `helpdesk_reply`, `helpdesk_set_status`, `subscription_*`, `orders_update_address`, `kitchen_file_packing_report`) in bare `except Exception: pass`! Let unexpected tool errors surface (except known domain errors you explicitly handle, like `ticket_merged` or `out_of_stock` or `exceeds_remaining`).
   - NEVER call any `*_get_*` tool with an empty/None ID! If `order_id` is empty/None on the event payload, check `tk_meta.get("order_id")`, parse any order ID from `clean_text`, or call a `*_find_*` / `orders_search` lookup tool with customer/email if available.
   - Use `ctx.make_idempotency_key(op, entity_id, sub_id=None)` for ALL mutating calls (NEVER include `request_id` or `ctx.version`).
8. EXACT ARITHMETIC & SAFETY:
   - Use `Decimal` (`ROUND_HALF_UP`) or exact integer cents (`money_unit`), NEVER floats for money.
   - ALWAYS compute elapsed days from `event["virtual_now"]` via `ctx.days_between(...)` (or compare `.date()` objects in the Mold timezone; day of delivery = day 0).
   - Read approval channel safely as `channel = str((ctx.mold.get("approval") or {}).get("channel") or "").lstrip("#")` (NEVER call `.lstrip()` on the `approval` dict!).
   - Before calling approval tool: call `ctx.state.save_approval_intent(...)`, call the exact approval tool from `world_tools` with exact required args (e.g., `channel`, `subject`, `amount`, `reason`, `idempotency_key`), call `ctx.state.bind_approval_id(...)`, post internal note if tool exists, save entity decision with `deliver_status="deferred"`, and return `{"status": "deferred", "served_by_version": ctx.version, "summary": ...}` (do NOT mark ticket `solved` or `with_person` yet!).
   - On `handle_deliver` re-send (existing `ctx.state.get_entity_decision(entity_id)`): immediately return `{"status": prior["deliver_status"], "served_by_version": ctx.version, "summary": prior["summary"]}` with ZERO world tool calls!
   - On `handle_webhook` `approval.decided`: look up pending approval by `approval_id` (or `subject`); if None return `{"ok": False, "retry": True}`; if already decided (`status not in ("pending", "intent_pending")`) return `{"ok": True, "duplicate": True}`; if approved execute deferred money/label/reply/status calls idempotently, call `ctx.state.mark_approval_decided(ap_id, "approved")`, update `save_entity_decision` with `deliver_status="handled"`."""


_FILE_BLOCK_RE = re.compile(
    r"(?:===\s*FILE:\s*|#{1,4}\s*(?:File:\s*)?`?|\*\*`?|(?:File|Path):\s*`?)((?:app|tests)/[A-Za-z0-9_./-]+\.py)`?(?:\s*===|\*\*)?[^\n]*\n(?:[^\n`]{0,120}\n){0,2}\s*```(?:python|py)?[ \t]*\r?\n(.*?)```",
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
            if clean_p in PROTECTED_SDK_REL_PATHS or clean_p == "tests/test_sdk_smoke.py":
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
                    max_tokens=12000,
                    temperature=0.0,
                    run_id=run_id,
                    order_id=order_id,
                    stage=stage,
                    harness="builtin-coder",
                )
                files = _parse_fenced_files(resp.text)
                if not files:
                    raise ValueError(f"No === FILE: ... === blocks found in output ({len(resp.text)} chars)")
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
                f"Repair round {repair_round} for v{version}. Fix ALL failed examiner verdicts without breaking passing rules.\n"
                f"Output ONLY the modified file(s) using `=== FILE: <path> ===` fenced python blocks.\n\n"
                f"FAILED VERDICTS:\n{json.dumps(verdicts, indent=2, ensure_ascii=False)}\n\n"
                f"MOLD RULES, TOOLS & PRACTICE SAMPLES:\n{json.dumps({'version': compact_mold['version'], 'rules': compact_mold['rules'], 'approval': compact_mold['approval'], 'reply_style': compact_mold['reply_style'], 'change_diff': compact_mold['change_diff'], 'world_tools': compact_mold['world_tools'], 'practice_samples': compact_mold.get('practice_samples')}, ensure_ascii=False)}\n\n"
                f"CURRENT app/extractor.py:\n```python\n{_read_existing('app/extractor.py', 8000)}\n```\n\n"
                f"CURRENT app/policy_engine.py:\n```python\n{_read_existing('app/policy_engine.py', 12000)}\n```\n\n"
                f"CURRENT app/handler.py:\n```python\n{_read_existing('app/handler.py', 12000)}\n```\n"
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
            existing_pe = _read_existing("app/policy_engine.py", 9000)
            existing_ex = _read_existing("app/extractor.py", 5000)
            existing_hn = _read_existing("app/handler.py", 9000)
            is_update = bool(existing_pe and existing_hn and "Not implemented yet" not in existing_hn)

            # Step 1: Generate/update app/policy_engine.py & app/extractor.py
            step1_prompt = (
                f"{'Update' if is_update else 'Write complete deterministic'} `app/policy_engine.py` and `app/extractor.py` for v{version}.\n"
                f"Implement EVERY SINGLE rule in mold['rules'] accurately.\n"
                f"MOLD:\n{json.dumps(compact_mold, ensure_ascii=False)}\n"
            )
            if is_update:
                step1_prompt += (
                    f"\nEXISTING app/policy_engine.py:\n```python\n{existing_pe}\n```\n"
                    f"\nEXISTING app/extractor.py:\n```python\n{existing_ex}\n```\n"
                )
            b1, last_provider, last_model = await self._generate_files(
                user_prompt=step1_prompt,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_core",
                specs_override=specs_override,
            )
            turns_used += 1
            self._apply_file_bundle(sandbox, b1)

            # Step 2: Generate/update app/handler.py & tests/test_product_unit.py
            step2_mold = {
                "product_id": compact_mold["product_id"],
                "version": compact_mold["version"],
                "approval": compact_mold["approval"],
                "reply_style": compact_mold["reply_style"],
                "side_effect_order": compact_mold["side_effect_order"],
                "rules": compact_mold["rules"],
                "world_tools": compact_mold["world_tools"],
                "practice_samples": compact_mold.get("practice_samples"),
                "change_diff": compact_mold.get("change_diff"),
            }
            step2_prompt = (
                f"Write complete `app/handler.py` (calling `app/policy_engine.py` & `app/extractor.py`, handling ALL deliver kinds including `ticket.created` and `schedule.*`, and `approval.decided` webhooks) "
                f"and `tests/test_product_unit.py` (testing policy math + async `handle_deliver` & `handle_webhook`) for v{version}.\n\n"
                f"MOLD SUMMARY:\n{json.dumps(step2_mold, ensure_ascii=False)}\n\n"
                f"app/policy_engine.py:\n```python\n{_read_existing('app/policy_engine.py', 12000)}\n```\n\n"
                f"app/extractor.py:\n```python\n{_read_existing('app/extractor.py', 8000)}\n```\n"
            )
            if is_update:
                step2_prompt += f"\nEXISTING app/handler.py:\n```python\n{existing_hn}\n```\n"
            b2, last_provider, last_model = await self._generate_files(
                user_prompt=step2_prompt,
                run_id=run_id,
                order_id=order_id,
                stage=f"{stage_name}_handler",
                specs_override=specs_override,
            )
            turns_used += 1
            self._apply_file_bundle(sandbox, b2)

        # Step 3: Run sandboxed pytest (`python -I`) + up to 2 compact self-fix rounds if unit tests fail
        check = sandbox.run_product_tests("tests")
        tests_passed = bool(check.get("ok"))
        for fix_idx in range(1, 3):
            if tests_passed:
                break
            fix_prompt = (
                f"Unit tests failed (fix attempt {fix_idx}). Return ONLY the fixed file(s) with `=== FILE: <path> ===` (do NOT weaken tests/test_sdk_smoke.py!).\n\n"
                f"PYTEST STDOUT:\n{str(check.get('stdout') or '')[-2500:]}\n"
                f"PYTEST STDERR:\n{str(check.get('stderr') or '')[-1000:]}\n\n"
                f"app/extractor.py:\n```python\n{_read_existing('app/extractor.py', 5000)}\n```\n\n"
                f"app/policy_engine.py:\n```python\n{_read_existing('app/policy_engine.py', 8000)}\n```\n\n"
                f"app/handler.py:\n```python\n{_read_existing('app/handler.py', 8000)}\n```\n\n"
                f"tests/test_product_unit.py:\n```python\n{_read_existing('tests/test_product_unit.py', 4500)}\n```\n"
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
