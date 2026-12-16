"""Halden Trail Product Runtime, Durable Webhook Outbox Consumer, and Build-Phase Order Worker."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date
from typing import Any

import httpx

from harness.config import HarnessConfig
from harness.contract_worker import bump_release_version
from harness.extractor import HybridTicketExtractor, TicketExtraction
from harness.front_door import FrontDoor
from harness.policy_engine import (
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
    MissingWorldOperationsError,
    WorldAdapter,
    WorldOperationError,
    extract_ticket_text,
)
from harness.world_client import ClientFactory, WorldMCPClient, is_real_world_url

logger = logging.getLogger(__name__)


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
# Order & Ticket Payload Normalization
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


def normalize_order_lines(order_data: dict[str, Any]) -> list[OrderLineInput]:
    """Extract normalized OrderLineInputs from payments_get_order / payments_get payloads."""
    raw_order = order_data.get("order") if isinstance(order_data.get("order"), dict) else order_data
    raw_lines = None
    for key in ("lines", "items", "line_items"):
        if isinstance(raw_order.get(key), list) and raw_order[key]:
            raw_lines = raw_order[key]
            break

    lines: list[OrderLineInput] = []
    if raw_lines:
        for idx, item in enumerate(raw_lines):
            if not isinstance(item, dict):
                continue
            lid = str(item.get("line_id") or item.get("id") or f"line-{idx + 1}")
            name = str(item.get("name") or item.get("title") or item.get("sku") or f"item-{idx + 1}")
            paid = _int_cents(item, "paid_cents", "paid", "price_cents", "price", "amount_cents", "amount")
            refunded = _int_cents(item, "refunded_cents", "refunded", "already_refunded_cents", "already_refunded")
            credited = _int_cents(item, "credited_cents", "credited", "already_credited_cents")
            raw_rem = item.get("remaining_cents", item.get("remaining"))
            explicit_rem = int(raw_rem) if isinstance(raw_rem, int) and not isinstance(raw_rem, bool) else None
            final_sale = bool(item.get("final_sale") or item.get("is_final_sale"))
            in_stock = bool(item.get("in_stock", True))

            kit_parts: list[KitPart] = []
            raw_parts = item.get("kit_parts") or item.get("components") or item.get("parts")
            if isinstance(raw_parts, list):
                for p in raw_parts:
                    if isinstance(p, dict):
                        pname = str(p.get("name") or p.get("title") or "").strip()
                        pprice = _int_cents(p, "list_price_cents", "list_price", "price_cents", "price")
                        if pname and pprice > 0:
                            kit_parts.append(KitPart(name=pname, list_price_cents=pprice))

            lines.append(
                OrderLineInput(
                    line_id=lid,
                    name=name,
                    paid_cents=paid,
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
        lines.append(
            OrderLineInput(
                line_id=oid,
                name=str(raw_order.get("item_name") or raw_order.get("description") or "your item"),
                paid_cents=paid,
                already_refunded_cents=refunded,
                already_credited_cents=credited,
                final_sale=bool(raw_order.get("final_sale") or raw_order.get("is_final_sale")),
                in_stock=bool(raw_order.get("in_stock", True)),
            )
        )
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

        # 1. Fetch ticket (always reads top-level `text` first, retries 503 with backoff!)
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

        raw_customer = (
            ticket_data.get("customer")
            or ticket_data.get("customer_id")
            or ticket_data.get("customer_email")
            or nested_ticket.get("customer")
            or nested_ticket.get("customer_id")
            or nested_ticket.get("customer_email")
            or ""
        )
        if isinstance(raw_customer, dict):
            customer_id = str(
                raw_customer.get("email") or raw_customer.get("id") or raw_customer.get("customer_id") or ""
            ).strip()
        else:
            customer_id = str(raw_customer).strip()

        order_id = str(
            payload.get("order_id")
            or ticket_data.get("order_id")
            or nested_ticket.get("order_id")
            or ""
        ).strip()

        # 2. First pass extraction (to find order_id / email if missing, plus injection check)
        pre_extract = await self.extractor.extract(ticket_text)
        if not order_id and pre_extract.order_id_mentioned:
            order_id = pre_extract.order_id_mentioned

        # 3. Fetch order (by order_id or via find_orders with customer email)
        order_data: dict[str, Any] | None = None
        if order_id:
            try:
                order_data = await self.adapter.get_order(order_id)
            except WorldOperationError as exc:
                if "not_found" in exc.code.lower() or "unknown" in exc.code.lower():
                    order_id = ""
                    order_data = None
                else:
                    raise
        elif customer_id or pre_extract.customer_email:
            # R9: ONLY allow lookup by an email ("an order number or an email that matches the order").
            # NEVER look up orders by a non-email customer ID; without order # or matching email -> ask_identification.
            lookup_email = pre_extract.customer_email or (customer_id if "@" in customer_id else "")
            if lookup_email:
                found_orders = await self.adapter.find_orders(customer_email=lookup_email)
                if len(found_orders) == 1:
                    order_data = found_orders[0]
                    order_id = str(order_data.get("order_id") or order_data.get("id") or "").strip()

        lines = normalize_order_lines(order_data) if order_data else []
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

        # 5. Query customer returns in last 90 days (R11) & log source used
        returns_90d = 0
        if customer_id:
            returns_90d, cr_source = await self.adapter.customer_returns(
                customer=customer_id,
                days=90,
                virtual_now=virtual_now_raw,
                exclude_ticket_id=ticket_id,
            )
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="customer_returns_lookup",
                status="ok",
                details={
                    "ticket_id": ticket_id,
                    "returns_90d": returns_90d,
                    "source": cr_source,
                },
            )

        # 6. Build deterministic PolicyInput & evaluate
        vnow_date = parse_date(virtual_now_raw) or date.today()
        raw_order = (
            order_data.get("order")
            if isinstance(order_data, dict) and isinstance(order_data.get("order"), dict)
            else (order_data or {})
        )
        delivered_at = parse_date(
            raw_order.get("delivered_at")
            or raw_order.get("delivery_date")
            or raw_order.get("delivered_on")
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
            shipping_cents=_int_cents(raw_order, "shipping_cents", "shipping", "original_shipping_cents"),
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
                # Automatic R3 fallback: replacement out of stock -> full refund + free label!
                fallback_cents = decision.fallback_refund_cents
                needs_approval = fallback_cents > policy.approval_limit_cents
                fallback_rules = list(decision.rules)
                if needs_approval and "R10" not in fallback_rules:
                    fallback_rules.append("R10")
                fallback_decision = PolicyDecision(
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
                        f"(free label; approval_required={needs_approval})."
                    ),
                    reason=f"R3/R5 out_of_stock fallback refund ({format_usd(fallback_cents)})",
                    days_since_delivery=decision.days_since_delivery,
                    line_id=line_id,
                )
                decision = fallback_decision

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
                await self.adapter.refund(
                    order_id=order_id,
                    line_id=line_id,
                    amount_cents=decision.amount_cents,
                    reason=decision.reason,
                    idempotency_key=make_money_idempotency_key(ticket_id, line_id, "refund"),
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
            pending_rows = self.store.list_pending_webhooks(limit=100)
            for row in pending_rows:
                started_at = utc_now_iso()
                t0 = time.monotonic()
                try:
                    if row.event_type == "approval.decided":
                        await self._handle_approval_decided(row.payload)
                    elif row.event_type == "refund.settled":
                        data = row.payload.get("data") if isinstance(row.payload.get("data"), dict) else {}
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

        pending = self.store.get_pending_approval(approval_id) if approval_id else None
        if pending is None and subject:
            pending = self.store.find_pending_approval_by_subject(subject)
        if pending is None:
            self.store.append_ledger_log(
                run_id=self.run_id,
                stage="approval_decided_orphan",
                status="skipped",
                details={"approval_id": approval_id, "subject": subject, "decision": decision_str},
            )
            return

        # Second layer of exactly-once defense: never act twice on an already-decided approval.
        if pending.status != "pending":
            return

        # Pin: finish ticket under its original policy_version even if active_version moved to v2!
        policy = self.get_policy(pending.policy_version)

        if decision_str == "approved":
            # Verify R6 remaining amount before issuing money call
            order_data = await self.adapter.get_order(pending.order_id)
            lines = normalize_order_lines(order_data)
            target_line = next(
                (ln for ln in lines if ln.line_id == pending.line_id),
                lines[0] if lines else None,
            )
            remaining = target_line.remaining_cents if target_line else pending.amount_cents
            # Note: late-credit v2 +10% bonus can exceed paid slightly, so check remaining > 0 for credit
            # and strictly cap cash refunds to remaining (R6).
            amount_to_issue = (
                min(pending.amount_cents, remaining)
                if pending.action == "refund"
                else (pending.amount_cents if remaining > 0 else 0)
            )

            if amount_to_issue > 0:
                if pending.action == "refund":
                    await self.adapter.refund(
                        order_id=pending.order_id,
                        line_id=pending.line_id,
                        amount_cents=amount_to_issue,
                        reason=pending.reason,
                        idempotency_key=make_money_idempotency_key(
                            pending.ticket_id, pending.line_id, "refund"
                        ),
                    )
                else:
                    await self.adapter.credit(
                        order_id=pending.order_id,
                        line_id=pending.line_id,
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
            self.store.mark_approval_decided(pending.approval_id, "approved")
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

        # Rejected approval: ZERO money moved; escalate cleanly per discovered/default rule!
        if self.adapter.has_op("note"):
            await self.adapter.note(
                ticket_id=pending.ticket_id,
                text=(
                    f"Approval {pending.approval_id} was rejected by {decided_by}. "
                    f"No refund/credit issued; escalated to {policy.rejected_approval_action} (default/discovered policy)."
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
        self.store.mark_approval_decided(pending.approval_id, "rejected")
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
# Halden Build & Change-Over Order Worker
# ------------------------------------------------------------------
class HaldenOrderWorker:
    """Executes Halden build phase (tools/list -> map -> discovery -> practice smoke -> practice_reset -> mark_build_complete)
    and mid-shift change orders (v1 -> v2 atomic blue-green switch -> report_change_live)."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        front_door: FrontDoor,
        *,
        enable_llm_extractor: bool = False,
        run_discovery_questions: bool = True,
        world_transport: httpx.AsyncBaseTransport | None = None,
        world_client_factory: ClientFactory | None = None,
        retry_delays_s: tuple[float, ...] = (0.4, 0.8, 1.6, 3.2, 6.0),
    ) -> None:
        self.config = config
        self.store = store
        self.front_door = front_door
        self.enable_llm_extractor = enable_llm_extractor
        self.run_discovery_questions = run_discovery_questions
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
                state="failed",
                stage="world_guard",
                note="Non-HTTPS world.mcp_url rejected in runtime mode",
            )
            return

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
                order_id, state="failed", stage="validate", note=f"Unsupported kind: {kind}"
            )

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

            # 3. View + Policy Docs + Targeted Discovery (ask_person)
            current_stage = "discovery"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            view_data: dict[str, Any] = {}
            if discovered.resolve_factory_tool("view", aliases=("world_view", "world_brief")):
                raw_view = await world_client.call_view()
                view_data = raw_view.get("data") if isinstance(raw_view, dict) and isinstance(raw_view.get("data"), dict) else (raw_view if isinstance(raw_view, dict) else {})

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
                    "POLICY DOC DRIFT WARNING (non-blocking — review before trusting run): %s",
                    policy_mismatches,
                )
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
                    "policy_doc_warnings": policy_mismatches,
                },
            )

            # 4. Build + Deterministic Self-Check + Practice Smoke Test + practice_reset
            current_stage = "practice_smoke_test"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            self.store.update_order_status(
                order_id,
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

            # 5. Bind live Halden product runtime & mark_build_complete
            current_stage = "mark_build_complete"
            stage_t0 = time.monotonic()
            stage_started = utc_now_iso()
            self.store.update_order_status(
                order_id,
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
                    f"Halden Trail v1.0.0 live; customer_returns={live_adapter.customer_returns_source}; "
                    f"practice_reset={smoke_summary.get('practice_reset', False)}"
                ),
            )
            self.store.set_product_version(product_id, "1.0.0", run_id=run_id, order_id=order_id)
            self.store.update_order_status(
                order_id,
                state="live",
                stage="live",
                note="Halden v1.0.0 live after practice smoke test and reset",
                release="1.0.0",
            )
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
                state="failed",
                stage=current_stage,
                note=err[:500],
            )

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

            # Gate v2 policy math before switching live traffic!
            current_stage = "change_gate"
            self.store.update_order_status(
                order_id,
                state="testing",
                stage="change_gate",
                note=f"Verifying v{next_ver} change-order rules ($172 approval, $167.20 credit)",
            )
            verify_v2_policy_self_check(v2_policy)

            # Atomic blue-green switch: v2 becomes active while v1 remains registered for pinned tickets
            if instance is not None:
                instance.register_policy_version(v2_policy, activate=True)

            current_stage = "report_change_live"
            self.store.update_order_status(
                order_id,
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
                state="live",
                stage="live",
                note=f"Halden {next_ver} live (v1 preserved for pre-change pinned tickets)",
                release=next_ver,
            )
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
                state="failed",
                stage=current_stage,
                note=err[:500],
            )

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
        record: dict[str, Any] = {"policy_docs": [], "qa": []}

        # Read policy docs if available
        if practice_adapter.has_op("policy_list"):
            try:
                plist = await practice_adapter.policy_list()
                doc_ids: list[str] = []
                if isinstance(plist, list):
                    for item in plist:
                        if isinstance(item, str):
                            doc_ids.append(item)
                        elif isinstance(item, dict):
                            did = item.get("id") or item.get("doc_id") or item.get("name") or item.get("slug")
                            if isinstance(did, str):
                                doc_ids.append(did)
                elif isinstance(plist, dict):
                    for item in plist.get("docs") or plist.get("policies") or plist.get("items") or []:
                        if isinstance(item, str):
                            doc_ids.append(item)
                        elif isinstance(item, dict):
                            did = item.get("id") or item.get("doc_id") or item.get("name") or item.get("slug")
                            if isinstance(did, str):
                                doc_ids.append(did)
                for did in doc_ids[:5]:
                    if practice_adapter.has_op("policy_read"):
                        doc = await practice_adapter.policy_read(did)
                        record["policy_docs"].append({"id": did, "content": doc})
            except Exception as exc:
                logger.warning("Policy doc discovery failed (non-fatal): %s", redact_string(str(exc)))

        # Ask targeted questions via ask_person (<= 500 chars each, well within 60/order limit)
        if self.run_discovery_questions and discovered.resolve_factory_tool("ask_person"):
            people = view_data.get("people")
            if isinstance(people, list) and people:
                persona_id = _pick_discovery_persona(people)
                if persona_id:
                    questions = [
                        "When an approval request in refund-approvals is rejected, what should our app do with the ticket and customer?",
                        "For the holiday change order, do exact $150 refunds skip approval, and does the +10% late-return credit bonus apply only to R2 late returns (not R8 gifts)?",
                    ]
                    for q in questions:
                        try:
                            ans = await world_client.call_ask_person(
                                persona_id=persona_id, question=q
                            )
                            record["qa"].append(
                                {"persona_id": persona_id, "question": q, "answer": ans}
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
            # Find any practice seed ticket IDs exposed via view or helpdesk_search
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
                # Run practice delivery against an isolated temporary StateStore in logs/smoke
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


def _pick_discovery_persona(people: list[Any]) -> str | None:
    preferred_names = ("rosa", "tomas", "tomás", "lead", "manager", "ops")
    for p in people:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or p.get("persona_id") or "").strip()
        label = f"{pid} {p.get('display_name', '')} {p.get('role', '')}".lower()
        if pid and any(pref in label for pref in preferred_names):
            return pid
    for p in people:
        if isinstance(p, dict):
            pid = str(p.get("id") or p.get("persona_id") or "").strip()
            if pid:
                return pid
    return None


def check_policy_docs_against_v1(policy_docs: list[dict[str, Any]]) -> list[str]:
    """Non-blocking sanity check comparing discovered policy doc text against PolicyConfig.v1 constants.

    Returns a list of human-readable warning strings if any expected v1 rule anchor is not found.
    Never auto-blocks mark_build_complete because wording differences can cause false alarms.
    """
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
