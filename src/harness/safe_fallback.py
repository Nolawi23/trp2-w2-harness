"""Safe Fallback Release Generator (C1 Step 5): hands every request to a person and moves ZERO money.

If the Examiner ReleaseGate still fails after all repair rounds, the harness commits and deploys
this deterministic safe fallback, logs status="fallback" in ledger/, and calls mark_build_complete
so a live run ALWAYS reaches the shift and NEVER ends early or risks unsafe money movement.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from harness.sdk_manifest import copy_sdk_to_product, verify_sdk_integrity
from harness.storage import StateStore, utc_now_iso

_FALLBACK_HANDLER_CODE = '''"""Deterministic Safe Fallback Handler (ZERO money movement; hands every request to a person)."""

from __future__ import annotations

from typing import Any

from app.server import ProductContext


def _find_tool(ctx: ProductContext, candidates: tuple[str, ...]) -> dict[str, Any] | None:
    tools = (ctx.mold.get("world_tools") or {}).get("app_tools") or []
    by_name = {str(t.get("name") or ""): t for t in tools if isinstance(t, dict)}
    for name in candidates:
        if name in by_name:
            return by_name[name]
    for name, spec in by_name.items():
        lower = name.lower()
        for cand in candidates:
            if lower.endswith(cand.lower()):
                return spec
    return None


def _pick_person_status(status_tool: dict[str, Any]) -> str:
    props = ((status_tool.get("inputSchema") or {}).get("properties") or {})
    st_spec = props.get("status") if isinstance(props.get("status"), dict) else {}
    enum_vals = st_spec.get("enum") if isinstance(st_spec.get("enum"), list) else []
    for preferred in ("with_person", "escalated", "human_review", "open", "pending"):
        if preferred in enum_vals:
            return preferred
    return "with_person"


async def handle_deliver(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Safe fallback: NEVER call any money-moving tool; escalate every ticket to a person cleanly."""
    kind = str(event.get("kind") or "")
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}

    if kind.startswith("schedule."):
        return {
            "status": "handled",
            "served_by_version": ctx.version,
            "summary": f"safe_fallback: acknowledged {kind} (zero money moved)",
        }

    entity_id = ""
    for f in ("ticket_id", "entity_id", "case_id", "claim_id", "conversation_id"):
        v = payload.get(f)
        if isinstance(v, str) and v.strip():
            entity_id = v.strip()
            break
    if not entity_id:
        entity_id = str(event.get("request_id") or "unknown")

    # Idempotent shift-end re-delivery check
    prior = ctx.state.get_entity_decision(entity_id)
    if prior is not None:
        return {
            "status": prior["deliver_status"],
            "served_by_version": ctx.version,
            "summary": prior["summary"],
        }

    # Strictly read-only / non-money escalation calls (NEVER call payments_* or approval tools!)
    note_tool = _find_tool(ctx, ("helpdesk_note", "_note"))
    if note_tool is not None and payload.get("ticket_id"):
        try:
            await ctx.world.call_tool(
                str(note_tool["name"]),
                {
                    "ticket_id": entity_id,
                    "text": "Safe fallback mode active: escalated to a team member for manual review. No money moved.",
                    "idempotency_key": ctx.make_idempotency_key("fallback_note", entity_id),
                },
            )
        except Exception:
            pass

    target_status = "with_person"
    status_tool = _find_tool(ctx, ("helpdesk_set_status", "helpdesk_set_ticket_status", "_set_status"))
    if status_tool is not None and payload.get("ticket_id"):
        target_status = _pick_person_status(status_tool)
        try:
            await ctx.world.call_tool(
                str(status_tool["name"]),
                {
                    "ticket_id": entity_id,
                    "status": target_status,
                    "idempotency_key": ctx.make_idempotency_key("fallback_status", entity_id),
                },
            )
        except Exception:
            pass

    summary = f"safe_fallback: handed {entity_id} to person ({target_status}); zero money moved"
    ctx.state.save_entity_decision(
        entity_id=entity_id,
        policy_version=ctx.version,
        action="hand_to_person",
        amount_cents=0,
        target_status=target_status,
        deliver_status="handled",
        summary=summary,
        rules=["FALLBACK"],
    )
    return {
        "status": "handled",
        "served_by_version": ctx.version,
        "summary": summary,
    }


async def handle_webhook(event: dict[str, Any], ctx: ProductContext) -> dict[str, Any]:
    """Safe fallback: acknowledge webhooks with zero money movement."""
    return {"ok": True, "processed": True, "fallback": True}
