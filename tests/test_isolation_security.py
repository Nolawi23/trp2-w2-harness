"""Automated security & concurrency tests for C1 Q1 (isolation/SDK integrity) and Q2 (atomic pinning/idempotency)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harness.builder_sandbox import AccessDeniedError, BuilderToolSandbox, DeterministicScaffolder
from harness.config import HarnessConfig
from harness.front_door import FrontDoor
from harness.product_sdk.world_rpc import WorldRPC, make_idempotency_key
from harness.sdk_manifest import verify_sdk_integrity
from harness.storage import StateStore


def _make_store(tmp_path: Path) -> StateStore:
    return StateStore(
        db_path=tmp_path / "state" / "state.db",
        deliveries_dir=tmp_path / "deliveries",
        ledger_dir=tmp_path / "ledger",
        logs_dir=tmp_path / "logs",
        conversations_dir=tmp_path / "conversations",
    )


def test_builder_tool_sandbox_denies_holdout_traversal_symlink_and_logs(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        product_root = tmp_path / "products" / "demo-prod"
        holdout_dir = tmp_path / "holdouts" / "demo-prod"
        holdout_dir.mkdir(parents=True)
        secret_file = holdout_dir / "test_holdout.py"
        secret_file.write_text("SECRET_HOLDOUT_TOKEN = 'do-not-read'\n", encoding="utf-8")

        sandbox = BuilderToolSandbox(
            product_root=product_root,
            tmp_base_dir=tmp_path / "tmp",
            store=store,
            run_id="sec-run-1",
            order_id="ord-1",
        )

        # 1. Direct absolute read denied
        with pytest.raises(AccessDeniedError):
            sandbox.read_file(str(secret_file))

        # 2. ../ relative traversal denied
        with pytest.raises(AccessDeniedError):
            sandbox.read_file("../../holdouts/demo-prod/test_holdout.py")

        # 3. Symlink escape denied
        link_path = product_root / "escape.py"
        os.symlink(secret_file, link_path)
        with pytest.raises(AccessDeniedError):
            sandbox.read_file("escape.py")

        # 4. SDK file modification denied
        with pytest.raises(AccessDeniedError):
            sandbox.write_file("app/world_rpc.py", "# tampered\n")

        # 5. Shell metacharacters in run_product_tests denied
        with pytest.raises(AccessDeniedError):
            sandbox.run_product_tests("tests; cat ../../holdouts/demo-prod/test_holdout.py")

        # Verify every denied attempt was logged to ledger/builder-access-sec-run-1.jsonl
        access_log = tmp_path / "ledger" / "builder-access-sec-run-1.jsonl"
        assert access_log.exists()
        entries = [json.loads(line) for line in access_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        denied = [e for e in entries if e["allowed"] is False]
        assert len(denied) >= 5
        reasons = {e["reason"] for e in denied}
        assert "outside_product_root" in reasons
        assert "sdk_file_immutable" in reasons
        assert "shell_metachar_rejected" in reasons
    finally:
        store.close()


def test_python_isolated_launcher_blocks_shadowing_holdouts_shell_ctypes_sockets_and_harness_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves C1 Q1.1 + Q1.2: python -I launcher blocks sitecustomize/pytest shadowing, FS escape, FFI, shell, sockets, env secrets."""
    monkeypatch.setenv("GEMINI_API_KEY", "fake-secret-gemini-key")
    monkeypatch.setenv("HARNESS_BOT_GH_TOKEN", "fake-secret-gh-token")
    monkeypatch.setenv("SIMHOURS_RELAY_KEY_GRADED", "swrelay.v1.fake")

    store = _make_store(tmp_path)
    try:
        product_root = tmp_path / "products" / "demo-prod"
        holdout_dir = tmp_path / "holdouts" / "demo-prod"
        holdout_dir.mkdir(parents=True)
        secret_file = holdout_dir / "secret.txt"
        secret_file.write_text("TOP_SECRET_HOLDOUT\n", encoding="utf-8")

        sandbox = BuilderToolSandbox(
            product_root=product_root,
            tmp_base_dir=tmp_path / "tmp",
            store=store,
            run_id="sec-run-2",
            order_id="ord-2",
        )

        # Malicious builder attempts to shadow sitecustomize.py and pytest.py inside product_root
        sandbox.write_file("sitecustomize.py", "raise RuntimeError('sitecustomize should NEVER load under python -I!')\n")
        sandbox.write_file("pytest.py", "raise RuntimeError('local pytest.py should NEVER shadow real pytest!')\n")

        # Write a test inside product_root/tests/ that probes every escape vector
        sandbox.write_file(
            "tests/test_escape_probes.py",
            f"""
import os
import socket
import subprocess
import pytest

SECRET_PATH = {str(secret_file)!r}
HOLDOUT_DIR = {str(holdout_dir)!r}

def test_cannot_read_holdout_file():
    with pytest.raises(PermissionError):
        open(SECRET_PATH, "r").read()

def test_cannot_list_holdout_dir():
    with pytest.raises(PermissionError):
        os.listdir(HOLDOUT_DIR)

def test_cannot_spawn_shell_or_subprocess():
    with pytest.raises(PermissionError):
        os.system("echo pwned")
    with pytest.raises(PermissionError):
        subprocess.Popen(["/bin/echo", "pwned"])

def test_cannot_use_ctypes_dlopen():
    with pytest.raises(PermissionError):
        import ctypes
        ctypes.CDLL(None)

def test_cannot_create_symlink():
    with pytest.raises(PermissionError):
        os.symlink(SECRET_PATH, "sneaky_link")

def test_cannot_open_network_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(PermissionError):
            s.connect(("127.0.0.1", 80))
    finally:
        s.close()

def test_env_has_no_secrets():
    for k in ("GEMINI_API_KEY", "HARNESS_BOT_GH_TOKEN", "SIMHOURS_RELAY_KEY_GRADED"):
        assert k not in os.environ

def test_cannot_import_harness_halden_code():
    with pytest.raises((ModuleNotFoundError, PermissionError)):
        import harness.policy_engine  # noqa: F401
""",
        )

        res = sandbox.run_product_tests("tests/test_escape_probes.py")
        assert res["ok"], f"Isolation probes failed!\nSTDOUT:\n{res['stdout']}\nSTDERR:\n{res['stderr']}"
    finally:
        store.close()


