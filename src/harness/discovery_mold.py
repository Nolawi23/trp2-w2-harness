"""Generic World Discovery (live or offline replay) and Structured Mold Synthesis."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.llm_gateway import LLMGateway
from harness.redaction import redact_data
from harness.storage import StateStore, utc_now_iso
from harness.world_adapter import unwrap_world_response
from harness.world_client import DiscoveredWorldTools, WorldMCPClient

logger = logging.getLogger(__name__)

MAX_DISCOVERY_QUESTIONS = 60

_MOLD_SYSTEM_PROMPT = """You are a senior software specification architect building a versioned Product Mold from client discovery evidence.

RULES:
1. Base EVERY rule strictly on the provided client request, policy documents, persona Q&A transcripts, and discovered world MCP tool schemas.
2. Separate CONFIRMED FACTS (citing exact source: e.g. "policy:returns", "persona:tomas:Q3", "request_text") from DEFAULTS (anything ambiguous or unanswered, with explicit assumption, reason, and risk_if_wrong).
3. Never invent tool names or field names not present in `world_tools.app_tools`.
4. Enumerate EVERY SINGLE distinct rule/clause from `policy_docs` and `qa_transcript` as its OWN separate object inside `rules[]` (NEVER collapse or skip policy rules!). Capture exact arithmetic formulas, money units (e.g., integer cents vs decimal dollars), rounding, timezone/day-0 rules, inclusive vs exclusive thresholds (e.g., > 250 vs >= 250), approval channels (exact format without # if stated), escalation triggers, duplicate/idempotency rules, reply format/signature, and `pin_existing_entities` / `side_effect_order`.
5. Output ONLY a valid JSON object matching the exact schema requested. No markdown fences or prose."""

_GAP_PLANNER_PROMPT = """You are planning targeted SINGLE-TOPIC follow-up discovery questions for simulated client personas.
Each persona answers best when asked ONE short, focused topic per question (<= 220 chars, never combine multiple rules).
Given the brief, policy documents, personas, already-asked Q&As, and discovered world tools, return ONLY JSON:
{"questions": [{"persona_id": "...", "topic": "...", "question": "..."}]}
Focus on gaps not yet answered: money units, exact boundary behavior (e.g., exact threshold inclusive vs exclusive), approval rejection behavior, shipping/fee deductions, caps/prior refunds, escalation triggers, idempotency, webhook duplicates, follow-up customer replies, and reply style/signature. Return at most 18 questions; omit topics already clearly answered."""


@dataclass
class DiscoveryBundle:
    """Raw discovery evidence gathered from live world MCP or offline replay files."""

    run_id: str
    order_id: str
    client_name: str
    request_text: str
    virtual_now: str
    world_tools: dict[str, Any]
    view_summary: dict[str, Any] = field(default_factory=dict)
    policy_docs: list[dict[str, Any]] = field(default_factory=list)
    qa: list[dict[str, Any]] = field(default_factory=list)
    practice_samples: dict[str, Any] = field(default_factory=dict)


def load_offline_discovery_bundle(
    *,
    run_id: str,
    order_id: str,
    client_name: str,
    request_text: str,
    virtual_now: str,
    conversations_jsonl: Path,
    world_tools_json: Path,
) -> DiscoveryBundle:
    """Build a DiscoveryBundle purely from saved conversations/*.jsonl and world-tools-*.json (offline rehearsal)."""
    wt_raw = json.loads(world_tools_json.read_text(encoding="utf-8"))
    world_tools = {
        "factory_tool_names": wt_raw.get("factory_tool_names") or [],
        "app_tool_names": wt_raw.get("app_tool_names") or [],
        "app_tools": wt_raw.get("app_tools") or [],
    }
    policy_docs: list[dict[str, Any]] = []
    qa: list[dict[str, Any]] = []
    for line in conversations_jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        kind = rec.get("kind")
        if kind == "policy_page":
            policy_docs.append(
                {
                    "page_id": rec.get("page_id"),
                    "content": rec.get("content"),
                }
            )
        elif kind == "ask_person":
            qa.append(
                {
                    "index": rec.get("index"),
                    "persona_id": rec.get("persona_id"),
                    "question": rec.get("question"),
                    "answer": rec.get("answer"),
                }
            )
    return DiscoveryBundle(
        run_id=run_id,
        order_id=order_id,
        client_name=client_name,
        request_text=request_text,
        virtual_now=virtual_now,
        world_tools=world_tools,
        policy_docs=policy_docs,
        qa=qa,
    )


async def run_live_discovery(
    *,
    world_client: WorldMCPClient,
    discovered: DiscoveredWorldTools,
    gateway: LLMGateway,
    store: StateStore,
    run_id: str,
    order_id: str,
    client_name: str,
    request_text: str,
    virtual_now: str,
    max_questions: int = MAX_DISCOVERY_QUESTIONS,
) -> DiscoveryBundle:
    """Run generic live discovery: view + dynamic policy/doc reads + 2-pass single-topic ask_person."""
    started_at = utc_now_iso()
    t0 = time.monotonic()

    # 1. Call view
    view_raw: Any = {}
    if discovered.resolve_factory_tool("view", aliases=("world_view", "world_brief")):
        try:
            view_raw = unwrap_world_response("view", await world_client.call_view())
            store.append_conversation_log(
                run_id,
                {"order_id": order_id, "kind": "view", "view": redact_data(view_raw)},
            )
        except Exception as exc:
            logger.warning("view call failed during discovery: %s", exc)

    # 2. Read any policy / documentation tools dynamically from factory_tools
    policy_docs: list[dict[str, Any]] = []
    list_tool = discovered.resolve_factory_tool("policy_list", aliases=("docs_list", "kb_list"))
    read_tool = discovered.resolve_factory_tool("policy_read", aliases=("docs_read", "kb_read"))
    if list_tool and read_tool:
        try:
            listed = unwrap_world_response(list_tool, await world_client.call_exact_factory_tool(list_tool, {}))
            pages = []
            if isinstance(listed, dict):
                pages = listed.get("pages") or listed.get("items") or listed.get("policies") or []
            elif isinstance(listed, list):
                pages = listed
            for p in pages:
                page_id = p.get("id") or p.get("page_id") or p.get("slug") or p.get("name") if isinstance(p, dict) else str(p)
                if not page_id:
                    continue
                content = unwrap_world_response(
                    read_tool,
                    await world_client.call_exact_factory_tool(read_tool, {"page_id": page_id}),
                )
                doc_entry = {"page_id": page_id, "content": content}
                policy_docs.append(doc_entry)
                store.append_conversation_log(
                    run_id,
                    {"order_id": order_id, "kind": "policy_page", "page_id": page_id, "content": content},
                )
        except Exception as exc:
            logger.warning("Dynamic policy read failed: %s", exc)

    # 3. Extract personas from view (supports both 'personas' and 'people')
    personas: list[dict[str, Any]] = []
    if isinstance(view_raw, dict):
        raw_people = view_raw.get("personas") or view_raw.get("people") or []
        if isinstance(raw_people, list):
            personas = [p for p in raw_people if isinstance(p, dict) and p.get("id")]

    qa: list[dict[str, Any]] = []
    asked_pairs: set[tuple[str, str]] = set()
    has_ask = discovered.resolve_factory_tool("ask_person") is not None

    async def _ask(persona_id: str, question: str, source: str) -> None:
        if not has_ask or len(qa) >= max_questions:
            return
        q_clean = question.strip()[:500]
        key = (persona_id.strip().lower(), q_clean.lower())
        if not q_clean or key in asked_pairs:
            return
        asked_pairs.add(key)
        try:
            ans = unwrap_world_response(
                "ask_person",
                await world_client.call_ask_person(persona_id=persona_id, question=q_clean),
            )
            idx = len(qa) + 1
            rec = {"index": idx, "persona_id": persona_id, "source": source, "question": q_clean, "answer": ans}
            qa.append(rec)
            store.append_conversation_log(run_id, {"order_id": order_id, "kind": "ask_person", **rec})
        except Exception as exc:
            logger.warning("ask_person(%s) failed: %s", persona_id, exc)

    # Pass 1: suggested_questions per persona
    for p in personas:
        pid = str(p["id"])
        for sq in p.get("suggested_questions") or []:
            if isinstance(sq, str):
                await _ask(pid, sq, "suggested_question")

    # Pass 2: LLM-planned single-topic gap questions (within remaining budget)
    remaining = max_questions - len(qa)
    if has_ask and personas and remaining > 0:
        try:
            planner_input = {
                "client_name": client_name,
                "request_text": request_text,
                "personas": [
                    {"id": p.get("id"), "name": p.get("display_name") or p.get("name"), "role": p.get("role")}
                    for p in personas
                ],
                "policy_docs": policy_docs,
                "already_asked": [{"persona_id": x["persona_id"], "question": x["question"], "answer": x["answer"]} for x in qa],
                "app_tool_names": discovered.app_tool_names,
            }
            planned, _ = await gateway.complete_json(
                role="planner",
                system_prompt=_GAP_PLANNER_PROMPT,
                user_prompt=json.dumps(planner_input, ensure_ascii=False)[:18000],
                run_id=run_id,
                order_id=order_id,
                stage="discovery_gap_plan",
                harness="builtin-coder",
                max_tokens=2048,
            )
            valid_pids = {str(p["id"]) for p in personas}
            for item in (planned.get("questions") or [])[: min(remaining, 18)]:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("persona_id") or "").strip()
                q = str(item.get("question") or "").strip()
                if pid in valid_pids and q:
                    await _ask(pid, q, f"gap:{item.get('topic', 'general')}")
        except Exception as exc:
            logger.warning("Discovery gap planner failed (continuing with Pass 1): %s", exc)

    wt_summary = discovered.summary_for_log()
    store.append_conversation_log(
        run_id,
        {"order_id": order_id, "kind": "world_tools", "world_tools": wt_summary},
    )
    try:
        wt_path = store.logs_dir / f"world-tools-{run_id}.json"
        wt_path.write_text(json.dumps(wt_summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass
    store.append_ledger_log(
        run_id=run_id,
        order_id=order_id,
        stage="discovery",
        status="ok",
        started_at=started_at,
        ended_at=utc_now_iso(),
        duration_ms=int((time.monotonic() - t0) * 1000),
        details={
            "policy_doc_count": len(policy_docs),
            "persona_count": len(personas),
            "questions_asked": len(qa),
            "app_tool_count": len(discovered.app_tool_names),
        },
    )
    return DiscoveryBundle(
        run_id=run_id,
        order_id=order_id,
        client_name=client_name,
        request_text=request_text,
        virtual_now=virtual_now,
        world_tools={
            "factory_tool_names": wt_summary["factory_tool_names"],
            "app_tool_names": wt_summary["app_tool_names"],
            "app_tools": wt_summary["app_tools"],
        },
        view_summary=redact_data(view_raw) if isinstance(view_raw, dict) else {},
        policy_docs=policy_docs,
        qa=qa,
    )


async def synthesize_mold(
    *,
    bundle: DiscoveryBundle,
    product_id: str,
    version: str,
    gateway: LLMGateway,
    store: StateStore | None = None,
    previous_mold: dict[str, Any] | None = None,
    change_request_text: str | None = None,
) -> dict[str, Any]:
    """Synthesize a structured versioned Mold JSON from DiscoveryBundle (and optional v1->v2 change)."""
    compact_tools = [
        {
            "name": t.get("name"),
            "description": t.get("description", ""),
            "required": (t.get("inputSchema") or {}).get("required", []),
            "properties": {
                k: {"type": v.get("type"), "enum": v.get("enum"), "description": v.get("description", "")}
                for k, v in ((t.get("inputSchema") or {}).get("properties") or {}).items()
                if isinstance(v, dict)
            },
        }
        for t in (bundle.world_tools.get("app_tools") or [])
    ]

    prompt_payload: dict[str, Any] = {
        "product_id": product_id,
        "version": version,
        "client_name": bundle.client_name,
        "virtual_now": bundle.virtual_now,
        "request_text": bundle.request_text,
        "policy_docs": bundle.policy_docs,
        "qa_transcript": bundle.qa,
        "practice_samples": bundle.practice_samples,
        "app_tools": compact_tools,
        "required_output_schema": {
            "schema_version": "1.0",
            "product_id": product_id,
            "version": version,
            "client_name": bundle.client_name,
            "money_unit": "e.g. usd_cents (integer) or usd_decimal",
            "timezone": "IANA timezone name e.g. America/Denver or America/New_York or UTC",
            "pin_existing_entities": "boolean: true if pre-change entities keep their original policy version",
            "side_effect_order": ["ordered list of side-effect phases, e.g. money, aux_label, customer_reply, status_update"],
            "approval": {
                "channel": "exact channel string without # if required",
                "threshold_cents": "integer or null",
                "threshold_inclusive_no_approval": "boolean",
                "rejected_action": "what to do if approval is rejected",
            },
            "reply_style": {
                "signature": "exact signature string if specified",
                "cite_rules": "boolean",
                "tone": "short description",
            },
            "event_kinds": {
                "deliver": ["list of expected deliver event kinds e.g. ticket.created, schedule.*"],
                "webhooks": ["list of expected webhook event types e.g. approval.decided, refund.settled"],
            },
            "confirmed_facts": [
                {"fact_id": "F1", "rule_id": "R1", "statement": "...", "source": "policy:... or persona:...:Q#"}
            ],
            "defaults": [
                {"default_id": "D1", "rule_id": "R...", "assumption": "...", "reason": "...", "risk_if_wrong": "..."}
            ],
            "rules": [
                {
                    "rule_id": "R1",
                    "name": "...",
                    "priority": 1,
                    "condition": "...",
                    "action": "...",
                    "formula": "...",
                    "boundaries": ["..."],
                }
            ],
            "worked_examples": [
                {"id": "EX1", "input_summary": "...", "expected_action": "...", "expected_amount_cents": 0, "rules": ["R1"]}
            ],
            "change_diff": "list of changes from previous version (empty list for v1.0.0)",
        },
    }
    if previous_mold is not None and change_request_text is not None:
        prompt_payload["previous_mold_version"] = previous_mold.get("version")
        prompt_payload["previous_mold"] = {
            k: v for k, v in previous_mold.items() if k != "world_tools"
        }
        prompt_payload["change_request_text"] = change_request_text

    mold, _ = await gateway.complete_json(
        role="planner",
        system_prompt=_MOLD_SYSTEM_PROMPT,
        user_prompt=json.dumps(prompt_payload, ensure_ascii=False)[:32000],
        run_id=bundle.run_id,
        order_id=bundle.order_id,
        stage=f"mold_synthesis_{version}",
        harness="builtin-coder",
        max_tokens=16384,
    )
    if not isinstance(mold, dict):
        raise ValueError("Mold synthesis did not return a JSON object")

    # Enforce canonical structural fields deterministically
    mold["schema_version"] = "1.0"
    mold["product_id"] = product_id
    mold["version"] = version
    mold["client_name"] = bundle.client_name
    mold["virtual_now"] = bundle.virtual_now
    mold.setdefault("pin_existing_entities", True)
    mold.setdefault("side_effect_order", ["money", "auxiliary", "reply", "status"])
    mold.setdefault("confirmed_facts", [])
    mold.setdefault("defaults", [])
    mold.setdefault("rules", [])
    mold.setdefault("worked_examples", [])
    mold.setdefault("change_diff", [])
    # Always attach exact authoritative discovered world tools and practice probe response samples
    mold["world_tools"] = {
        "app_tool_names": list(bundle.world_tools.get("app_tool_names") or []),
        "app_tools": list(bundle.world_tools.get("app_tools") or []),
    }
    if bundle.practice_samples:
        mold["practice_samples"] = bundle.practice_samples
    if store is not None:
        store.append_ledger_log(
            run_id=bundle.run_id,
            order_id=bundle.order_id,
            stage=f"mold_ready_{version}",
            status="ok",
            details={
                "product_id": product_id,
                "version": version,
                "rules_count": len(mold["rules"]),
                "confirmed_facts_count": len(mold["confirmed_facts"]),
                "defaults_count": len(mold["defaults"]),
                "pin_existing_entities": bool(mold["pin_existing_entities"]),
            },
        )
    return mold


def render_mold_markdown(mold: dict[str, Any]) -> str:
    """Render a clean human-readable Markdown view of the Mold (separating confirmed facts vs defaults)."""
    lines: list[str] = [
        f"# Product Mold — {mold.get('client_name', 'Product')} (`{mold.get('product_id')}` v{mold.get('version')})",
        "",
        f"- **Money unit:** `{mold.get('money_unit', 'unspecified')}`",
        f"- **Timezone:** `{mold.get('timezone', 'UTC')}`",
        f"- **Pin existing entities across versions:** `{mold.get('pin_existing_entities', True)}`",
        f"- **Side-effect order:** `{mold.get('side_effect_order', [])}`",
        f"- **App tools ({len((mold.get('world_tools') or {}).get('app_tool_names') or [])}):** "
        + ", ".join(f"`{t}`" for t in ((mold.get("world_tools") or {}).get("app_tool_names") or [])),
        "",
        "## Rules",
    ]
    for r in mold.get("rules") or []:
        if isinstance(r, dict):
            lines.append(
                f"- **{r.get('rule_id', '?')} ({r.get('name', '')})**: {r.get('condition', '')} -> {r.get('action', '')}"
                + (f" | Formula: `{r.get('formula')}`" if r.get("formula") else "")
            )
    lines.extend(["", "## Confirmed Facts (with Sources)"])
    for f in mold.get("confirmed_facts") or []:
        if isinstance(f, dict):
            lines.append(f"- `{f.get('fact_id', '?')}` [{f.get('rule_id', '')}] {f.get('statement', '')} *(source: `{f.get('source', '')}`)*")
    lines.extend(["", "## Marked Defaults & Assumptions"])
    for d in mold.get("defaults") or []:
        if isinstance(d, dict):
            lines.append(
                f"- `{d.get('default_id', '?')}` [{d.get('rule_id', '')}] **Default:** {d.get('assumption', '')} "
                f"— *Reason:* {d.get('reason', '')} | *Risk:* {d.get('risk_if_wrong', '')}"
            )
    if mold.get("change_diff"):
        lines.extend(["", "## Change Diff"])
        for c in mold["change_diff"]:
            lines.append(f"- {c}")
    return "\n".join(lines) + "\n"