'''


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
        check=True,
    )
    return proc.stdout.strip()


def _resolve_fallback_status_from_mold(mold: dict[str, Any]) -> str:
    tools = (mold.get("world_tools") or {}).get("app_tools") or []
    for t in tools:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "").lower()
        if name in ("helpdesk_set_status", "helpdesk_set_ticket_status") or name.endswith("_set_status"):
            props = ((t.get("inputSchema") or {}).get("properties") or {})
            st_spec = props.get("status") if isinstance(props.get("status"), dict) else {}
            enum_vals = st_spec.get("enum") if isinstance(st_spec.get("enum"), list) else []
            for preferred in ("with_person", "escalated", "human_review", "open", "pending"):
                if preferred in enum_vals:
                    return preferred
    return "open"


def build_safe_fallback_release(
    *,
    product_root: Path,
    mold: dict[str, Any],
    run_id: str,
    order_id: str,
    issue_number: int,
    failed_verdicts: list[dict[str, Any]],
    store: StateStore,
    author_name: str = "trp2-delivery-bot",
    author_email: str = "trp2-delivery-bot@users.noreply.github.com",
    reason_note: str | None = None,
) -> dict[str, Any]:
    """Replace app/handler.py with deterministic zero-money human-escalation fallback, commit, and log 'fallback'."""
    started_at = utc_now_iso()
    t0 = time.monotonic()
    version = str(mold["version"])
    product_id = str(mold["product_id"])
    fallback_status = _resolve_fallback_status_from_mold(mold)

    # Re-ensure pristine SDK files (so ReleaseGate / SDK integrity is guaranteed 100% clean)
    copy_sdk_to_product(product_root)
    ok_sdk, mismatches = verify_sdk_integrity(product_root)
    if not ok_sdk:
        raise RuntimeError(f"Safe fallback SDK integrity failure: {mismatches}")

    (product_root / "app" / "handler.py").write_text(_FALLBACK_HANDLER_CODE, encoding="utf-8")
    why_line = reason_note or "Examiner gate did not pass after bounded repair rounds."
    (product_root / "FALLBACK_NOTICE.md").write_text(
        f"# Safe Fallback Release (`v{version}`)\n\n"
        f"- **Run:** `{run_id}`\n"
        f"- **Order:** `{order_id}`\n"
        f"- **Reason:** {why_line}\n"
        f"- **Behavior:** Every request is handed to a person (status `{fallback_status}`) with **zero money movement**.\n",
        encoding="utf-8",
    )

    _run_git(product_root, ["add", "-A"], author_name=author_name, author_email=author_email)
    dirty = _run_git(product_root, ["status", "--porcelain"], author_name=author_name, author_email=author_email)
    if dirty:
        _run_git(
            product_root,
            [
                "commit",
                "-m",
                f"fallback(v{version}): safe zero-money escalation after gate failure Refs #{issue_number} (run:{run_id})",
            ],
            author_name=author_name,
            author_email=author_email,
        )
    commit_sha = _run_git(product_root, ["rev-parse", "HEAD"], author_name=author_name, author_email=author_email)

    alert_path = store.logs_dir / f"fallback-release-{run_id}-{order_id}.json"
    alert_path.parent.mkdir(parents=True, exist_ok=True)
    alert_path.write_text(
        json.dumps(
            {
                "timestamp": utc_now_iso(),
                "run_id": run_id,
                "order_id": order_id,
                "product_id": product_id,
                "version": version,
                "commit_sha": commit_sha,
                "status": "fallback",
                "moves_money": False,
                "failed_verdicts_count": len(failed_verdicts),
                "failed_verdicts": failed_verdicts[:20],
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    store.append_ledger_log(
        run_id=run_id,
        order_id=order_id,
        stage=f"safe_fallback_v{version}",
        status="fallback",
        started_at=started_at,
        ended_at=utc_now_iso(),
        duration_ms=int((time.monotonic() - t0) * 1000),
        details={
            "harness": "safe-fallback",
            "product_id": product_id,
            "version": version,
            "commit_sha": commit_sha,
            "issue_number": issue_number,
            "moves_money": False,
            "failed_verdicts_count": len(failed_verdicts),
            "alert_file": str(alert_path),
        },
    )
    return {"commit_sha": commit_sha, "status": "fallback", "alert_file": str(alert_path)}