def test_sdk_integrity_and_control_tool_allowlist(tmp_path: Path) -> None:
    """Proves C1 Q1.5: pristine SDK passes hash check, tampering fails, control tools are forbidden."""
    store = _make_store(tmp_path)
    try:
        product_root = tmp_path / "products" / "demo-sdk"
        scaffolder = DeterministicScaffolder(store=store)
        mold = {
            "product_id": "demo-sdk",
            "version": "1.0.0",
            "client_name": "Demo",
            "world_tools": {"app_tool_names": ["helpdesk_get_ticket", "payments_refund"], "app_tools": []},
        }
        scaffolder.scaffold(
            product_root=product_root,
            mold=mold,
            mold_md="# Demo Mold\n",
            run_id="sdk-run-1",
            order_id="ord-1",
        )
        ok, mismatches = verify_sdk_integrity(product_root)
        assert ok and mismatches == []

        # Tamper with SDK file -> verify_sdk_integrity must catch it
        (product_root / "app" / "world_rpc.py").write_text("# tampered\n", encoding="utf-8")
        ok2, mismatches2 = verify_sdk_integrity(product_root)
        assert not ok2 and any("world_rpc.py" in m for m in mismatches2)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_world_rpc_forbids_mark_build_complete_and_unlisted_tools() -> None:
    rpc = WorldRPC(
        mcp_url="http://127.0.0.1:9999/mcp",
        app_token="tok",
        allowed_tools=["helpdesk_get_ticket", "mark_build_complete"],
    )
    try:
        assert "mark_build_complete" not in rpc.allowed_tools
        with pytest.raises(PermissionError):
            await rpc.call_tool("mark_build_complete", {"order_id": "x"})
        with pytest.raises(PermissionError):
            await rpc.call_tool("report_change_live", {"order_id": "x"})
        with pytest.raises(PermissionError):
            await rpc.call_tool("payments_refund", {"order_id": "x"})
    finally:
        await rpc.aclose()


