"""Practice Probe Stage (C1 Step 4): call ONLY read-only service tools on the PRACTICE copy via factory_token.

Captures exact wire response JSON shapes from the scenario's practice copy and passes them into
the Mold (`mold["practice_samples"]`) so the builder never guesses nested response schemas.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from harness.redaction import redact_data, redact_string
from harness.storage import StateStore, utc_now_iso
from harness.world_adapter import unwrap_world_response
from harness.world_client import DiscoveredWorldTools, WorldMCPClient

logger = logging.getLogger(__name__)

# Control tools are NEVER probed as service tools
_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "mark_build_complete",
        "report_change_live",
        "ask_person",
        "practice_reset",
        "view",
        "world_view",
        "world_brief",
        "policy_list",
        "policy_read",
    }
)

# Mutating tokens that ALWAYS disqualify a tool from read-only Practice Probe
_MUTATING_NAME_TOKENS: tuple[str, ...] = (
    "refund",
    "credit",
    "exchange",
    "replacement",
    "replace",
    "label",
    "reply",
    "note",
    "set_",
    "_set",
    "update",
    "delete",
    "remove",
    "create",
    "post",
    "send",
    "request_",
    "approve",
    "reject",
    "merge",
    "cancel",
    "issue",
    "pay_",
    "charge",
    "transfer",
    "close",
    "assign",
    "escalate",
    "write",
    "mutate",
    "submit",
    "report_",
    "mark_",
)

# Read-only tokens that positively identify a safe read tool
_READ_ONLY_NAME_TOKENS: tuple[str, ...] = (
    "get_",
    "_get",
    "list_",
    "_list",
    "find_",
    "_find",
    "search",
    "read_",
    "_read",
    "lookup",
    "fetch",
    "customer_returns",
    "history",
    "inventory",
    "catalog",
    "stock",
    "check_",
)


def is_read_only_service_tool(tool_schema: dict[str, Any]) -> bool:
    """Strictly classify whether a discovered service tool is read-only and safe to probe on practice copy."""
    name = str(tool_schema.get("name") or "").strip()
    if not name or name in _CONTROL_TOOLS:
        return False
    lower = name.lower()

    # Any tool accepting an idempotency_key is a mutating tool by Factory Contract v1!
    input_schema = tool_schema.get("inputSchema") or {}
    props = input_schema.get("properties") if isinstance(input_schema.get("properties"), dict) else {}
    if "idempotency_key" in props:
        return False

    if any(tok in lower for tok in _MUTATING_NAME_TOKENS):
        return False

    return any(tok in lower for tok in _READ_ONLY_NAME_TOKENS)


def _harvest_sample_ids(obj: Any, bucket: dict[str, list[str]], *, depth: int = 0) -> None:
    """Recursively collect sample entity IDs (ticket_id, order_id, customer, email, etc.) from view/probe payloads."""
    if depth > 6:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str) and v.strip():
                val = v.strip()
                if kl in ("ticket_id", "id") and re.match(r"^[A-Za-z]{1,6}[-_][A-Za-z0-9]+$", val):
                    if kl == "ticket_id" or val.upper().startswith(("TK", "TKT", "TCK", "PR")):
                        bucket.setdefault("ticket_id", []).append(val)
                    elif val.upper().startswith(("HO", "ORD", "LP", "O-")):
                        bucket.setdefault("order_id", []).append(val)
                elif kl == "order_id":
                    bucket.setdefault("order_id", []).append(val)
                elif kl in ("customer", "customer_id"):
                    bucket.setdefault("customer", []).append(val)
                elif kl == "email" and "@" in val:
                    bucket.setdefault("email", []).append(val)
                elif kl in ("sku", "item_id", "product_id", "line_id", "approval_id", "account_id", "subscription_id"):
                    bucket.setdefault(kl, []).append(val)
            else:
                _harvest_sample_ids(v, bucket, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj[:20]:
            _harvest_sample_ids(item, bucket, depth=depth + 1)


def _dedupe_bucket(bucket: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, vals in bucket.items():
        seen: list[str] = []
        for v in vals:
            if v not in seen:
                seen.append(v)
        if seen:
            out[k] = seen[:5]
    return out


def _build_probe_args(tool_schema: dict[str, Any], id_bucket: dict[str, list[str]]) -> dict[str, Any] | None:
    """Construct safe arguments for a read-only tool using harvested practice IDs; returns None if required ID missing."""
    schema = tool_schema.get("inputSchema") or {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [str(r) for r in (schema.get("required") or [])]

    args: dict[str, Any] = {}
    for field_name in required:
        fl = field_name.lower()
        prop_spec = props.get(field_name) if isinstance(props.get(field_name), dict) else {}
        ptype = prop_spec.get("type")
        if fl in id_bucket and id_bucket[fl]:
            args[field_name] = id_bucket[fl][0]
        elif fl in ("customer", "customer_id") and id_bucket.get("customer"):
            args[field_name] = id_bucket["customer"][0]
        elif fl == "id" and id_bucket.get("order_id") and "order" in str(tool_schema.get("name", "")).lower():
            args[field_name] = id_bucket["order_id"][0]
        elif fl == "id" and id_bucket.get("ticket_id") and "ticket" in str(tool_schema.get("name", "")).lower():
            args[field_name] = id_bucket["ticket_id"][0]
        elif fl in ("days", "limit", "count") or ptype == "integer":
            minimum = int(prop_spec.get("minimum", 1))
            args[field_name] = max(minimum, 90 if "day" in fl else 10)
        elif fl in ("query", "q", "search", "keyword"):
            min_len = int(prop_spec.get("minLength", 0) or 0)
            args[field_name] = "a" if min_len >= 1 else ""
        elif fl == "email" and id_bucket.get("email"):
            args[field_name] = id_bucket["email"][0]
        elif prop_spec.get("enum"):
            args[field_name] = prop_spec["enum"][0]
        else:
            return None

    # For optional search/list tools with no required params, pass a helpful small filter if needed
    if not required:
        if "email" in props and id_bucket.get("email"):
            args["email"] = id_bucket["email"][0]
        elif "customer" in props and id_bucket.get("customer"):
            args["customer"] = id_bucket["customer"][0]
        elif "limit" in props:
            args["limit"] = 5
    return args


def _truncate_sample(value: Any, *, max_items: int = 4, max_str: int = 400, depth: int = 0) -> Any:
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 20:
                out["_truncated_keys"] = len(value) - 20
                break
            out[str(k)] = _truncate_sample(v, max_items=max_items, max_str=max_str, depth=depth + 1)
        return out
    if isinstance(value, list):
        trimmed = [_truncate_sample(x, max_items=max_items, max_str=max_str, depth=depth + 1) for x in value[:max_items]]
        return trimmed
    if isinstance(value, str) and len(value) > max_str:
        return value[:max_str] + "..."
    return value


async def run_practice_probe(
    *,
    world_client: WorldMCPClient,
    discovered: DiscoveredWorldTools,
    view_summary: dict[str, Any] | None,
    store: StateStore | None,
    run_id: str,
    order_id: str,
    seed_ids: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Probe every read-only service tool on the PRACTICE copy (factory_token ONLY!) and return real response samples."""
    started_at = utc_now_iso()
    t0 = time.monotonic()

    factory_names = set(discovered.factory_tool_names)
    app_names = set(discovered.app_tool_names)
    # Only probe tools that exist on BOTH app_tools (service tools) AND factory_tools (practice copy)
    candidate_schemas = [
        t
        for t in discovered.app_tools
        if str(t.get("name") or "") in factory_names
        and str(t.get("name") or "") in app_names
        and is_read_only_service_tool(t)
    ]

    id_bucket: dict[str, list[str]] = {}
    if seed_ids:
        for k, vals in seed_ids.items():
            id_bucket.setdefault(k, []).extend(vals)
    if view_summary:
        _harvest_sample_ids(view_summary, id_bucket)
    id_bucket = _dedupe_bucket(id_bucket)

    samples: dict[str, dict[str, Any]] = {}
    probed_tools: list[str] = []

    # Sort: 0-required tools (list/search/find) FIRST so they can populate IDs for get_* tools in Pass 2!
    def _sort_key(t: dict[str, Any]) -> tuple[int, str]:
        req = (t.get("inputSchema") or {}).get("required") or []
        return (len(req), str(t.get("name") or ""))

    ordered_tools = sorted(candidate_schemas, key=_sort_key)

    # Two passes: Pass 1 runs list/search + already-known IDs; Pass 2 runs remaining get_* using newly harvested IDs!
    for _pass in range(2):
        progress = False
        for t in ordered_tools:
            name = str(t.get("name") or "")
            if name in samples and samples[name].get("ok"):
                continue
            args = _build_probe_args(t, id_bucket)
            if args is None:
                continue
            # For search tools requiring a non-empty query, try a few generic 1-char queries if first yields no IDs
            schema_props = ((t.get("inputSchema") or {}).get("properties") or {})
            query_key = next((k for k in ("query", "q", "search", "keyword") if k in args and k in schema_props), None)
            attempts: list[dict[str, Any]] = [args]
            if query_key and args.get(query_key) == "a":
                attempts = [{**args, query_key: qv} for qv in ("1", "a", "0", "o")]

            for try_args in attempts:
                try:
                    # CRITICAL: ALWAYS call via factory_token (practice copy ONLY, NEVER app_token!)
                    raw = await world_client.call_exact_factory_tool(name, try_args)
                    unwrapped = unwrap_world_response(name, raw)
                    before_keys = sum(len(v) for v in id_bucket.values())
                    _harvest_sample_ids(unwrapped, id_bucket)
                    id_bucket = _dedupe_bucket(id_bucket)
                    after_keys = sum(len(v) for v in id_bucket.values())
                    samples[name] = {
                        "ok": True,
                        "arguments": redact_data(try_args),
                        "response_sample": _truncate_sample(redact_data(unwrapped)),
                    }
                    if name not in probed_tools:
                        probed_tools.append(name)
                    progress = True
                    if after_keys > before_keys or not query_key:
                        break
                except Exception as exc:
                    samples[name] = {
                        "ok": False,
                        "arguments": redact_data(try_args),
                        "error": redact_string(str(exc))[:200],
                    }
        if not progress:
            break

    # Reset practice copy cleanly after probing (if available)
    if discovered.resolve_factory_tool("practice_reset"):
        try:
            await world_client.call_practice_reset()
        except Exception as exc:
            logger.warning("practice_reset after practice_probe failed (non-fatal): %s", exc)

    ok_samples = {k: v for k, v in samples.items() if v.get("ok")}
    result_payload = {
        "run_id": run_id,
        "order_id": order_id,
        "read_only_tools_checked": [str(t.get("name")) for t in ordered_tools],
        "harvested_id_keys": sorted(id_bucket.keys()),
        "samples": samples,
    }
    if store is not None:
        try:
            out_path = store.logs_dir / f"practice-samples-{run_id}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass
        store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage="practice_probe",
            status="ok",
            started_at=started_at,
            ended_at=utc_now_iso(),
            duration_ms=int((time.monotonic() - t0) * 1000),
            details={
                "read_only_tools_found": [str(t.get("name")) for t in ordered_tools],
                "probed_ok": sorted(ok_samples.keys()),
                "probed_failed": sorted(k for k in samples if k not in ok_samples),
                "harvested_id_keys": sorted(id_bucket.keys()),
            },
        )
    return result_payload
