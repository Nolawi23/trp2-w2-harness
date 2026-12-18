"""Generic World Discovery (live or offline replay) and Structured Mold Synthesis."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from harness.llm_gateway import LLMGateway
from harness.redaction import redact_data
from harness.storage import StateStore, utc_now_iso
from harness.world_adapter import unwrap_world_response
from harness.world_client import DiscoveredWorldTools, WorldMCPClient

logger = logging.getLogger(__name__)

MAX_DISCOVERY_QUESTIONS = 60
DEFAULT_DISCOVERY_CALL_CAP = 55
DEFAULT_DISCOVERY_TIMEOUT_S = 900.0
TARGET_DISCOVERY_QUESTIONS = 52
MAX_DISCOVERY_ROUNDS = 4

_DEFLECTION_RE = re.compile(
    r"(?:what would you like to know|how can i help|ask me about|happy to help|what can i tell you)",
    re.IGNORECASE,
)

_TRANSIENT_ASK_TOKENS: tuple[str, ...] = (
    "500",
    "502",
    "503",
    "504",
    "timeout",
    "timed out",
    "service_unavailable",
    "temporarily_unavailable",
)


def _is_transient_ask_error(exc: Exception) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException, httpx.TransportError)):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in _TRANSIENT_ASK_TOKENS)


def load_question_bank_config(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Zero-dependency loader for YAML question banks (supports flat list OR {background_lines, questions})."""
    questions: list[dict[str, Any]] = []
    background_lines: list[str] = []
    section = "questions"
    cur: dict[str, Any] | None = None

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "background_lines:":
            if cur:
                questions.append(cur)
                cur = None
            section = "background_lines"
            continue
        if line == "questions:":
            if cur:
                questions.append(cur)
                cur = None
            section = "questions"
            continue
        if line.startswith("- "):
            rest = line[2:].strip()
            if section == "background_lines":
                val = str(_parse_yaml_scalar(rest)).strip()
                if val:
                    background_lines.append(val)
                continue
            if cur:
                questions.append(cur)
            cur = {}
            if ":" in rest:
                k, v = rest.split(":", 1)
                cur[k.strip()] = _parse_yaml_scalar(v.strip())
        elif ":" in line and section == "questions" and cur is not None:
            k, v = line.split(":", 1)
            cur[k.strip()] = _parse_yaml_scalar(v.strip())
    if cur:
        questions.append(cur)
    return questions, background_lines


def load_question_bank(path: Path) -> list[dict[str, Any]]:
    """Load prioritized question entries from a YAML question bank file."""
    questions, _ = load_question_bank_config(path)
    return questions


def _parse_yaml_scalar(val: str) -> Any:
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return val


