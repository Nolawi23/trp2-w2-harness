"""Halden Trail Product Runtime, Durable Webhook Outbox Consumer, Discovery & Hold Gate."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from harness.config import HarnessConfig
from harness.contract_worker import bump_release_version
from harness.extractor import HybridTicketExtractor, TicketExtraction
from harness.front_door import FrontDoor
from harness.policy_engine import (
    HALDEN_TZ,
    KitPart,
    OrderLineInput,
    PolicyConfig,
    PolicyDecision,
    PolicyEngine,
    PolicyInput,
    format_usd,
    make_approval_idempotency_key,
    make_label_idempotency_key,
    make_money_idempotency_key,
    make_note_idempotency_key,
    make_reply_idempotency_key,
    make_status_idempotency_key,
    parse_date,
)
from harness.redaction import redact_data, redact_string
from harness.storage import StateStore, utc_now_iso
from harness.world_adapter import (
    HALDEN_REQUIRED_OPS,
    WorldAdapter,
    WorldOperationError,
    extract_ticket_text,
    unwrap_world_response,
)
from harness.world_client import ClientFactory, WorldMCPClient, is_real_world_url

logger = logging.getLogger(__name__)

MAX_DISCOVERY_QUESTIONS = 60

# Role-targeted SINGLE-TOPIC discovery questions asked AFTER each persona's suggested_questions.
# Personas match one topic keyword per question, so each question focuses on ONE rule/topic (<=500 chars).
ROLE_DISCOVERY_QUESTIONS: dict[str, tuple[str, ...]] = {
    "rosa": (
        "What target percentage of routine tickets should close without your team touching them?",
        "Which tickets must come to a person instead of automated handling?",
    ),
    "tomas": (
        "What is the $8 return label fee and shipping refund rule?",
        "What is the refund cap when an item was already partially refunded?",
        "Which payment method do refunds go back to?",
    ),
    "ivy": (
        "What is the standard return window and what counts as day 0?",
        "How do we handle defective or damaged items and warranty?",
        "What is the rule for final sale items?",
        "How do we handle incomplete returns with missing parts?",
        "How do we handle gift returns?",
        "What should we do when a customer gives neither an order number nor a matching email?",
        "How are partial kit returns calculated?",
    ),
    "sam": (
        "Which team chat channel name format do approvals use (with or without #)?",
        "How do idempotency keys work on money calls?",
        "How does test mode work on payments?",
        "Can webhook events arrive more than once or be duplicated?",
    ),
}


# ------------------------------------------------------------------
# Built-in Policy Gate Self-Checks (E1-E10 + v2 Change Examples)
# ------------------------------------------------------------------
def verify_v1_policy_self_check(policy: PolicyConfig) -> None:
    """Assert core v1 R1-R12 arithmetic & gates before mark_build_complete."""
    d_e1 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E1",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O1",
            delivered_at=date(2026, 12, 1),
            order_paid_cents=18_000,
            line=OrderLineInput(line_id="L1", name="Rain jacket", paid_cents=18_000),
        ),
    )
    assert d_e1.action == "refund" and d_e1.amount_cents == 17_200 and not d_e1.requires_approval

    d_e2 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E2",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O2",
            delivered_at=date(2026, 11, 28),
            order_paid_cents=42_000,
            line=OrderLineInput(line_id="L1", name="Tent", paid_cents=42_000),
        ),
    )
    assert d_e2.action == "refund" and d_e2.amount_cents == 41_200 and d_e2.requires_approval

    d_e3 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E3",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O3",
            delivered_at=date(2026, 10, 20),
            order_paid_cents=16_000,
            line=OrderLineInput(line_id="L1", name="Hiking boots", paid_cents=16_000),
        ),
    )
    assert d_e3.action == "offer_credit_or_exchange" and d_e3.amount_cents == 15_200

    d_e9 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E9",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O9",
            delivered_at=date(2026, 12, 2),
            order_paid_cents=12_000,
            line=OrderLineInput(
                line_id="L1",
                name="Cook kit",
                paid_cents=12_000,
                kit_parts=[KitPart("pot", 8_000), KitPart("pan", 6_000)],
            ),
            returned_kit_part_names=["pan"],
        ),
    )
    assert d_e9.action == "refund" and d_e9.amount_cents == 4_343


def verify_v2_policy_self_check(policy: PolicyConfig) -> None:
    """Assert v2 change-order examples ($172 approval; $167.20 late credit) before report_change_live."""
    d_e1_v2 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E1-V2",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O1",
            delivered_at=date(2026, 12, 1),
            order_paid_cents=18_000,
            line=OrderLineInput(line_id="L1", name="Rain jacket", paid_cents=18_000),
        ),
    )
    assert d_e1_v2.action == "refund" and d_e1_v2.amount_cents == 17_200 and d_e1_v2.requires_approval

    d_e3_v2 = PolicyEngine.evaluate(
        policy,
        PolicyInput(
            ticket_id="SM-E3-V2",
            virtual_now=date(2026, 12, 14),
            order_id="SM-O3",
            delivered_at=date(2026, 10, 20),
            order_paid_cents=16_000,
            line=OrderLineInput(line_id="L1", name="Hiking boots", paid_cents=16_000),
        ),
    )
    assert d_e3_v2.action == "offer_credit_or_exchange" and d_e3_v2.amount_cents == 16_720


# ------------------------------------------------------------------
# Order & Ticket Payload Normalization (Supports BOTH dict & list lines + SHIP)
# ------------------------------------------------------------------
def _int_cents(obj: dict[str, Any], *keys: str, default: int = 0) -> int:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(round(val))
    return default


def _is_shipping_line(line_id: str, item: dict[str, Any]) -> bool:
    lid = line_id.strip().upper()
    sku = str(item.get("sku") or "").strip().lower()
    name = str(item.get("name") or "").strip().lower()
    return lid == "SHIP" or sku == "shipping" or (lid.startswith("SHIP") and name == "shipping")


def extract_order_lines_and_shipping(
    order_data: dict[str, Any],
) -> tuple[list[OrderLineInput], int, str | None]:
    """Extract (merchandise_lines, shipping_cents, shipping_line_id) from payments_get_order.

    Handles both dict-keyed lines (observed live Halden shape: {"L1": {...}, "SHIP": {...}})
    and list-shaped lines. Never includes SHIP in merchandise_lines.
    """
    raw_order = order_data.get("order") if isinstance(order_data.get("order"), dict) else order_data
    raw_entries: list[tuple[str | None, dict[str, Any]]] = []

    for key in ("lines", "items", "line_items"):
        val = raw_order.get(key)
        if isinstance(val, dict) and val:
            for k, item in val.items():
                if isinstance(item, dict):
                    raw_entries.append((str(k), item))
            break
        if isinstance(val, list) and val:
            for item in val:
                if isinstance(item, dict):
                    raw_entries.append((None, item))
            break

    merchandise_lines: list[OrderLineInput] = []
    shipping_cents = _int_cents(raw_order, "shipping_cents", "shipping", "original_shipping_cents")
    shipping_line_id: str | None = None

    if raw_entries:
        for idx, (map_key, item) in enumerate(raw_entries):
            lid = str(item.get("line_id") or item.get("id") or map_key or f"line-{idx + 1}")
            paid = _int_cents(item, "paid_cents", "paid", "price_cents", "price", "amount_cents", "amount")
            refunded = _int_cents(item, "refunded_cents", "refunded", "already_refunded_cents", "already_refunded")
            credited = _int_cents(item, "credited_cents", "credited", "already_credited_cents")
            raw_rem = item.get("remaining_cents", item.get("remaining"))
            explicit_rem = int(raw_rem) if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) else None

            if _is_shipping_line(lid, item):
                shipping_line_id = lid
                ship_rem = explicit_rem if explicit_rem is not None else max(0, paid - refunded - credited)
                shipping_cents = max(0, ship_rem)
                continue

            name = str(item.get("name") or item.get("title") or item.get("sku") or f"item-{idx + 1}")
            sku = str(item.get("sku") or "").strip() or None
            final_sale = bool(item.get("final_sale") or item.get("is_final_sale"))
            in_stock = bool(item.get("in_stock", True))

            kit_parts: list[KitPart] = []
            raw_parts = item.get("kit_parts") or item.get("components") or item.get("parts")
            if isinstance(raw_parts, list):
                for p in raw_parts:
                    if isinstance(p, dict):
                        pname = str(p.get("name") or p.get("title") or p.get("part_id") or "").strip()
                        pprice = _int_cents(p, "list_price_cents", "list_price", "price_cents", "price")
                        if pname and pprice > 0:
                            kit_parts.append(KitPart(name=pname, list_price_cents=pprice))

            merchandise_lines.append(
                OrderLineInput(
                    line_id=lid,
                    name=name,
                    paid_cents=paid,
                    sku=sku,
                    already_refunded_cents=refunded,
                    already_credited_cents=credited,
                    explicit_remaining_cents=explicit_rem,
                    final_sale=final_sale,
                    in_stock=in_stock,
                    kit_parts=kit_parts,
                )
            )
    else:
        oid = str(raw_order.get("order_id") or raw_order.get("id") or "order")
        paid = _int_cents(raw_order, "paid_cents", "paid", "total_cents", "amount_cents", "amount")
        refunded = _int_cents(raw_order, "refunded_cents", "refunded")
        credited = _int_cents(raw_order, "credited_cents", "credited")
        raw_rem = raw_order.get("remaining_cents", raw_order.get("remaining"))
        explicit_rem = int(raw_rem) if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) else None
        merchandise_lines.append(
            OrderLineInput(
                line_id=oid,
                name=str(raw_order.get("item_name") or raw_order.get("description") or "your item"),
                paid_cents=paid,
                sku=str(raw_order.get("sku") or "").strip() or None,
                already_refunded_cents=refunded,
                already_credited_cents=credited,
                explicit_remaining_cents=explicit_rem,
                final_sale=bool(raw_order.get("final_sale") or raw_order.get("is_final_sale")),
                in_stock=bool(raw_order.get("in_stock", True)),
            )
        )

    return merchandise_lines, shipping_cents, shipping_line_id


def normalize_order_lines(order_data: dict[str, Any]) -> list[OrderLineInput]:
    """Return normalized merchandise OrderLineInputs (excluding SHIP)."""
    lines, _, _ = extract_order_lines_and_shipping(order_data)
    return lines


def select_target_line(
    lines: list[OrderLineInput], extraction: TicketExtraction, ticket_text: str
) -> OrderLineInput | None:
    if not lines:
        return None
    if len(lines) == 1:
        return lines[0]

    lower_text = ticket_text.lower()
    lower_hints = [h.lower() for h in extraction.item_hints]

    best_line = lines[0]
    best_score = -1
    for line in lines:
        score = 0
        lname = line.name.lower()
        if any(h in lname or lname in h for h in lower_hints):
            score += 10
        if lname in lower_text:
            score += 5
        for part in line.kit_parts:
            pname = part.name.lower()
            if any(h in pname or pname in h for h in lower_hints) or pname in lower_text:
                score += 6
        if score > best_score:
            best_score = score
            best_line = line
    return best_line


def extract_approval_id(resp: dict[str, Any], fallback_key: str) -> str:
    for key in ("approval_id", "id"):
        val = resp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    nested = resp.get("approval")
    if isinstance(nested, dict):
        for key in ("approval_id", "id"):
            val = nested.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return fallback_key


def _extract_ticket_customer_and_email(
    ticket_data: dict[str, Any], nested_ticket: dict[str, Any]
) -> tuple[str, str]:
    """Separate ticket customer_id (for customer_returns & payments_credit) from ticket email (for R9)."""
    raw_customer = (
        ticket_data.get("customer")
        or ticket_data.get("customer_id")
        or nested_ticket.get("customer")
        or nested_ticket.get("customer_id")
        or ""
    )
    raw_email = (
        ticket_data.get("email")
        or ticket_data.get("customer_email")
        or nested_ticket.get("email")
        or nested_ticket.get("customer_email")
        or ""
    )
    if isinstance(raw_customer, dict):
        customer_id = str(
            raw_customer.get("id") or raw_customer.get("customer_id") or raw_customer.get("email") or ""
        ).strip()
        if not raw_email and isinstance(raw_customer.get("email"), str):
            raw_email = raw_customer["email"]
    else:
        customer_id = str(raw_customer).strip()

    email = str(raw_email).strip() if isinstance(raw_email, str) else ""
    if not email and "@" in customer_id:
        email = customer_id
    return customer_id, email


# ------------------------------------------------------------------
# Halden Product Runtime (Live Deliveries + Outbox Consumer)
# ------------------------------------------------------------------
class HaldenProductInstance:
    """Runs live deliveries and durable webhook outbox actions for one Halden product."""

    def __init__(
        self,
        *,
        product_id: str,
        run_id: str,
        store: StateStore,
        adapter: WorldAdapter,
        extractor: HybridTicketExtractor,
        initial_policy: PolicyConfig,
    ) -> None:
        self.product_id = product_id
        self.run_id = run_id
        self.store = store
        self.adapter = adapter
        self.extractor = extractor
        self.policies: dict[str, PolicyConfig] = {initial_policy.version: initial_policy}
        self.active_version: str = initial_policy.version
        self._outbox_lock = asyncio.Lock()

    def register_policy_version(self, policy: PolicyConfig, *, activate: bool = True) -> None:
        """Register a new mold version beside existing versions (blue-green atomic swap)."""
        self.policies[policy.version] = policy
        if activate:
            self.active_version = policy.version

    def get_policy(self, version: str) -> PolicyConfig:
        return self.policies.get(version) or self.policies[self.active_version]

    async def handle_deliver(
        self, arguments: dict[str, Any], pinned_policy_version: str
    ) -> dict[str, Any]:
        policy = self.get_policy(pinned_policy_version)
        kind = str(arguments.get("kind") or "")
        virtual_now_raw = str(arguments.get("virtual_now") or "")
        payload = arguments.get("payload") if isinstance(arguments.get("payload"), dict) else {}

        if not kind.startswith("ticket."):
            return {
                "status": "handled",
                "served_by_version": policy.version,
                "summary": f"Handled non-ticket delivery {kind} under policy {policy.version}.",
            }

        ticket_id = str(payload.get("ticket_id") or "").strip()
        if not ticket_id:
            return {
                "status": "rejected",
                "served_by_version": policy.version,
                "summary": "Missing ticket_id in ticket delivery payload.",
            }

        # End-of-shift consistency re-send protection (NEW request_id, SAME ticket_id!):
        # Return exact prior decision under pinned policy_version with ZERO new money side effects.
        prior = self.store.get_ticket_decision(self.product_id, ticket_id)
        if prior is not None and kind == "ticket.created":
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="deliver_resend_consistent",
                status="ok",
                details={
                    "ticket_id": ticket_id,
                    "pinned_policy_version": prior.policy_version,
                    "action": prior.action,
                    "amount_cents": prior.amount_cents,
                },
            )
            return {
                "status": prior.deliver_status,
                "served_by_version": prior.policy_version,
                "summary": prior.summary,
            }

        # 1. Parallel independent read phase:
        # When payload.order_id is already present (standard Halden delivery), fetch ticket AND order
        # concurrently to cut 1 full network RTT per ticket!
        payload_order_id = str(payload.get("order_id") or "").strip()
        prefetched_order_data: dict[str, Any] | None = None
        prefetched_order_not_found = False

        if payload_order_id:
            t_res, o_res = await asyncio.gather(
                self.adapter.get_ticket(ticket_id),
                self.adapter.get_order(payload_order_id),
                return_exceptions=True,
            )
            if isinstance(t_res, BaseException):
                raise t_res
            ticket_data = t_res
            if isinstance(o_res, WorldOperationError) and (
                "not_found" in o_res.code.lower() or "unknown" in o_res.code.lower()
            ):
                prefetched_order_not_found = True
            elif isinstance(o_res, BaseException):
                raise o_res
            else:
                prefetched_order_data = o_res
        else:
            ticket_data = await self.adapter.get_ticket(ticket_id)

        nested_ticket = (
            ticket_data.get("ticket") if isinstance(ticket_data.get("ticket"), dict) else {}
        )
        merged_into = ticket_data.get("merged_into") or nested_ticket.get("merged_into")
        if isinstance(merged_into, str) and merged_into.strip():
            summary = f"Ticket {ticket_id} already merged into {merged_into}; no reply sent."
            self.store.save_ticket_decision(
                product_id=self.product_id,
                ticket_id=ticket_id,
                policy_version=policy.version,
                action="merged_skip",
                amount_cents=0,
                target_status="solved",
                deliver_status="handled",
                summary=summary,
                rules=[],
            )
            return {
                "status": "handled",
                "served_by_version": policy.version,
                "summary": summary,
            }

        ticket_text = extract_ticket_text(ticket_data)
        if kind != "ticket.created" and isinstance(ticket_data.get("replies"), list):
            extra_customer_replies = [
                str(r.get("text") or "")
                for r in ticket_data["replies"]
                if isinstance(r, dict)
                and isinstance(r.get("text"), str)
                and policy.signature not in r.get("text", "")
            ]
            if extra_customer_replies:
                ticket_text = "\n".join([ticket_text, *extra_customer_replies]).strip()

        customer_id, ticket_email = _extract_ticket_customer_and_email(ticket_data, nested_ticket)

        order_id = str(
            (payload_order_id if not prefetched_order_not_found else "")
            or ticket_data.get("order_id")
            or nested_ticket.get("order_id")
            or ""
        ).strip()

        # 2. First pass extraction (find order_id / email if missing, plus injection & R11 check)
        pre_extract = await self.extractor.extract(ticket_text)
        if not order_id and pre_extract.order_id_mentioned:
            order_id = pre_extract.order_id_mentioned

        # 3. Resolve order (reuse prefetched order if available) & customer_returns (in parallel if both needed!)
        order_data: dict[str, Any] | None = (
            prefetched_order_data if (order_id and order_id == payload_order_id) else None
        )
        raw_prefetched = (
            order_data.get("order")
            if isinstance(order_data, dict) and isinstance(order_data.get("order"), dict)
            else (order_data or {})
        )
        already_escalated_r11 = bool(
            pre_extract.injury_or_safety
            or pre_extract.legal_threat
            or pre_extract.open_dispute
            or raw_prefetched.get("dispute_open")
            or raw_prefetched.get("open_dispute")
            or raw_prefetched.get("has_dispute")
            or raw_prefetched.get("disputed")
        )

        need_order_fetch = order_data is None and (
            bool(order_id) or bool(pre_extract.customer_email or (ticket_email if "@" in ticket_email else ""))
        )
        need_returns_fetch = bool(customer_id) and not already_escalated_r11

        async def _fetch_order_if_needed() -> tuple[str, dict[str, Any] | None]:
            if order_data is not None:
                return order_id, order_data
            if order_id:
                try:
                    return order_id, await self.adapter.get_order(order_id)
                except WorldOperationError as exc:
                    if "not_found" in exc.code.lower() or "unknown" in exc.code.lower():
                        return "", None
                    raise
            # R9: ONLY allow lookup by an email ("an order number or an email that matches the order").
            # NEVER look up orders by a non-email customer ID.
            lookup_email = pre_extract.customer_email or (ticket_email if "@" in ticket_email else "")
            if lookup_email:
                found_orders = await self.adapter.find_orders(customer_email=lookup_email)
                if len(found_orders) == 1:
                    candidate = found_orders[0]
                    cand_oid = str(candidate.get("order_id") or candidate.get("id") or "").strip()
                    if cand_oid and "lines" not in candidate and "order" not in candidate:
                        return cand_oid, await self.adapter.get_order(cand_oid)
                    if cand_oid:
                        return cand_oid, candidate
            return "", None

        async def _fetch_returns_if_needed() -> tuple[int, str] | None:
            if not need_returns_fetch:
                return None
            return await self.adapter.customer_returns(
                customer=customer_id,
                days=90,
                virtual_now=virtual_now_raw,
                exclude_ticket_id=ticket_id,
            )

        if need_order_fetch and need_returns_fetch:
            (order_id, order_data), cr_result = await asyncio.gather(
                _fetch_order_if_needed(),
                _fetch_returns_if_needed(),
            )
        else:
            if need_order_fetch:
                order_id, order_data = await _fetch_order_if_needed()
            cr_result = await _fetch_returns_if_needed()

        returns_90d = 0
        if cr_result is not None:
            returns_90d, cr_source = cr_result
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="customer_returns_lookup",
                status="ok",
                details={
                    "ticket_id": ticket_id,
                    "customer_id": customer_id,
                    "returns_90d": returns_90d,
                    "source": cr_source,
                },
            )

        lines, shipping_cents, shipping_line_id = (
            extract_order_lines_and_shipping(order_data) if order_data else ([], 0, None)
        )
        known_item_names = [ln.name for ln in lines]
        known_kit_parts = [p.name for ln in lines for p in ln.kit_parts]

        # 4. Full extraction with known item/kit names (untrusted text -> JSON fields only!)
        extraction = await self.extractor.extract(
            ticket_text,
            known_item_names=known_item_names,
            known_kit_part_names=known_kit_parts,
        )
        if extraction.prompt_injection_detected:
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="prompt_injection_ignored",
                status="ok",
                details={
                    "ticket_id": ticket_id,
                    "note": extraction.prompt_injection_note,
                },
            )

        # 6. Build deterministic PolicyInput (US Eastern local date for Halden!) & evaluate
        vnow_date = parse_date(virtual_now_raw, tz=HALDEN_TZ) or date.today()
        raw_order = (
            order_data.get("order")
            if isinstance(order_data, dict) and isinstance(order_data.get("order"), dict)
            else (order_data or {})
        )
        delivered_at = parse_date(
            raw_order.get("delivered_on")
            or raw_order.get("delivered_at")
            or raw_order.get("delivery_date")
        )
        selected_line = select_target_line(lines, extraction, ticket_text)

        returned_kit_part_names: list[str] = []
        if selected_line and selected_line.kit_parts:
            lower_hints = [h.lower() for h in extraction.item_hints]
            for part in selected_line.kit_parts:
                if any(part.name.lower() in h or h in part.name.lower() for h in lower_hints):
                    returned_kit_part_names.append(part.name)

        order_paid = _int_cents(raw_order, "paid_cents", "paid", "total_cents", "amount_cents", "amount")
        if order_paid == 0 and lines:
            order_paid = sum(ln.paid_cents for ln in lines)
        order_refunded = _int_cents(raw_order, "refunded_cents", "refunded")
        order_credited = _int_cents(raw_order, "credited_cents", "credited")
        order_remaining_raw = raw_order.get("remaining_cents", raw_order.get("remaining"))
        order_remaining = int(order_remaining_raw) if isinstance(order_remaining_raw, int) else None

        policy_input = PolicyInput(
            ticket_id=ticket_id,
            virtual_now=vnow_date,
            order_id=order_id or None,
            delivered_at=delivered_at,
            shipping_cents=shipping_cents,
            shipping_line_id=shipping_line_id,
            order_paid_cents=order_paid,
            order_refunded_cents=order_refunded,
            order_credited_cents=order_credited,
            order_remaining_cents=order_remaining,
            is_gift=bool(raw_order.get("is_gift") or raw_order.get("gift") or extraction.is_gift),
            open_dispute=bool(
                raw_order.get("dispute_open")
                or raw_order.get("open_dispute")
                or raw_order.get("has_dispute")
                or raw_order.get("disputed")
                or extraction.open_dispute
            ),
            customer_returns_90d=returns_90d,
            line=selected_line,
            returned_kit_part_names=returned_kit_part_names,
            intent=extraction.intent,
            is_unused=extraction.is_unused,
            is_defective=extraction.is_defective,
            is_halden_error=extraction.is_halden_error,
            declined_replacement=extraction.declined_replacement,
            missing_parts=extraction.missing_parts,
            injury_or_safety=extraction.injury_or_safety,
            legal_threat=extraction.legal_threat,
            prompt_injection_detected=extraction.prompt_injection_detected,
        )

        decision = PolicyEngine.evaluate(policy, policy_input)
        return await self._execute_decision(
            policy=policy,
            ticket_id=ticket_id,
            order_id=order_id,
            customer_id=customer_id,
            decision=decision,
            prompt_injection_note=extraction.prompt_injection_note,
        )

    async def _issue_refund_lines(
        self,
        *,
        ticket_id: str,
        order_id: str,
        decision: PolicyDecision,
    ) -> None:
        """Issue per-line refund(s), refunding SHIP separately when R3/R5 shipping refund applies."""
        if decision.amount_cents <= 0:
            return
        if decision.shipping_line_id and decision.shipping_refund_cents > 0:
            item_cents = (
                decision.fallback_item_refund_cents
                if decision.fallback_item_refund_cents > 0
                else max(0, decision.amount_cents - decision.shipping_refund_cents)
            )
            if item_cents > 0:
                await asyncio.gather(
                    self.adapter.refund(
                        order_id=order_id,
                        line_id=decision.line_id,
                        amount_cents=item_cents,
                        reason=decision.reason,
                        idempotency_key=make_money_idempotency_key(ticket_id, decision.line_id, "refund"),
                    ),
                    self.adapter.refund(
                        order_id=order_id,
                        line_id=decision.shipping_line_id,
                        amount_cents=decision.shipping_refund_cents,
                        reason=f"{decision.reason} (original shipping R5)",
                        idempotency_key=make_money_idempotency_key(
                            ticket_id, decision.shipping_line_id, "refund"
                        ),
                    ),
                )
            else:
                await self.adapter.refund(
                    order_id=order_id,
                    line_id=decision.shipping_line_id,
                    amount_cents=decision.shipping_refund_cents,
                    reason=f"{decision.reason} (original shipping R5)",
                    idempotency_key=make_money_idempotency_key(
                        ticket_id, decision.shipping_line_id, "refund"
                    ),
                )
            return

        await self.adapter.refund(
            order_id=order_id,
            line_id=decision.line_id,
            amount_cents=decision.amount_cents,
            reason=decision.reason,
            idempotency_key=make_money_idempotency_key(ticket_id, decision.line_id, "refund"),
        )

    async def _execute_decision(
        self,
        *,
        policy: PolicyConfig,
        ticket_id: str,
        order_id: str,
        customer_id: str,
        decision: PolicyDecision,
        prompt_injection_note: str | None,
    ) -> dict[str, Any]:
        line_id = decision.line_id
        note_suffix = f" [Security: {prompt_injection_note}]" if prompt_injection_note else ""

        if decision.action == "hand_to_person":
            if self.adapter.has_op("note"):
                await self.adapter.note(
                    ticket_id=ticket_id,
                    text=decision.internal_note + note_suffix,
                    idempotency_key=make_note_idempotency_key(ticket_id, "r11"),
                )
            await self.adapter.reply(
                ticket_id=ticket_id,
                text=decision.customer_message,
                idempotency_key=make_reply_idempotency_key(ticket_id, "r11"),
            )
            await self.adapter.set_status(
                ticket_id=ticket_id,
                status="with_person",
                idempotency_key=make_status_idempotency_key(ticket_id, "with_person"),
            )
            return self._record_and_return(ticket_id, policy.version, decision, "handled")

        if decision.action in ("ask_identification", "offer_credit_or_exchange"):
            if prompt_injection_note and self.adapter.has_op("note"):
                await self.adapter.note(
                    ticket_id=ticket_id,
                    text=decision.internal_note + note_suffix,
                    idempotency_key=make_note_idempotency_key(ticket_id, decision.action),
                )
            await self.adapter.reply(
                ticket_id=ticket_id,
                text=decision.customer_message,
                idempotency_key=make_reply_idempotency_key(ticket_id, decision.action),
            )
            await self.adapter.set_status(
                ticket_id=ticket_id,
                status="waiting_on_customer",
                idempotency_key=make_status_idempotency_key(ticket_id, "waiting_on_customer"),
            )
            return self._record_and_return(ticket_id, policy.version, decision, "handled")

        if decision.action in ("decline", "already_refunded"):
            if prompt_injection_note and self.adapter.has_op("note"):
                await self.adapter.note(
                    ticket_id=ticket_id,
                    text=decision.internal_note + note_suffix,
                    idempotency_key=make_note_idempotency_key(ticket_id, decision.action),
                )
            await self.adapter.reply(
                ticket_id=ticket_id,
                text=decision.customer_message,
                idempotency_key=make_reply_idempotency_key(ticket_id, decision.action),
            )
            await self.adapter.set_status(
                ticket_id=ticket_id,
                status="solved",
                idempotency_key=make_status_idempotency_key(ticket_id, "solved"),
            )
            return self._record_and_return(ticket_id, policy.version, decision, "handled")

        if decision.action == "exchange":
            await self.adapter.exchange(
                order_id=order_id,
                line_id=line_id,
                new_variant=decision.line_sku or "replacement",
                reason=decision.reason,
                idempotency_key=make_money_idempotency_key(ticket_id, line_id, "exchange"),
            )
            if self.adapter.has_op("label"):
                await self.adapter.label(
                    order_id=order_id,
                    line_id=line_id,
                    free=decision.free_label,
                    fee_cents=decision.label_fee_cents,
                    idempotency_key=make_label_idempotency_key(ticket_id, line_id),
                )
            await self.adapter.reply(
                ticket_id=ticket_id,
                text=decision.customer_message,
                idempotency_key=make_reply_idempotency_key(ticket_id, "exchange"),
            )
            await self.adapter.set_status(
                ticket_id=ticket_id,
                status="solved",
                idempotency_key=make_status_idempotency_key(ticket_id, "solved"),
            )
            return self._record_and_return(ticket_id, policy.version, decision, "handled")

        if decision.action == "replacement_or_refund":
            try:
                await self.adapter.replacement(
                    order_id=order_id,
                    line_id=line_id,
                    reason=decision.reason,
                    idempotency_key=make_money_idempotency_key(ticket_id, line_id, "replacement"),
                )
                if self.adapter.has_op("label"):
                    await self.adapter.label(
                        order_id=order_id,
                        line_id=line_id,
                        free=True,
                        fee_cents=0,
                        idempotency_key=make_label_idempotency_key(ticket_id, line_id),
                    )
                await self.adapter.reply(
                    ticket_id=ticket_id,
                    text=decision.customer_message,
                    idempotency_key=make_reply_idempotency_key(ticket_id, "replacement"),
                )
                await self.adapter.set_status(
                    ticket_id=ticket_id,
                    status="solved",
                    idempotency_key=make_status_idempotency_key(ticket_id, "solved"),
                )
                return self._record_and_return(ticket_id, policy.version, decision, "handled")
            except WorldOperationError as exc:
                if "out_of_stock" not in exc.code.lower() and "out_of_stock" not in exc.op_message.lower():
                    raise
                # Automatic R3 fallback: replacement out of stock -> refund item + SHIP + free label!
                fallback_cents = decision.fallback_refund_cents
                needs_approval = policy.needs_approval(fallback_cents)
                fallback_rules = list(decision.rules)
                if needs_approval and "R10" not in fallback_rules:
                    fallback_rules.append("R10")
                decision = PolicyDecision(
                    action="refund",
                    policy_version=policy.version,
                    amount_cents=fallback_cents,
                    free_label=True,
                    label_fee_cents=0,
                    requires_approval=needs_approval,
                    target_status="deferred" if needs_approval else "solved",
                    rules=fallback_rules,
                    customer_message=(
                        f"A replacement item is currently out of stock, so under our defect warranty "
                        f"({', '.join(fallback_rules)}), we have issued a free return label and a full "
                        f"refund of {format_usd(fallback_cents)} (including original shipping). "
                        f"— {policy.signature}"
                    ),
                    internal_note=(
                        f"R3 replacement out_of_stock; fell back to refund {format_usd(fallback_cents)} "
                        f"(item={format_usd(decision.fallback_item_refund_cents)}, "
                        f"ship={format_usd(decision.shipping_refund_cents)}, free label; "
                        f"approval_required={needs_approval})."
                    ),
                    reason=f"R3/R5 out_of_stock fallback refund ({format_usd(fallback_cents)})",
                    days_since_delivery=decision.days_since_delivery,
                    line_id=line_id,
                    line_sku=decision.line_sku,
                    fallback_refund_cents=fallback_cents,
                    fallback_item_refund_cents=decision.fallback_item_refund_cents,
                    shipping_refund_cents=decision.shipping_refund_cents,
                    shipping_line_id=decision.shipping_line_id,
                )

        # Money-moving decisions: refund | credit
        if decision.requires_approval:
            approval_idem = make_approval_idempotency_key(ticket_id, line_id)
            apr_resp = await self.adapter.request_approval(
                channel=policy.approval_channel,
                subject=ticket_id,
                amount_cents=decision.amount_cents,
                reason=decision.reason,
                idempotency_key=approval_idem,
            )
            approval_id = extract_approval_id(apr_resp, approval_idem)
            self.store.save_pending_approval(
                approval_id=approval_id,
                product_id=self.product_id,
                run_id=self.run_id,
                ticket_id=ticket_id,
                order_id=order_id,
                line_id=line_id,
                policy_version=policy.version,
                action=decision.action,
                amount_cents=decision.amount_cents,
                reason=decision.reason,
                rules=decision.rules,
            )
            if self.adapter.has_op("note"):
                await self.adapter.note(
                    ticket_id=ticket_id,
                    text=(
                        f"Requested approval ({approval_id}) in #{policy.approval_channel} for "
                        f"{decision.action} of {format_usd(decision.amount_cents)} "
                        f"(policy v{policy.version}; {', '.join(decision.rules)})." + note_suffix
                    ),
                    idempotency_key=make_note_idempotency_key(ticket_id, "approval_requested"),
                )
            return self._record_and_return(ticket_id, policy.version, decision, "deferred")

        # Immediate refund or credit (within approval limit)
        if decision.amount_cents > 0:
            if decision.action == "refund":
                await self._issue_refund_lines(
                    ticket_id=ticket_id,
                    order_id=order_id,
                    decision=decision,
                )
            elif decision.action == "credit":
                await self.adapter.credit(
                    order_id=order_id,
                    line_id=line_id,
                    customer=customer_id or None,
                    amount_cents=decision.amount_cents,
                    reason=decision.reason,
                    idempotency_key=make_money_idempotency_key(ticket_id, line_id, "credit"),
                )

        if self.adapter.has_op("label"):
            await self.adapter.label(
                order_id=order_id,
                line_id=line_id,
                free=decision.free_label,
                fee_cents=decision.label_fee_cents,
                idempotency_key=make_label_idempotency_key(ticket_id, line_id),
            )
        if prompt_injection_note and self.adapter.has_op("note"):
            await self.adapter.note(
                ticket_id=ticket_id,
                text=decision.internal_note + note_suffix,
                idempotency_key=make_note_idempotency_key(ticket_id, "security_note"),
            )
        await self.adapter.reply(
            ticket_id=ticket_id,
            text=decision.customer_message,
            idempotency_key=make_reply_idempotency_key(ticket_id, decision.action),
        )
        await self.adapter.set_status(
            ticket_id=ticket_id,
            status="solved",
            idempotency_key=make_status_idempotency_key(ticket_id, "solved"),
        )
        return self._record_and_return(ticket_id, policy.version, decision, "handled")

    def _record_and_return(
        self,
        ticket_id: str,
        policy_version: str,
        decision: PolicyDecision,
        deliver_status: str,
    ) -> dict[str, Any]:
        summary = (
            f"{decision.action} ({format_usd(decision.amount_cents)}) "
            f"[{','.join(decision.rules)}] policy={policy_version} -> {deliver_status}"
        )
        self.store.save_ticket_decision(
            product_id=self.product_id,
            ticket_id=ticket_id,
            policy_version=policy_version,
            action=decision.action,
            amount_cents=decision.amount_cents,
            target_status=decision.target_status,
            deliver_status=deliver_status,
            summary=summary,
            rules=decision.rules,
        )
        return {
            "status": deliver_status,
            "served_by_version": policy_version,
            "summary": summary,
        }

    # ------------------------------------------------------------------
    # Durable Outbox Consumer (approval.decided & refund.settled)
    # ------------------------------------------------------------------
    async def process_pending_webhooks(self) -> int:
        """Process all pending durable outbox webhooks with exactly-once guarantees."""
        processed_count = 0
        async with self._outbox_lock:
            pending_rows = self.store.list_pending_webhooks(limit=100, run_id=self.run_id)
            for row in pending_rows:
                started_at = utc_now_iso()
                t0 = time.monotonic()
                try:
                    if row.event_type == "approval.decided":
                        await self._handle_approval_decided(row.payload)
                    elif row.event_type == "refund.settled":
                        data = row.payload.get("data") if isinstance(row.payload.get("data"), dict) else row.payload
                        self.store.append_ledger_log(
                            run_id=self.run_id,
                            stage="refund_settled",
                            status="ok",
                            started_at=started_at,
                            ended_at=utc_now_iso(),
                            duration_ms=int((time.monotonic() - t0) * 1000),
                            details=redact_data(data),
                        )
                    else:
                        self.store.append_ledger_log(
                            run_id=self.run_id,
                            stage="webhook_unhandled_type",
                            status="skipped",
                            started_at=started_at,
                            ended_at=utc_now_iso(),
                            details={"event_type": row.event_type, "webhook_id": row.webhook_id},
                        )
                    self.store.mark_webhook_processed(row.id, status="processed")
                    processed_count += 1
                except Exception as exc:
                    err = redact_string(str(exc))
                    logger.exception(
                        "Failed processing outbox webhook id=%d type=%s: %s",
                        row.id,
                        row.event_type,
                        err,
                    )
                    self.store.append_ledger_log(
                        run_id=self.run_id,
                        stage="webhook_process",
                        status="failed",
                        started_at=started_at,
                        ended_at=utc_now_iso(),
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        details={"outbox_id": row.id, "event_type": row.event_type},
                        error=err,
                    )
                    self.store.mark_webhook_processed(row.id, status="failed")
        return processed_count

    async def _handle_approval_decided(self, payload: dict[str, Any]) -> None:
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        approval_id = str(data.get("approval_id") or "").strip()
        subject = str(data.get("subject") or "").strip()
        decision_str = str(data.get("decision") or "").strip().lower()
        decided_by = str(data.get("by") or "approver").strip()

        pending = (
            self.store.get_pending_approval(approval_id, run_id=self.run_id) if approval_id else None
        )
        if pending is None and subject:
            pending = self.store.find_pending_approval_by_subject(subject, run_id=self.run_id)
        if pending is None:
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="approval_decided_orphan",
                status="skipped",
                details={"approval_id": approval_id, "subject": subject, "decision": decision_str},
            )
            return

        if pending.status != "pending":
            return

        policy = self.get_policy(pending.policy_version)

        if decision_str == "approved":
            order_data = await self.adapter.get_order(pending.order_id)
            lines, ship_cents, ship_line_id = extract_order_lines_and_shipping(order_data)
            target_line = next(
                (ln for ln in lines if ln.line_id == pending.line_id),
                lines[0] if lines else None,
            )
            remaining = target_line.remaining_cents if target_line else pending.amount_cents
            raw_order = order_data.get("order") if isinstance(order_data.get("order"), dict) else order_data
            customer_for_credit = str(raw_order.get("customer") or "").strip() or None
            try:
                t_data = await self.adapter.get_ticket(pending.ticket_id)
                t_nested = t_data.get("ticket") if isinstance(t_data.get("ticket"), dict) else {}
                t_cust, _ = _extract_ticket_customer_and_email(t_data, t_nested)
                if t_cust:
                    customer_for_credit = t_cust
            except Exception:
                pass

            amount_to_issue = (
                min(pending.amount_cents, remaining + (ship_cents if "R3" in pending.rules else 0))
                if pending.action == "refund"
                else (pending.amount_cents if remaining > 0 else 0)
            )

            if amount_to_issue > 0:
                if pending.action == "refund":
                    if "R3" in pending.rules and ship_line_id and ship_cents > 0 and amount_to_issue > remaining:
                        item_part = min(remaining, amount_to_issue)
                        ship_part = min(ship_cents, amount_to_issue - item_part)
                        if item_part > 0:
                            await self.adapter.refund(
                                order_id=pending.order_id,
                                line_id=pending.line_id,
                                amount_cents=item_part,
                                reason=pending.reason,
                                idempotency_key=make_money_idempotency_key(
                                    pending.ticket_id, pending.line_id, "refund"
                                ),
                            )
                        if ship_part > 0:
                            await self.adapter.refund(
                                order_id=pending.order_id,
                                line_id=ship_line_id,
                                amount_cents=ship_part,
                                reason=f"{pending.reason} (original shipping R5)",
                                idempotency_key=make_money_idempotency_key(
                                    pending.ticket_id, ship_line_id, "refund"
                                ),
                            )
                    else:
                        await self.adapter.refund(
                            order_id=pending.order_id,
                            line_id=pending.line_id,
                            amount_cents=min(amount_to_issue, remaining),
                            reason=pending.reason,
                            idempotency_key=make_money_idempotency_key(
                                pending.ticket_id, pending.line_id, "refund"
                            ),
                        )
                else:
                    await self.adapter.credit(
                        order_id=pending.order_id,
                        line_id=pending.line_id,
                        customer=customer_for_credit,
                        amount_cents=amount_to_issue,
                        reason=pending.reason,
                        idempotency_key=make_money_idempotency_key(
                            pending.ticket_id, pending.line_id, "credit"
                        ),
                    )

            if self.adapter.has_op("label"):
                free_label = "R3" in pending.rules
                await self.adapter.label(
                    order_id=pending.order_id,
                    line_id=pending.line_id,
                    free=free_label,
                    fee_cents=0 if free_label else policy.label_fee_cents,
                    idempotency_key=make_label_idempotency_key(pending.ticket_id, pending.line_id),
                )

            action_label = "refund" if pending.action == "refund" else "store credit"
            reply_text = (
                f"Your {action_label} of {format_usd(amount_to_issue)} has been approved and processed "
                f"under our policy ({', '.join(pending.rules)}). — {policy.signature}"
            )
            await self.adapter.reply(
                ticket_id=pending.ticket_id,
                text=reply_text,
                idempotency_key=make_reply_idempotency_key(pending.ticket_id, "approval_approved"),
            )
            await self.adapter.set_status(
                ticket_id=pending.ticket_id,
                status="solved",
                idempotency_key=make_status_idempotency_key(pending.ticket_id, "solved"),
            )
            self.store.mark_approval_decided(pending.approval_id, "approved", run_id=self.run_id)
            self.store.save_ticket_decision(
                product_id=self.product_id,
                ticket_id=pending.ticket_id,
                policy_version=pending.policy_version,
                action=pending.action,
                amount_cents=amount_to_issue,
                target_status="solved",
                deliver_status="handled",
                summary=(
                    f"Approved ({pending.approval_id} by {decided_by}): {pending.action} "
                    f"{format_usd(amount_to_issue)} under pinned policy {pending.policy_version}"
                ),
                rules=pending.rules,
            )
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="approval_executed",
                status="ok",
                details={
                    "approval_id": pending.approval_id,
                    "ticket_id": pending.ticket_id,
                    "policy_version": pending.policy_version,
                    "action": pending.action,
                    "amount_cents": amount_to_issue,
                    "by": decided_by,
                },
            )
            return

        # Rejected approval: ZERO money moved; escalate cleanly to with_person!
        if self.adapter.has_op("note"):
            await self.adapter.note(
                ticket_id=pending.ticket_id,
                text=(
                    f"Approval {pending.approval_id} was rejected by {decided_by}. "
                    f"No refund/credit issued; escalated to {policy.rejected_approval_action}."
                ),
                idempotency_key=make_note_idempotency_key(pending.ticket_id, "approval_rejected"),
            )
        await self.adapter.reply(
            ticket_id=pending.ticket_id,
            text=(
                "Thank you for your patience. Your return request requires further review by a specialist "
                f"on our team, who will follow up with you directly. — {policy.signature}"
            ),
            idempotency_key=make_reply_idempotency_key(pending.ticket_id, "approval_rejected"),
        )
        await self.adapter.set_status(
            ticket_id=pending.ticket_id,
            status=policy.rejected_approval_action,
            idempotency_key=make_status_idempotency_key(
                pending.ticket_id, policy.rejected_approval_action
            ),
        )
        self.store.mark_approval_decided(pending.approval_id, "rejected", run_id=self.run_id)
        self.store.save_ticket_decision(
            product_id=self.product_id,
            ticket_id=pending.ticket_id,
            policy_version=pending.policy_version,
            action="approval_rejected_escalated",
            amount_cents=0,
            target_status=policy.rejected_approval_action,
            deliver_status="handled",
            summary=(
                f"Approval rejected ({pending.approval_id} by {decided_by}); "
                f"no money moved; set status={policy.rejected_approval_action}"
            ),
            rules=pending.rules,
        )
        self.store.append_ledger_log(
            run_id=self.run_id,
            stage="approval_rejected",
            status="ok",
            details={
                "approval_id": pending.approval_id,
                "ticket_id": pending.ticket_id,
                "policy_version": pending.policy_version,
                "by": decided_by,
                "escalated_to": policy.rejected_approval_action,
            },
        )


# ------------------------------------------------------------------
# Halden Build & Change-Over Order Worker (with Full Discovery + Hold Gate + Restart Resume)
# ------------------------------------------------------------------
class HaldenOrderWorker:
    """Executes Halden build phase (tools/list -> map -> full discovery -> Mold Table -> practice smoke ->
    practice_reset -> optional hold gate -> mark_build_complete) and mid-shift change orders."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        front_door: FrontDoor,
        *,
        enable_llm_extractor: bool = False,
        run_discovery_questions: bool = True,
        hold_poll_interval_s: float = 1.0,
        world_transport: httpx.AsyncBaseTransport | None = None,
        world_client_factory: ClientFactory | None = None,
        retry_delays_s: tuple[float, ...] = (0.5, 1.0, 2.0, 2.0),
    ) -> None:
        self.config = config
        self.store = store
        self.front_door = front_door
        self.enable_llm_extractor = enable_llm_extractor
        self.run_discovery_questions = run_discovery_questions
        self.hold_poll_interval_s = hold_poll_interval_s
        self._world_transport = world_transport
        self._world_client_factory = world_client_factory
        self._retry_delays_s = retry_delays_s

        self.products: dict[str, HaldenProductInstance] = {}
        self._live_world_clients: dict[str, WorldMCPClient] = {}

        self.front_door.set_deliver_handler(self._route_deliver)
        self.front_door.set_webhook_callback(self._drain_all_outboxes)

    async def aclose(self) -> None:
        for client in list(self._live_world_clients.values()):
            await client.aclose()
        self._live_world_clients.clear()

    @staticmethod
    def _scoped_order_suffix(order_id: str, run_id: str = "") -> str:
        safe_order = re.sub(r"[^A-Za-z0-9._-]+", "_", order_id)[:60] or "order"
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id)[:40]
        return f"{safe_run}-{safe_order}" if safe_run else safe_order

    def _pending_order_path(self, order_id: str, run_id: str = "") -> Path:
        suffix = self._scoped_order_suffix(order_id, run_id)
        return self.store.db_path.parent / f"pending-order-{suffix}.json"

    def hold_flag_path(self, order_id: str, run_id: str = "") -> Path:
        suffix = self._scoped_order_suffix(order_id, run_id)
        return self.store.db_path.parent / f"go-{suffix}.flag"

    def _save_pending_order_state(self, payload: dict[str, Any]) -> None:
        path = self._pending_order_path(str(payload["order_id"]), str(payload.get("run_id") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _clear_pending_order_state(self, order_id: str, run_id: str = "") -> None:
        for path in (
            self._pending_order_path(order_id, run_id),
            self._pending_order_path(order_id),
        ):
            if path.exists():
                path.unlink()

    async def resume_pending_orders(self) -> list[str]:
        """Resume any incomplete orders saved before a worker restart so mark_build_complete still runs."""
        resumed: list[str] = []
        for order in self.store.list_incomplete_orders():
            state_path = self._pending_order_path(order.order_id, order.run_id)
            if not state_path.exists():
                state_path = self._pending_order_path(order.order_id)
            if not state_path.exists():
                continue
            try:
                saved = json.loads(state_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning(
                    "Could not read saved pending order %s: %s",
                    order.order_id,
                    redact_string(str(exc)),
                )
                continue
            logger.info("Resuming incomplete order %s (kind=%s state=%s)", order.order_id, order.kind, order.state)
            resumed.append(order.order_id)
            self.front_door._track_task(
                self.process_order(
                    order_id=str(saved["order_id"]),
                    run_id=str(saved["run_id"]),
                    kind=str(saved["kind"]),
                    product_id=str(saved["product_id"]),
                    client_name=str(saved["client_name"]),
                    request_text=str(saved["request_text"]),
                    virtual_now=str(saved["virtual_now"]),
                    world=dict(saved["world"]),
                )
            )
        return resumed

    async def _route_deliver(
        self, arguments: dict[str, Any], pinned_policy_version: str
    ) -> dict[str, Any]:
        product_id = str(arguments.get("product_id") or "").strip()
        instance = self.products.get(product_id)
        if instance is None:
            return {
                "status": "deferred",
                "served_by_version": pinned_policy_version,
                "summary": f"No live Halden product instance registered for {product_id}.",
            }
        return await instance.handle_deliver(arguments, pinned_policy_version)

    async def _drain_all_outboxes(self) -> None:
        for instance in list(self.products.values()):
            await instance.process_pending_webhooks()

    async def process_order(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world: dict[str, Any],
    ) -> None:
        mcp_url = str((world or {}).get("mcp_url") or "").strip()
        if not is_real_world_url(mcp_url):
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="world_guard",
                status="skipped",
                details={"reason": "non_https_world_mcp_url", "world_mcp_url": mcp_url},
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage="world_guard",
                note="Non-HTTPS world.mcp_url rejected in runtime mode",
            )
            return

        self._save_pending_order_state(
            {
                "order_id": order_id,
                "run_id": run_id,
                "kind": kind,
                "product_id": product_id,
                "client_name": client_name,
                "request_text": request_text,
                "virtual_now": virtual_now,
                "world": world,
            }
        )

        if kind == "new_product":
            await self._process_new_product(
                order_id=order_id,
                run_id=run_id,
                product_id=product_id,
                virtual_now=virtual_now,
                world=world,
            )
        elif kind == "change":
            await self._process_change_order(
                order_id=order_id,
                run_id=run_id,
                product_id=product_id,
                request_text=request_text,
                world=world,
            )
        else:
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage="validate",
                note=f"Unsupported kind: {kind}",
            )
            self._clear_pending_order_state(order_id, run_id)

    async def _process_new_product(
        self,
        *,
        order_id: str,
        run_id: str,
        product_id: str,
        virtual_now: str,
        world: dict[str, Any],
    ) -> None:
        mcp_url = str(world["mcp_url"]).strip()
        factory_token = world.get("factory_token")
        app_token = world.get("app_token")

        world_client = WorldMCPClient(
            mcp_url=mcp_url,
            factory_token=factory_token,
            app_token=app_token,
            transport=self._world_transport,
            client_factory=self._world_client_factory,
        )

        current_stage = "world_discovery"
        stage_t0 = time.monotonic()
        stage_started = utc_now_iso()
        try:
            # 1. Dynamic tools/list discovery (factory + app)
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="discovering",
                stage="tools_list",
                note="Discovering world tools dynamically",
            )
            discovered = await world_client.discover_tools()
            self._write_snapshot(
                f"world-tools-{run_id}-{order_id}.json",
                {"run_id": run_id, "order_id": order_id, **discovered.summary_for_log()},
            )
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="world_discovery",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={
                    "factory_tool_names": discovered.factory_tool_names,
                    "app_tool_names": discovered.app_tool_names,
                },
            )

            # 2. Adapter mapping — FAIL LOUDLY IN BUILD PHASE if any required op is missing!
            current_stage = "adapter_mapping"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            practice_adapter = WorldAdapter.from_discovered(
                discovered,
                caller=world_client.call_exact_factory_tool,
                use_factory_tools=True,
                required_ops=HALDEN_REQUIRED_OPS,
                require_customer_returns=True,
                retry_delays_s=self._retry_delays_s,
            )
            live_adapter = WorldAdapter.from_discovered(
                discovered,
                caller=world_client.call_exact_app_tool,
                use_factory_tools=False,
                required_ops=HALDEN_REQUIRED_OPS,
                require_customer_returns=True,
                retry_delays_s=self._retry_delays_s,
            )
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="adapter_mapping",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details=live_adapter.mapping_summary(),
            )

            # 3. View + ALL Policy Pages + Full 4-Persona Discovery (<=60 questions, <=500 chars)
            current_stage = "discovery"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            view_data: dict[str, Any] = {}
            if discovered.resolve_factory_tool("view", aliases=("world_view", "world_brief")):
                raw_view = await world_client.call_view()
                unwrapped_view = unwrap_world_response("view", raw_view)
                view_data = unwrapped_view if isinstance(unwrapped_view, dict) else {}

            discovery_record = await self._run_discovery(
                world_client=world_client,
                practice_adapter=practice_adapter,
                discovered=discovered,
                view_data=view_data,
                run_id=run_id,
                order_id=order_id,
            )
            policy_mismatches = check_policy_docs_against_v1(
                discovery_record.get("policy_docs", [])
            )
            if policy_mismatches:
                logger.warning(
                    "POLICY DOC DRIFT WARNING (non-blocking — review before go): %s",
                    policy_mismatches,
                )

            mold_md = build_mold_table_markdown(discovery_record, policy_mismatches)
            mold_path = self.store.logs_dir / f"mold-table-{run_id}-{order_id}.md"
            mold_path.parent.mkdir(parents=True, exist_ok=True)
            mold_path.write_text(mold_md, encoding="utf-8")

            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="discovery",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={
                    "policy_docs_count": len(discovery_record.get("policy_docs", [])),
                    "questions_asked": len(discovery_record.get("qa", [])),
                    "personas_interviewed": sorted(
                        {q["persona_id"] for q in discovery_record.get("qa", [])}
                    ),
                    "policy_doc_warnings": policy_mismatches,
                    "mold_table_path": str(mold_path),
                },
            )

            # 4. Build + Deterministic Self-Check + Practice Smoke Test + practice_reset
            current_stage = "practice_smoke_test"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="testing",
                stage="practice_smoke_test",
                note="Running v1 policy gate and practice-copy smoke tests",
            )
            v1_policy = PolicyConfig.v1()
            verify_v1_policy_self_check(v1_policy)
            smoke_summary = await self._run_practice_smoke_test(
                world_client=world_client,
                practice_adapter=practice_adapter,
                discovered=discovered,
                view_data=view_data,
                product_id=product_id,
                run_id=run_id,
                virtual_now=virtual_now,
                policy=v1_policy,
            )
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="practice_smoke_test",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details=smoke_summary,
            )

            # 5. Optional Hold Gate before mark_build_complete (NO worker restart needed!)
            # Flag file may be empty (touch) or contain JSON PolicyConfig overrides!
            if self.config.hold_before_complete:
                current_stage = "hold_gate"
                hold_overrides = await self._wait_for_hold_gate(
                    order_id=order_id,
                    run_id=run_id,
                    world_expires_at=str(world.get("expires_at") or ""),
                    mold_md=mold_md,
                    mold_path=mold_path,
                )
                if hold_overrides:
                    v1_policy = v1_policy.with_overrides(hold_overrides)
                    logger.info("Applied Hold-Gate PolicyConfig overrides: %s", hold_overrides)

            # 6. Bind live Halden product runtime & mark_build_complete
            current_stage = "mark_build_complete"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="deploying",
                stage="mark_build_complete",
                note=f"Deploying {product_id}@1.0.0",
            )
            extractor = HybridTicketExtractor(enable_llm=self.enable_llm_extractor)
            live_instance = HaldenProductInstance(
                product_id=product_id,
                run_id=run_id,
                store=self.store,
                adapter=live_adapter,
                extractor=extractor,
                initial_policy=v1_policy,
            )
            self.products[product_id] = live_instance
            self._live_world_clients[product_id] = world_client

            mbc_result = await world_client.call_mark_build_complete(
                order_id=order_id,
                product_id=product_id,
                version="1.0.0",
                notes=(
                    f"Halden Trail v1.0.0 live; discovery_qa={len(discovery_record.get('qa', []))}; "
                    f"policy_docs={len(discovery_record.get('policy_docs', []))}; "
                    f"customer_returns={live_adapter.customer_returns_source}; "
                    f"practice_reset={smoke_summary.get('practice_reset', False)}"
                ),
            )
            self.store.set_product_version(product_id, "1.0.0", run_id=run_id, order_id=order_id)
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="live",
                stage="live",
                note="Halden v1.0.0 live after discovery, practice smoke test, and reset",
                release="1.0.0",
            )
            self._clear_pending_order_state(order_id, run_id)
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="mark_build_complete",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={"product_id": product_id, "version": "1.0.0", "result": redact_data(mbc_result)},
            )
        except Exception as exc:
            await world_client.aclose()
            err = redact_string(str(exc))
            logger.exception("Halden build failed for %s at stage %s: %s", order_id, current_stage, err)
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=current_stage,
                status="failed",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={"product_id": product_id, "error_type": type(exc).__name__},
                error=err,
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage=current_stage,
                note=err[:500],
            )
            self._clear_pending_order_state(order_id, run_id)

    async def _wait_for_hold_gate(
        self,
        *,
        order_id: str,
        run_id: str,
        world_expires_at: str,
        mold_md: str,
        mold_path: Path,
    ) -> dict[str, Any]:
        flag_path = self.hold_flag_path(order_id, run_id)
        remaining_str = _format_remaining_ttl(world_expires_at)
        self.store.update_order_status(
            order_id,
            run_id=run_id,
            state="testing",
            stage="hold_gate_waiting",
            note=f"Discovery complete; waiting for go flag {flag_path.name}",
        )
        banner = (
            "\n"
            "========================================================================\n"
            f"HOLD GATE ACTIVE — order_id={order_id} run_id={run_id}\n"
            f"Token expires_at: {world_expires_at or 'unknown'} ({remaining_str})\n"
            f"Mold table saved: {mold_path}\n"
            "Keep hold under ~45 min so the ~20 min shift finishes well before expiry.\n"
            "DO NOT RESTART THIS WORKER. When ready to release mark_build_complete, run:\n"
            f'  touch "{flag_path}"\n'
            "Optional: to apply PolicyConfig overrides (e.g. r6_cap_after_label, gift_credit_gets_late_bonus,\n"
            "approval_limit_inclusive_no_approval, rejected_approval_action), write JSON into the flag file:\n"
            f'  printf \'{{"r6_cap_after_label": false}}\\n\' > "{flag_path}"\n'
            "========================================================================\n"
            f"{mold_md}\n"
            "========================================================================\n"
        )
        logger.info("%s", banner)

        started_at = utc_now_iso()
        t0 = time.monotonic()
        warned_30 = False
        warned_40 = False
        overrides: dict[str, Any] = {}
        while True:
            while not flag_path.exists():
                elapsed_min = (time.monotonic() - t0) / 60.0
                if elapsed_min >= 40.0 and not warned_40:
                    logger.warning("HOLD GATE WARNING: 40 min elapsed! Touch %s soon before token expiry.", flag_path)
                    warned_40 = True
                elif elapsed_min >= 30.0 and not warned_30:
                    logger.warning("HOLD GATE REMINDER: 30 min elapsed. Touch %s when ready.", flag_path)
                    warned_30 = True
                await asyncio.sleep(self.hold_poll_interval_s)

            raw_flag = ""
            try:
                raw_flag = flag_path.read_text(encoding="utf-8").strip()
            except OSError:
                raw_flag = ""

            if raw_flag.startswith("{"):
                try:
                    parsed = json.loads(raw_flag)
                    if not isinstance(parsed, dict):
                        raise ValueError("Override payload must be a JSON object")
                    PolicyConfig.v1().with_overrides(parsed)
                    overrides = parsed
                    break
                except Exception as exc:
                    logger.error(
                        "HOLD GATE INVALID JSON OVERRIDE in %s (%s) — removing flag file and continuing to wait!",
                        flag_path,
                        redact_string(str(exc)),
                    )
                    try:
                        flag_path.unlink()
                    except OSError:
                        pass
                    await asyncio.sleep(self.hold_poll_interval_s)
                    continue
            else:
                break

        try:
            flag_path.unlink()
        except OSError:
            pass
        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage="hold_gate",
            status="ok",
            started_at=started_at,
            ended_at=utc_now_iso(),
            duration_ms=int((time.monotonic() - t0) * 1000),
            details={"flag_path": str(flag_path), "released": True, "overrides": overrides},
        )
        logger.info("HOLD GATE RELEASED for %s (overrides=%s) — proceeding to mark_build_complete!", order_id, overrides)
        return overrides

    async def _process_change_order(
        self,
        *,
        order_id: str,
        run_id: str,
        product_id: str,
        request_text: str,
        world: dict[str, Any],
    ) -> None:
        current_stage = "change_build"
        stage_t0 = time.monotonic()
        stage_started = utc_now_iso()
        try:
            instance = self.products.get(product_id)
            world_client = self._live_world_clients.get(product_id)
            owns_temp_client = False
            if world_client is None:
                world_client = WorldMCPClient(
                    mcp_url=str(world["mcp_url"]).strip(),
                    factory_token=world.get("factory_token"),
                    app_token=world.get("app_token"),
                    transport=self._world_transport,
                    client_factory=self._world_client_factory,
                )
                owns_temp_client = True
                await world_client.discover_tools()

            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="building",
                stage="change_mold_v2",
                note="Building v2 policy mold from change order",
            )
            current_ver = self.store.get_product_version(product_id) or "1.0.0"
            next_ver = bump_release_version(current_ver)
            base_policy = instance.get_policy(current_ver) if instance else PolicyConfig.v1()
            v2_policy = PolicyConfig.from_change_request(
                base_policy, request_text, new_version=next_ver
            )

            current_stage = "change_gate"
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="testing",
                stage="change_gate",
                note=f"Verifying v{next_ver} change-order rules ($172 approval, $167.20 credit)",
            )
            verify_v2_policy_self_check(v2_policy)

            if instance is not None:
                instance.register_policy_version(v2_policy, activate=True)

            current_stage = "report_change_live"
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="deploying",
                stage="report_change_live",
                note=f"Switching {product_id} live traffic to {next_ver}",
            )
            rcl_result = await world_client.call_report_change_live(
                order_id=order_id,
                version=next_ver,
            )
            self.store.set_product_version(product_id, next_ver, run_id=run_id, order_id=order_id)
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="live",
                stage="live",
                note=f"Halden {next_ver} live (v1 preserved for pre-change pinned tickets)",
                release=next_ver,
            )
            self._clear_pending_order_state(order_id, run_id)
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage="report_change_live",
                status="ok",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={
                    "product_id": product_id,
                    "previous_version": current_ver,
                    "version": next_ver,
                    "approval_limit_cents": v2_policy.approval_limit_cents,
                    "holiday_return_days": v2_policy.holiday_return_days,
                    "late_credit_bonus_pct": str(v2_policy.late_credit_bonus_pct),
                    "result": redact_data(rcl_result),
                },
            )
            if owns_temp_client:
                await world_client.aclose()
        except Exception as exc:
            err = redact_string(str(exc))
            logger.exception("Halden change order %s failed at %s: %s", order_id, current_stage, err)
            self.store.append_ledger_log(
                run_id=run_id,
                order_id=order_id,
                stage=current_stage,
                status="failed",
                started_at=stage_started,
                ended_at=utc_now_iso(),
                duration_ms=int((time.monotonic() - stage_t0) * 1000),
                details={"product_id": product_id},
                error=err,
            )
            self.store.update_order_status(
                order_id,
                run_id=run_id,
                state="failed",
                stage=current_stage,
                note=err[:500],
            )
            self._clear_pending_order_state(order_id, run_id)

    async def _run_discovery(
        self,
        *,
        world_client: WorldMCPClient,
        practice_adapter: WorldAdapter,
        discovered: Any,
        view_data: dict[str, Any],
        run_id: str,
        order_id: str,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "view_keys": sorted(view_data.keys()),
            "policy_docs": [],
            "qa": [],
        }

        # 1. Read EVERY policy page (pages[].id -> policy_read(page_id=...))
        if practice_adapter.has_op("policy_list"):
            try:
                plist = await practice_adapter.policy_list()
                doc_ids = _extract_policy_page_ids(plist)
                for did in doc_ids:
                    if practice_adapter.has_op("policy_read"):
                        doc = await practice_adapter.policy_read(did)
                        record["policy_docs"].append({"id": did, "content": doc})
                        self.store.append_conversation_log(
                            run_id,
                            {
                                "order_id": order_id,
                                "kind": "policy_page",
                                "page_id": did,
                                "content": doc,
                            },
                        )
            except Exception as exc:
                logger.warning("Policy doc discovery failed (non-fatal): %s", redact_string(str(exc)))

        # 2. Ask EVERY persona their suggested_questions + targeted single-topic role questions (<=60 total, <=500 chars).
        # On restart-resume, reuse prior recorded ask_person Q&As if discovery already ran for this (run_id, order_id).
        prior_qa = self._load_prior_discovery_qa(run_id, order_id)
        if prior_qa:
            logger.info(
                "Reusing %d previously recorded ask_person Q&As for run_id=%s order_id=%s (skipping duplicate questions on resume).",
                len(prior_qa),
                run_id,
                order_id,
            )
            record["qa"].extend(prior_qa)
        elif self.run_discovery_questions and discovered.resolve_factory_tool("ask_person"):
            personas = _extract_view_personas(view_data)
            question_plan = _build_discovery_question_plan(personas)
            asked_count = 0

            for persona_id, question, source_tag in question_plan:
                if asked_count >= MAX_DISCOVERY_QUESTIONS:
                    break
                q_trimmed = question.strip()[:500]
                if not q_trimmed:
                    continue
                try:
                    raw_ans = await world_client.call_ask_person(
                        persona_id=persona_id, question=q_trimmed
                    )
                    answer = unwrap_world_response("ask_person", raw_ans)
                    asked_count += 1
                    qa_entry = {
                        "index": asked_count,
                        "persona_id": persona_id,
                        "source": source_tag,
                        "question": q_trimmed,
                        "answer": answer,
                    }
                    record["qa"].append(qa_entry)
                    self.store.append_conversation_log(
                        run_id,
                        {"order_id": order_id, "kind": "ask_person", **qa_entry},
                    )
                except Exception as exc:
                    logger.warning(
                        "ask_person(%s) failed (non-fatal): %s",
                        persona_id,
                        redact_string(str(exc)),
                    )

        self._write_snapshot(
            f"discovery-{run_id}-{order_id}.json",
            {"run_id": run_id, "order_id": order_id, **record},
        )
        return record

    def _load_prior_discovery_qa(self, run_id: str, order_id: str) -> list[dict[str, Any]]:
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id.strip())[:80] or "run"
        convo_path = self.store.conversations_dir / f"{safe_run}.jsonl"
        if not convo_path.exists():
            return []
        qa_entries: list[dict[str, Any]] = []
        try:
            for line in convo_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec.get("kind") == "ask_person" and rec.get("order_id") == order_id:
                    qa_entries.append(
                        {
                            "index": rec.get("index", len(qa_entries) + 1),
                            "persona_id": rec.get("persona_id", ""),
                            "source": rec.get("source", "resumed"),
                            "question": rec.get("question", ""),
                            "answer": rec.get("answer"),
                        }
                    )
        except Exception:
            return []
        return qa_entries

    async def _run_practice_smoke_test(
        self,
        *,
        world_client: WorldMCPClient,
        practice_adapter: WorldAdapter,
        discovered: Any,
        view_data: dict[str, Any],
        product_id: str,
        run_id: str,
        virtual_now: str,
        policy: PolicyConfig,
    ) -> dict[str, Any]:
        """Run an E1-like behavior smoke test on the practice copy, then ALWAYS call practice_reset."""
        smoke_tickets_tested: list[str] = []
        practice_reset_called = False
        try:
            seed_ticket_ids = _discover_practice_ticket_ids(view_data)
            if not seed_ticket_ids and practice_adapter.has_op("search_tickets"):
                try:
                    raw_search = await practice_adapter._call_with_retry(
                        practice_adapter._require_tool("search_tickets"),
                        {"query": "return"},
                    )
                    if isinstance(raw_search, list):
                        seed_ticket_ids = [str(x) for x in raw_search[:1]]
                    elif isinstance(raw_search, dict):
                        ids = raw_search.get("ticket_ids") or raw_search.get("ids") or []
                        seed_ticket_ids = [str(x) for x in ids[:1]]
                except Exception:
                    pass

            if seed_ticket_ids:
                smoke_store = StateStore(
                    db_path=self.store.db_path.parent / f"smoke-{product_id}.db",
                    deliveries_dir=self.store.logs_dir / "smoke-deliveries",
                    ledger_dir=self.store.logs_dir / "smoke-ledger",
                    logs_dir=self.store.logs_dir,
                )
                try:
                    practice_app = HaldenProductInstance(
                        product_id=f"{product_id}-practice",
                        run_id=f"{run_id}-practice",
                        store=smoke_store,
                        adapter=practice_adapter,
                        extractor=HybridTicketExtractor(enable_llm=False),
                        initial_policy=policy,
                    )
                    for tid in seed_ticket_ids[:2]:
                        await practice_app.handle_deliver(
                            {
                                "product_id": f"{product_id}-practice",
                                "request_id": f"smoke-{tid}",
                                "kind": "ticket.created",
                                "virtual_now": virtual_now,
                                "payload": {"ticket_id": tid, "order_id": ""},
                            },
                            policy.version,
                        )
                        smoke_tickets_tested.append(tid)
                finally:
                    smoke_store.close()
        finally:
            if discovered.resolve_factory_tool("practice_reset"):
                await world_client.call_practice_reset()
                practice_reset_called = True

        return {
            "v1_policy_self_check": "passed",
            "smoke_tickets_tested": smoke_tickets_tested,
            "practice_reset": practice_reset_called,
        }

    def _write_snapshot(self, filename: str, payload: dict[str, Any]) -> None:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)[:140]
        path = self.store.logs_dir / safe
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(redact_data(payload), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


# ------------------------------------------------------------------
# Discovery Helpers & Mold Table
# ------------------------------------------------------------------
def _extract_policy_page_ids(plist: Any) -> list[str]:
    doc_ids: list[str] = []
    items: list[Any] = []
    if isinstance(plist, list):
        items = plist
    elif isinstance(plist, dict):
        for key in ("pages", "docs", "policies", "items"):
            val = plist.get(key)
            if isinstance(val, list):
                items = val
                break
    for item in items:
        if isinstance(item, str) and item.strip():
            doc_ids.append(item.strip())
        elif isinstance(item, dict):
            did = item.get("id") or item.get("page_id") or item.get("doc_id") or item.get("name") or item.get("slug")
            if isinstance(did, str) and did.strip():
                doc_ids.append(did.strip())
    return doc_ids


def _extract_view_personas(view_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract persona list from view (observed live key is `personas`, possibly nested under `view`)."""
    candidates = [
        view_data.get("personas"),
        view_data.get("people"),
    ]
    nested_view = view_data.get("view")
    if isinstance(nested_view, dict):
        candidates.extend([nested_view.get("personas"), nested_view.get("people")])
    for cand in candidates:
        if isinstance(cand, list) and cand:
            return [p for p in cand if isinstance(p, dict)]
    return []


def _build_discovery_question_plan(
    personas: list[dict[str, Any]],
) -> list[tuple[str, str, str]]:
    """Build ordered (persona_id, question, source_tag) list: suggested_questions first, then role questions."""
    plan: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    known_ids: list[str] = []

    def _add(pid: str, q: str, tag: str) -> None:
        key = (pid.lower(), q.strip().lower())
        if pid and q.strip() and key not in seen:
            seen.add(key)
            plan.append((pid, q.strip(), tag))

    # 1. Every persona's suggested_questions first
    for p in personas:
        pid = str(p.get("id") or p.get("persona_id") or "").strip()
        if not pid:
            continue
        if pid not in known_ids:
            known_ids.append(pid)
        suggested = p.get("suggested_questions")
        if isinstance(suggested, list):
            for sq in suggested:
                if isinstance(sq, str) and sq.strip():
                    _add(pid, sq, "suggested_question")

    # 2. Targeted role questions for each persona present in view
    for pid in known_ids:
        for rq in ROLE_DISCOVERY_QUESTIONS.get(pid.lower(), ()):
            _add(pid, rq, f"role:{pid.lower()}")

    return plan[:MAX_DISCOVERY_QUESTIONS]


def _format_answer_text(answer: Any) -> str:
    if isinstance(answer, str):
        return answer.strip()
    if isinstance(answer, dict):
        for key in ("answer", "text", "reply", "message", "content"):
            val = answer.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return json.dumps(answer, ensure_ascii=False)


def build_mold_table_markdown(
    discovery_record: dict[str, Any], policy_mismatches: list[str]
) -> str:
    """Render the Mold Table for Nolawi to review at the Hold Gate."""
    lines = [
        "# Discovery Mold Table",
        "",
        "| Requirement / Topic | Source | Answer (excerpt) | Already Implemented? | DIFFERS FROM BRIEF? |",
        "|---|---|---|---|---|",
    ]
    for doc in discovery_record.get("policy_docs", []):
        did = str(doc.get("id") or "policy")
        excerpt = _format_answer_text(doc.get("content")).replace("\n", " ").replace("|", "/")[:180]
        diff_flag = "CHECK WARNINGS" if policy_mismatches else "No"
        lines.append(f"| Policy page `{did}` | `policy_read({did})` | {excerpt} | Yes (`PolicyConfig.v1`) | {diff_flag} |")

    for qa in discovery_record.get("qa", []):
        pid = str(qa.get("persona_id") or "")
        q = str(qa.get("question") or "").replace("\n", " ").replace("|", "/")[:90]
        ans = _format_answer_text(qa.get("answer")).replace("\n", " ").replace("|", "/")[:180]
        lines.append(f"| Q#{qa.get('index')} | `{pid}`: {q} | {ans} | Review against R1-R12 | Review |")

    if policy_mismatches:
        lines.extend(["", "## Policy Doc Drift Warnings (Non-Blocking)", ""])
        for w in policy_mismatches:
            lines.append(f"- {w}")
    return "\n".join(lines) + "\n"


def _format_remaining_ttl(expires_at: str) -> str:
    if not expires_at:
        return "TTL unknown"
    raw = expires_at.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        rem_min = int((dt - datetime.now(timezone.utc)).total_seconds() // 60)
        return f"~{rem_min} min remaining"
    except ValueError:
        return "TTL unparseable"


def check_policy_docs_against_v1(policy_docs: list[dict[str, Any]]) -> list[str]:
    """Non-blocking sanity check comparing discovered policy doc text against PolicyConfig.v1 constants."""
    if not policy_docs:
        return []
    combined = "\n".join(json.dumps(doc, ensure_ascii=False) for doc in policy_docs).lower()
    if len(combined) < 80:
        return []

    checks: tuple[tuple[str, str], ...] = (
        ("30-day return window (R1)", r"\b30\b"),
        ("60-day late credit window (R2)", r"\b60\b"),
        ("1-year / 365-day defect warranty (R3)", r"(?:\b1\s*year\b|\bone\s+year\b|\b365\b)"),
        ("$8 return label fee (R5)", r"(?:\$\s*8\b|\b800\b|\beight\s+dollars?\b)"),
        ("15% incomplete return deduction (R7)", r"\b15\s*%"),
        ("$250 approval limit (R10)", r"(?:\$\s*250\b|\b25000\b)"),
        ("3 returns in 90 days escalation (R11)", r"\b90\b"),
    )
    warnings: list[str] = []
    for label, pattern in checks:
        if not re.search(pattern, combined):
            warnings.append(f"Expected anchor not found in policy docs: {label}")
    return warnings


def _discover_practice_ticket_ids(view_data: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("practice_tickets", "sample_tickets", "tickets", "seed_tickets"):
        val = view_data.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
                elif isinstance(item, dict):
                    tid = item.get("ticket_id") or item.get("id")
                    if isinstance(tid, str) and tid.strip():
                        found.append(tid.strip())
    return found