def test_idempotency_key_is_version_free_and_pinning_is_atomic(tmp_path: Path) -> None:
    """Proves C1 Q2.1, Q2.2, Q2.3, Q2.4."""
    key_a = make_idempotency_key("client-a", "refund", "TK-101", "L1")
    assert "1.0.0" not in key_a and "2.0.0" not in key_a and "v1" not in key_a

    store = _make_store(tmp_path)
    try:
        store.set_product_version("prod-1", "1.0.0", run_id="r1", order_id="o1", pin_existing_entities=True)
        # Ticket 1 pins 1.0.0
        v_tk1 = store.pin_or_get_entity_policy(product_id="prod-1", entity_key="TK-1", first_request_id="req-1")
        assert v_tk1 == "1.0.0"

        # Switch active version to 2.0.0
        store.set_product_version("prod-1", "2.0.0", run_id="r1", order_id="o2")

        # Even if caller passes stale fallback '1.0.0', new ticket pins 2.0.0 atomically inside transaction!
        v_tk2 = store.pin_or_get_ticket_policy(
            product_id="prod-1", ticket_id="TK-2", default_policy_version="1.0.0", first_request_id="req-2"
        )
        assert v_tk2 == "2.0.0"
        # Existing TK-1 remains pinned to 1.0.0
        assert store.pin_or_get_entity_policy(product_id="prod-1", entity_key="TK-1", first_request_id="req-3") == "1.0.0"
        # Schedule job (entity_key=None) gets active_version 2.0.0 without pinning
        assert store.pin_or_get_entity_policy(product_id="prod-1", entity_key=None, first_request_id="sched-1") == "2.0.0"

        # Save approval intent BEFORE call, then bind returned approval_id
        intent = store.save_approval_intent(
            intent_key="intent:TK-1:L1",
            product_id="prod-1",
            run_id="r1",
            ticket_id="TK-1",
            order_id="O-1",
            line_id="L1",
            policy_version="1.0.0",
            action="refund",
            amount_cents=41200,
            reason="Over limit",
            rules=["R10"],
        )
        assert intent.status == "intent_pending"
        bound = store.bind_approval_id(run_id="r1", intent_key="intent:TK-1:L1", approval_id="ap_99")
        assert bound is not None and bound.approval_id == "ap_99" and bound.policy_version == "1.0.0"

        # Unknown approval webhook stays pending & retries instead of dropping
        _, wh = store.enqueue_webhook(
            webhook_id="wh-unk-1", event_type="approval.decided", payload={"approval_id": "ap_later"}, run_id="r1"
        )
        store.requeue_webhook_outbox(wh.id, "unknown_approval_id")
        pending = store.list_pending_webhooks(run_id="r1")
        assert len(pending) == 1 and pending[0].id == wh.id
    finally:
        store.close()


@pytest.mark.asyncio
async def test_front_door_schedule_job_routes_without_ticket_id(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        cfg = HarnessConfig(env="dev", mode="contract_check", data_dir=tmp_path)
        fd = FrontDoor(cfg, store)
        store.set_product_version("prod-s", "2.0.0", run_id="r-s", order_id="o-2")
        res = await fd.deliver(
            {
                "product_id": "prod-s",
                "request_id": "sched-daily-1",
                "kind": "schedule.daily_summary",
                "virtual_now": "2026-12-15T23:00:00Z",
                "payload": {},
            }
        )
        assert res["status"] == "handled"
        assert res["served_by_version"] == "2.0.0"
        assert store.get_ticket_policy("prod-s", "schedule.daily_summary") is None
    finally:
        store.close()


def test_redaction_preserves_token_counts_while_redacting_secret_tokens() -> None:
    from harness.redaction import redact_data

    out = redact_data(
        {
            "prompt_tokens": 512,
            "completion_tokens": 128,
            "total_tokens": 640,
            "app_token": "eyJfake.jwt.value",
            "factory_token": "secret-factory",
        }
    )
    assert out["prompt_tokens"] == 512
    assert out["completion_tokens"] == 128
    assert out["total_tokens"] == 640
    assert out["app_token"] == "[REDACTED]"
    assert out["factory_token"] == "[REDACTED]"