def _normalize_reply(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _is_greeting_or_background(reply: str, background_lines: Sequence[str] = ()) -> bool:
    clean = (reply or "").strip()
    if not clean or len(clean) < 25:
        return True
    norm = _normalize_reply(clean)
    for bg in background_lines:
        bg_norm = _normalize_reply(bg)
        if bg_norm and bg_norm in norm:
            return True
    return bool(_DEFLECTION_RE.search(clean)) and len(clean) < 160


def _build_detail_followup(persona_id: str, topic: str, reply: str) -> str | None:
    """Build ONE single-topic, single-question follow-up naming an exact detail from a novel reply."""
    text = (reply or "").strip()
    if not text:
        return None

    m_amt = re.search(r"(?:€|£|\$)\s?\d+(?:[.,]\d+)?|\b\d+\s*(?:euro|euros|eur|pound|pounds|dollar|dollars)\b", text, re.IGNORECASE)
    if m_amt:
        amt = m_amt.group(0).strip()
        return f"Does {amt} itself trigger that rule, or only amounts strictly above {amt}?"[:195]

    m_chan = re.search(
        r"#([a-z0-9][a-z0-9_-]{1,32})|\b([a-z0-9][a-z0-9_-]{2,32})\s+channel\b|\bchannel\s+['\"`]?([a-z0-9][a-z0-9_-]{2,32})['\"`]?\b",
        text,
        re.IGNORECASE,
    )
    if m_chan:
        ch = (m_chan.group(1) or m_chan.group(2) or m_chan.group(3) or "").strip()
        return f"What exact details should we include when posting in the {ch} channel?"[:195]

    m_time = re.search(r"\b(\d{1,2}:\d{2}|\d+\s*(?:hours?|days?|weeks?))\b", text, re.IGNORECASE)
    if m_time:
        tm = m_time.group(1).strip()
        return f"Does a request right at {tm} still count as in time?"[:195]

    if re.search(r"\b(merge|duplicate)\b", text, re.IGNORECASE):
        return "Should we leave the merged duplicate ticket closed with no reply?"

    if re.search(r"\ballerg", text, re.IGNORECASE):
        return "Should we block a meal swap that contains a customer allergen?"

    if re.search(r"\boffice\b|\binvoice", text, re.IGNORECASE):
        return "Which team chat channel should we notify for office invoice issues?"

    if re.search(r"\bpacking report\b|\breport\b", text, re.IGNORECASE):
        return "What exact counts must go into the weekly packing report?"

    return f"Are there any exceptions to the {topic.replace('_', ' ')} rule?"[:195]

_MOLD_SYSTEM_PROMPT = """You are a senior software specification architect building a versioned Product Mold from client discovery evidence.

RULES:
1. Base EVERY rule strictly on the provided client request, scenario instructions, policy documents, persona Q&A transcripts, and discovered world MCP tool schemas.
2. Separate CONFIRMED FACTS (citing exact source: e.g. "policy:changes", "persona:declan:Q4", "request_text") from DEFAULTS (anything ambiguous or unanswered, with explicit assumption, reason, and risk_if_wrong). Note: policy documents can be OUT OF DATE — whenever a persona contradicts a policy doc, the persona's rule overrides the policy doc!
3. Never invent tool names, status values, channels, or field names not present in `world_tools.app_tools` or discovery answers.
4. Enumerate EVERY SINGLE distinct rule/clause from `scenario_instruction`, `policy_docs`, and `qa_transcript` as its OWN separate object inside `rules[]` (NEVER collapse or skip rules!). Capture:
   - exact arithmetic formulas & money units (minor units / integer cents),
   - timezone, cutoffs, deadlines, and day-0 rules,
   - inclusive vs exclusive approval thresholds AND exact approval channel name (WITHOUT `#`). CRITICAL: NEVER invent `threshold_cents: 0` or channel `"teamchat"` unless discovery explicitly states ALL actions need approval! If no approval threshold was confirmed, set `approval.threshold_cents` to `null` and `approval.channel` to `null` (or the confirmed channel name if known).
   - escalation/human handoff triggers and exact valid `helpdesk_set_status` enum values from `world_tools.app_tools`,
   - duplicate/merge rules, special customer segments (e.g. office/corporate/VIP accounts),
   - scheduled jobs mentioned in `scenario_instruction` or `world_tools` (e.g. `schedule.packing_report` -> `kitchen_file_packing_report`),
   - reply format/signature, `pin_existing_entities`, and `side_effect_order`.
5. Output ONLY a valid JSON object matching the exact schema requested. No markdown fences or prose."""

_GAP_PLANNER_PROMPT = """You are planning targeted SINGLE-TOPIC discovery questions for simulated client team personas.
Each persona ONLY knows their own operational domain and answers best when asked ONE short, concrete business question (<= 180 chars, never combine multiple topics).

CRITICAL RULES:
1. Match EVERY question to the specific persona's `display_name` and `role` (e.g. ask operations staff about cutoffs, fulfillment, reports, and item constraints; ask finance/accounts about refunds, credits, approval limits, channels, and invoices; ask account managers about business/segment accounts; ask customer care about replies, signatures, ticket statuses, duplicate tickets, and escalations).
2. NEVER ask business personas low-level software/API questions ("idempotency keys", "network timeouts", "webhook duplicates", "minor currency units", "JSON schemas"). Ask ONLY business rules, thresholds, exceptions, channels, cutoffs, workflows, reports, and edge cases!
3. Policy pages often contain OUT-OF-DATE rules — explicitly verify each policy claim with the responsible persona.
4. Inspect EVERY tool in `app_tools` (e.g., merge, address updates, subscription skip/pause/cancel/swap, refunds, credits, approvals, teamchat posts, scheduled reports, final_sale/gift_card flags) and ensure EVERY operational capability and brief topic has concrete rules clarified.
5. Inspect `already_asked`, `under_explored_personas`, and `repeated_or_deflected_answers`:
   - If a persona gave a generic greeting/deflection (e.g. "What would you like to know?") or repeated the same answer, DO NOT re-ask that same topic — pivot to DIFFERENT concrete business questions squarely inside their role!
   - Never duplicate a question already asked.
6. Return ONLY valid JSON:
{"questions": [{"persona_id": "...", "topic": "...", "question": "..."}]}
Return 12 to 18 focused questions in Round 1 (3-5 per persona), or 8 to 14 targeted follow-up questions in later rounds; return {"questions": []} ONLY when every persona's role, every brief topic, every policy page, and every tool capability is thoroughly covered."""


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
    view_summary: dict[str, Any] = {}
    practice_samples: dict[str, Any] = {}
    for line in conversations_jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        kind = rec.get("kind")
        if kind == "view" and isinstance(rec.get("view"), dict):
            view_summary = rec["view"]
        elif kind == "practice_samples" and isinstance(rec.get("practice_samples"), dict):
            practice_samples = rec["practice_samples"]
        elif kind == "policy_page":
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
        view_summary=view_summary,
        policy_docs=policy_docs,
        qa=qa,
        practice_samples=practice_samples,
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
    max_questions: int = DEFAULT_DISCOVERY_CALL_CAP,
    question_bank_path: Path | None = None,
    max_duration_s: float = DEFAULT_DISCOVERY_TIMEOUT_S,
    ask_retry_delay_s: float = 2.0,
) -> DiscoveryBundle:
    """Run generic live discovery: view + policy_read + question-bank or multi-pass ask_person."""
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
    # ONE shared counter for ALL ask_person calls (primary + follow-ups); hard cap at min(max_questions, 60)
    call_cap = min(max(0, int(max_questions)), MAX_DISCOVERY_QUESTIONS)
    total_ask_calls = 0

    def _budget_ok() -> bool:
        return has_ask and total_ask_calls < call_cap and (time.monotonic() - t0) < max_duration_s

    async def _ask_with_status(
        persona_id: str,
        question: str,
        source: str,
        *,
        allow_retry: bool = True,
        can_retry_now: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Ask persona_id a question. Returns (record_or_None, deferred_transient_retry)."""
        nonlocal total_ask_calls
        if not _budget_ok():
            return None, False
        q_clean = question.strip()[:500]
        key = (persona_id.strip().lower(), q_clean.lower())
        if not q_clean or key in asked_pairs:
            return None, False

        for attempt in (1, 2):
            if not _budget_ok():
                return None, False
            total_ask_calls += 1
            try:
                ans = unwrap_world_response(
                    "ask_person",
                    await world_client.call_ask_person(persona_id=persona_id, question=q_clean),
                )
                asked_pairs.add(key)
                idx = len(qa) + 1
                rec = {"index": idx, "persona_id": persona_id, "source": source, "question": q_clean, "answer": ans}
                qa.append(rec)
                store.append_conversation_log(run_id, {"order_id": order_id, "kind": "ask_person", **rec})
                return rec, False
            except Exception as exc:
                logger.warning("ask_person(%s) attempt %d failed: %s", persona_id, attempt, exc)
                if attempt == 1 and allow_retry and _is_transient_ask_error(exc):
                    if _budget_ok() and (can_retry_now is None or can_retry_now()):
                        if ask_retry_delay_s > 0:
                            await asyncio.sleep(ask_retry_delay_s)
                        continue
                    return None, True
                return None, False
        return None, False

    async def _ask(persona_id: str, question: str, source: str) -> dict[str, Any] | None:
        rec, _ = await _ask_with_status(persona_id, question, source, allow_retry=True)
        return rec

    def _extract_reply_text(ans: Any) -> str:
        if isinstance(ans, dict):
            return str(ans.get("reply") or ans.get("answer") or ans.get("text") or "").strip()
        return str(ans or "").strip()

    valid_pids = {str(p["id"]) for p in personas}
    seen_substantive: dict[str, set[str]] = {str(p["id"]): set() for p in personas}
    rounds_completed = 0
    followups_asked = 0

    if question_bank_path is not None and question_bank_path.exists():
        # A2 + C1 review: Priority-ordered question bank with slot reservation for all primaries + deferred retry_later
        raw_bank, background_lines = load_question_bank_config(question_bank_path)
        valid_entries: list[dict[str, Any]] = []
        seen_bank_keys: set[tuple[str, str]] = set()
        for entry in raw_bank:
            pid = str(entry.get("persona") or entry.get("persona_id") or "").strip()
            topic = str(entry.get("topic") or "general").strip()
            q = str(entry.get("question") or "").strip()
            if not pid or not q or (valid_pids and pid not in valid_pids):
                continue
            tk = (pid.lower(), topic.lower())
            if tk in seen_bank_keys:
                continue
            seen_bank_keys.add(tk)
            valid_entries.append({"persona": pid, "topic": topic, "question": q, "allow_followup": entry.get("allow_followup", True) is not False})

        seen_replies: set[str] = set()
        asked_topics: set[tuple[str, str]] = set()
        retry_later: list[dict[str, Any]] = []

        for idx, entry in enumerate(valid_entries):
            if not _budget_ok():
                break
            pid = entry["persona"]
            topic = entry["topic"]
            q = entry["question"]
            allow_followup = entry["allow_followup"]
            topic_key = (pid.lower(), topic.lower())
            if topic_key in asked_topics:
                continue

            def _remaining_later(cur_idx: int = idx) -> int:
                return sum(
                    1
                    for later in valid_entries[cur_idx + 1 :]
                    if (later["persona"].lower(), later["topic"].lower()) not in asked_topics
                )

            rec, deferred = await _ask_with_status(
                pid,
                q,
                f"bank:{topic}",
                allow_retry=True,
                can_retry_now=lambda: (call_cap - total_ask_calls - 1) >= _remaining_later(),
            )
            if rec is None:
                # C1 #2: topic counts as asked ONLY once a reply arrives; defer transient failure if slots tight
                if deferred:
                    retry_later.append(entry)
                continue
            asked_topics.add(topic_key)

            rep = _extract_reply_text(rec.get("answer"))
            norm = _normalize_reply(rep)
            is_repeat = bool(norm and norm in seen_replies)
            is_bg = _is_greeting_or_background(rep, background_lines)
            if norm:
                seen_replies.add(norm)
            if not is_repeat and not is_bg:
                seen_substantive.setdefault(pid, set()).add(norm)
                # C1 #1: reserve slots for all unasked later bank primaries before spending a follow-up!
                can_followup = (call_cap - total_ask_calls - 1) >= _remaining_later()
                if allow_followup and _budget_ok() and can_followup:
                    fu_q = _build_detail_followup(pid, topic, rep)
                    if fu_q:
                        # Follow-ups are NEVER retried
                        fu_rec, _ = await _ask_with_status(pid, fu_q, f"followup:{topic}", allow_retry=False)
                        if fu_rec is not None:
                            followups_asked += 1
                            fu_rep = _extract_reply_text(fu_rec.get("answer"))
                            fu_norm = _normalize_reply(fu_rep)
                            if fu_norm and fu_norm not in seen_replies and not _is_greeting_or_background(fu_rep, background_lines):
                                seen_substantive.setdefault(pid, set()).add(fu_norm)
                            if fu_norm:
                                seen_replies.add(fu_norm)
                            # Addendum #3: if follow-up repeats an earlier reply, never retry; move on

        # C1 polish #2: After the last primary, ask each retry_later topic once more, in bank order, while budget remains
        for entry in retry_later:
            if not _budget_ok():
                break
            pid = entry["persona"]
            topic = entry["topic"]
            q = entry["question"]
            topic_key = (pid.lower(), topic.lower())
            if topic_key in asked_topics:
                continue
            rec, _ = await _ask_with_status(pid, q, f"bank_retry:{topic}", allow_retry=False)
            if rec is not None:
                asked_topics.add(topic_key)
                rep = _extract_reply_text(rec.get("answer"))
                norm = _normalize_reply(rep)
                if norm:
                    if norm not in seen_replies and not _is_greeting_or_background(rep, background_lines):
                        seen_substantive.setdefault(pid, set()).add(norm)
                    seen_replies.add(norm)
        rounds_completed = 1
    else:
        # Pass 1: suggested_questions per persona
        for p in personas:
            pid = str(p["id"])
            for sq in p.get("suggested_questions") or []:
                if isinstance(sq, str):
                    await _ask(pid, sq, "suggested_question")

        compact_app_tools = [
            {
                "name": t.get("name"),
                "desc": str(t.get("description") or "")[:160],
                "required": (t.get("inputSchema") or {}).get("required") or [],
                "enums": {
                    k: v["enum"]
                    for k, v in ((t.get("inputSchema") or {}).get("properties") or {}).items()
                    if isinstance(v, dict) and v.get("enum")
                },
            }
            for t in (discovered.app_tools or [])
            if isinstance(t, dict)
        ]
        scenario_instruction = ""
        if isinstance(view_raw, dict):
            scen = view_raw.get("scenario")
            if isinstance(scen, dict):
                scenario_instruction = str(scen.get("instruction_md") or "")[:2400]

        for rec in qa:
            rep = _extract_reply_text(rec.get("answer"))
            if rep and not _is_greeting_or_background(rep):
                seen_substantive.setdefault(str(rec["persona_id"]), set()).add(_normalize_reply(rep))

        # Pass 2..5: Multi-pass adaptive LLM gap planning (within call_cap & max_duration_s)
        effective_cap = min(call_cap, TARGET_DISCOVERY_QUESTIONS) if call_cap > TARGET_DISCOVERY_QUESTIONS else call_cap
        consecutive_zero_novel = 0

        for round_idx in range(1, MAX_DISCOVERY_ROUNDS + 1):
            remaining = effective_cap - total_ask_calls
            if not _budget_ok() or not personas or remaining <= 0:
                break

            per_persona_stats: list[dict[str, Any]] = []
            for p in personas:
                pid = str(p["id"])
                p_qas = [x for x in qa if str(x.get("persona_id")) == pid]
                distinct_sub = len(seen_substantive.get(pid, set()))
                deflections = sum(1 for x in p_qas if _is_greeting_or_background(_extract_reply_text(x.get("answer"))))
                per_persona_stats.append(
                    {
                        "id": pid,
                        "display_name": p.get("display_name") or p.get("name"),
                        "role": p.get("role"),
                        "questions_asked": len(p_qas),
                        "distinct_substantive_answers": distinct_sub,
                        "deflections": deflections,
                        "needs_more_exploration": distinct_sub < 2,
                    }
                )

            round_limit = min(remaining, 18 if round_idx == 1 else 14)
            planner_input = {
                "round": round_idx,
                "max_rounds": MAX_DISCOVERY_ROUNDS,
                "questions_budget_remaining": remaining,
                "target_questions_this_round": round_limit,
                "client_name": client_name,
                "request_text": request_text,
                "scenario_instruction": scenario_instruction,
                "personas": per_persona_stats,
                "policy_docs": policy_docs,
                "app_tools": compact_app_tools,
                "already_asked": [
                    {
                        "persona_id": x["persona_id"],
                        "question": x["question"],
                        "answer": _extract_reply_text(x["answer"])[:350],
                    }
                    for x in qa
                ],
            }
            try:
                planned, _ = await gateway.complete_json(
                    role="planner",
                    system_prompt=_GAP_PLANNER_PROMPT,
                    user_prompt=json.dumps(planner_input, ensure_ascii=False)[:28000],
                    run_id=run_id,
                    order_id=order_id,
                    stage=f"discovery_gap_plan_r{round_idx}",
                    harness="builtin-coder",
                    max_tokens=4096,
                )
            except Exception as exc:
                logger.warning("Discovery gap planner round %d failed: %s", round_idx, exc)
                break

            planned_qs = planned.get("questions") if isinstance(planned, dict) else []
            if not isinstance(planned_qs, list) or not planned_qs:
                break

            rounds_completed += 1
            asked_before = total_ask_calls
            novel_this_round = 0

            for item in planned_qs[:round_limit]:
                if not isinstance(item, dict) or total_ask_calls >= effective_cap or not _budget_ok():
                    break
                pid = str(item.get("persona_id") or "").strip()
                q = str(item.get("question") or "").strip()
                if pid not in valid_pids or not q:
                    continue
                rec = await _ask(pid, q, f"gap_r{round_idx}:{item.get('topic', 'general')}")
                if rec is not None:
                    rep = _extract_reply_text(rec.get("answer"))
                    norm = _normalize_reply(rep)
                    if rep and not _is_greeting_or_background(rep) and norm not in seen_substantive.setdefault(pid, set()):
                        seen_substantive[pid].add(norm)
                        novel_this_round += 1

            if total_ask_calls == asked_before:
                break
            if novel_this_round == 0:
                consecutive_zero_novel += 1
                if consecutive_zero_novel >= 2:
                    break
            else:
                consecutive_zero_novel = 0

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
            "total_ask_calls": total_ask_calls,
            "call_cap": call_cap,
            "followups_asked": followups_asked,
            "question_bank": str(question_bank_path) if question_bank_path else None,
            "rounds_completed": rounds_completed,
            "distinct_substantive_answers": sum(len(v) for v in seen_substantive.values()),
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

    scenario_instruction = ""
    if isinstance(bundle.view_summary, dict):
        scen = bundle.view_summary.get("scenario")
        if isinstance(scen, dict):
            scenario_instruction = str(scen.get("instruction_md") or "")[:3000]

    prompt_payload: dict[str, Any] = {
        "product_id": product_id,
        "version": version,
        "client_name": bundle.client_name,
        "virtual_now": bundle.virtual_now,
        "request_text": bundle.request_text,
        "scenario_instruction": scenario_instruction,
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
        user_prompt=json.dumps(prompt_payload, ensure_ascii=False)[:48000],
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


def build_fallback_mold(
    *,
    bundle: DiscoveryBundle,
    product_id: str,
    version: str,
    previous_mold: dict[str, Any] | None = None,
    change_request_text: str | None = None,
) -> dict[str, Any]:
    """Deterministic zero-LLM Mold used when LLM synthesis is skipped or unavailable."""
    base = dict(previous_mold) if isinstance(previous_mold, dict) else {}
    mold: dict[str, Any] = {
        "schema_version": "1.0",
        "product_id": product_id,
        "version": version,
        "client_name": bundle.client_name,
        "virtual_now": bundle.virtual_now,
        "money_unit": base.get("money_unit", "minor_units"),
        "timezone": base.get("timezone", "UTC"),
        "pin_existing_entities": bool(base.get("pin_existing_entities", True)),
        "side_effect_order": list(base.get("side_effect_order") or ["money", "auxiliary", "reply", "status"]),
        "approval": dict(base.get("approval") or {"channel": None, "threshold_cents": None, "threshold_inclusive_no_approval": True, "rejected_action": "hand_to_person"}),
        "reply_style": dict(base.get("reply_style") or {"signature": "", "cite_rules": False, "tone": "concise"}),
        "event_kinds": dict(base.get("event_kinds") or {"deliver": ["ticket.created"], "webhooks": ["approval.decided", "refund.settled"]}),
        "confirmed_facts": list(base.get("confirmed_facts") or []),
        "defaults": list(base.get("defaults") or []),
        "rules": list(base.get("rules") or []),
        "worked_examples": list(base.get("worked_examples") or []),
        "change_diff": [change_request_text] if change_request_text else [],
        "world_tools": {
            "app_tool_names": list(bundle.world_tools.get("app_tool_names") or []),
            "app_tools": list(bundle.world_tools.get("app_tools") or []),
        },
    }
    if bundle.practice_samples:
        mold["practice_samples"] = bundle.practice_samples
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
