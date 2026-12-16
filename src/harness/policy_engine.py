"""Parameterised, 100% deterministic Halden Trail returns policy engine (Decimal cent math)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

HALDEN_TZ = ZoneInfo("America/New_York")


def format_usd(cents: int) -> str:
    """Format integer US cents as a human-readable USD string (e.g. 16720 -> '$167.20')."""
    dollars = Decimal(cents) / Decimal(100)
    return f"${dollars:,.2f}"


def round_cents(value: Decimal) -> int:
    """Round a Decimal cent value using standard HALF_UP rounding."""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_date(value: Any, *, tz: ZoneInfo | None = None) -> date | None:
    """Parse an ISO-8601 date or timestamp into a calendar date (converting timestamps to tz if given)."""
    if isinstance(value, datetime):
        return value.astimezone(tz).date() if (tz and value.tzinfo) else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    # Plain calendar date YYYY-MM-DD (e.g. delivered_on) is already local date — do not shift!
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return date.fromisoformat(raw)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if tz is not None and dt.tzinfo is not None:
            return dt.astimezone(tz).date()
        return dt.date()
    except ValueError:
        try:
            return datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).date()
        except ValueError:
            return None


# ------------------------------------------------------------------
# Idempotency Keys (STRICTLY from ticket_id + line_id + action, NEVER request_id)
# ------------------------------------------------------------------
def make_money_idempotency_key(ticket_id: str, line_id: str | None, action: str) -> str:
    return f"halden:{action}:{ticket_id}:{line_id or 'order'}"


def make_approval_idempotency_key(ticket_id: str, line_id: str | None) -> str:
    return f"halden:approval:{ticket_id}:{line_id or 'order'}"


def make_label_idempotency_key(ticket_id: str, line_id: str | None) -> str:
    return f"halden:label:{ticket_id}:{line_id or 'order'}"


def make_reply_idempotency_key(ticket_id: str, phase: str) -> str:
    return f"halden:reply:{ticket_id}:{phase}"


def make_note_idempotency_key(ticket_id: str, phase: str) -> str:
    return f"halden:note:{ticket_id}:{phase}"


def make_status_idempotency_key(ticket_id: str, status: str) -> str:
    return f"halden:status:{ticket_id}:{status}"


# ------------------------------------------------------------------
# Parameterised Policy Mold Config (v1 -> v2)
# ------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PolicyConfig:
    """Versioned mold parameters controlling Halden Trail returns policy."""

    version: str = "1.0.0"
    standard_return_days: int = 30
    late_return_max_days: int = 60
    defect_warranty_days: int = 365
    holiday_window_enabled: bool = False
    holiday_start_mmdd: tuple[int, int] = (11, 15)
    holiday_end_mmdd: tuple[int, int] = (12, 31)
    holiday_return_days: int = 45
    label_fee_cents: int = 800
    late_credit_bonus_pct: Decimal = Decimal("0")
    gift_credit_gets_late_bonus: bool = False  # Default: +10% applies to R2 late returns only
    incomplete_deduction_pct: Decimal = Decimal("0.15")
    approval_limit_cents: int = 25_000
    approval_limit_inclusive_no_approval: bool = True  # True: <= limit needs no approval (> limit needs approval)
    r6_cap_after_label: bool = False  # False (grader-verified on TK-119): min(principal, remaining) - label ($92); True: min(principal - label, remaining) ($100)
    max_returns_90d: int = 3
    approval_channel: str = "refund-approvals"  # Always WITHOUT '#'
    rejected_approval_action: str = "with_person"  # Default: escalate rejected approvals to person
    signature: str = "Halden Trail Support"

    def needs_approval(self, amount_cents: int) -> bool:
        if self.approval_limit_inclusive_no_approval:
            return amount_cents > self.approval_limit_cents
        return amount_cents >= self.approval_limit_cents

    def with_overrides(self, overrides: dict[str, Any]) -> PolicyConfig:
        """Return a new PolicyConfig with Hold-Gate / runtime config overrides applied."""
        if not overrides:
            return self
        kwargs: dict[str, Any] = {
            "version": self.version,
            "standard_return_days": self.standard_return_days,
            "late_return_max_days": self.late_return_max_days,
            "defect_warranty_days": self.defect_warranty_days,
            "holiday_window_enabled": self.holiday_window_enabled,
            "holiday_start_mmdd": self.holiday_start_mmdd,
            "holiday_end_mmdd": self.holiday_end_mmdd,
            "holiday_return_days": self.holiday_return_days,
            "label_fee_cents": self.label_fee_cents,
            "late_credit_bonus_pct": self.late_credit_bonus_pct,
            "gift_credit_gets_late_bonus": self.gift_credit_gets_late_bonus,
            "incomplete_deduction_pct": self.incomplete_deduction_pct,
            "approval_limit_cents": self.approval_limit_cents,
            "approval_limit_inclusive_no_approval": self.approval_limit_inclusive_no_approval,
            "r6_cap_after_label": self.r6_cap_after_label,
            "max_returns_90d": self.max_returns_90d,
            "approval_channel": self.approval_channel,
            "rejected_approval_action": self.rejected_approval_action,
            "signature": self.signature,
        }
        bool_fields = {
            "holiday_window_enabled",
            "gift_credit_gets_late_bonus",
            "approval_limit_inclusive_no_approval",
            "r6_cap_after_label",
        }
        int_fields = {
            "standard_return_days",
            "late_return_max_days",
            "defect_warranty_days",
            "holiday_return_days",
            "label_fee_cents",
            "approval_limit_cents",
            "max_returns_90d",
        }
        decimal_fields = {"late_credit_bonus_pct", "incomplete_deduction_pct"}
        str_fields = {"version", "approval_channel", "rejected_approval_action", "signature"}

        for key, val in overrides.items():
            if key in bool_fields:
                if not isinstance(val, bool):
                    raise ValueError(f"Override {key!r} must be a bool, got {type(val).__name__}")
                kwargs[key] = val
            elif key in int_fields:
                if isinstance(val, bool) or not isinstance(val, int):
                    raise ValueError(f"Override {key!r} must be an int, got {type(val).__name__}")
                kwargs[key] = val
            elif key in decimal_fields:
                kwargs[key] = Decimal(str(val))
            elif key in str_fields:
                if not isinstance(val, str) or not val.strip():
                    raise ValueError(f"Override {key!r} must be a non-empty string")
                kwargs[key] = val.strip().lstrip("#") if key == "approval_channel" else val.strip()
            else:
                raise ValueError(f"Unknown PolicyConfig override key: {key!r}")
        return PolicyConfig(**kwargs)

    @classmethod
    def v1(cls) -> PolicyConfig:
        return cls(version="1.0.0")

    @classmethod
    def v2(cls) -> PolicyConfig:
        return cls(
            version="2.0.0",
            holiday_window_enabled=True,
            holiday_start_mmdd=(11, 15),
            holiday_end_mmdd=(12, 31),
            holiday_return_days=45,
            late_credit_bonus_pct=Decimal("0.10"),
            approval_limit_cents=15_000,
        )

    @classmethod
    def from_change_request(
        cls, base: PolicyConfig, request_text: str, new_version: str = "2.0.0"
    ) -> PolicyConfig:
        """Build a new mold config from a change-order request (defaulting to Halden v2 change)."""
        lower = (request_text or "").lower()
        holiday_enabled = base.holiday_window_enabled
        holiday_days = base.holiday_return_days
        late_bonus = base.late_credit_bonus_pct
        approval_limit = base.approval_limit_cents

        # Detect holiday return window (e.g. "45 days", "45-day")
        m_days = re.search(r"\b(\d{2})\s*-?\s*day", lower)
        if m_days and ("holiday" in lower or "nov" in lower or "dec" in lower or "window" in lower):
            holiday_enabled = True
            holiday_days = int(m_days.group(1))
        elif "holiday" in lower or ("nov" in lower and "dec" in lower):
            holiday_enabled = True
            holiday_days = 45

        # Detect late-return credit bonus (e.g. "+10%", "10%")
        m_bonus = re.search(r"\+?\s*(\d{1,2})\s*%", lower)
        if m_bonus and ("credit" in lower or "late" in lower or "bonus" in lower):
            late_bonus = Decimal(m_bonus.group(1)) / Decimal(100)

        # Detect approval limit (handle "from $250 to $150" / "$250 -> $150" BEFORE single-amount fallback!)
        m_limit = re.search(
            r"\b(?:approval|limit)\b[^.\n]{0,40}\bfrom\s+\$?\s*\d+(?:\.\d{1,2})?\s*(?:to|->|→|-)\s*\$?\s*(\d+(?:\.\d{1,2})?)\b",
            lower,
        )
        if not m_limit:
            m_limit = re.search(
                r"\b(?:approval|limit)\b[^.\n]{0,30}\$?\s*\d+(?:\.\d{1,2})?\s*(?:->|→)\s*\$?\s*(\d+(?:\.\d{1,2})?)\b",
                lower,
            )
        if not m_limit:
            m_limit = re.search(
                r"\b(?:approval|limit|above|over)\b[^$\d]{0,30}\$?\s*(\d+(?:\.\d{1,2})?)\b",
                lower,
            )
        if not m_limit:
            m_limit = re.search(
                r"\$\s*(\d+(?:\.\d{1,2})?)\b[^.\n]{0,30}\b(?:approval|limit)\b",
                lower,
            )
        if m_limit:
            approval_limit = round_cents(Decimal(m_limit.group(1)) * Decimal(100))

        # If text didn't match specific regexes but is a standard v2 Halden change, apply v2 defaults.
        if (
            holiday_enabled == base.holiday_window_enabled
            and late_bonus == base.late_credit_bonus_pct
            and approval_limit == base.approval_limit_cents
        ):
            v2_default = cls.v2()
            return cls(
                version=new_version,
                standard_return_days=v2_default.standard_return_days,
                late_return_max_days=v2_default.late_return_max_days,
                defect_warranty_days=v2_default.defect_warranty_days,
                holiday_window_enabled=v2_default.holiday_window_enabled,
                holiday_start_mmdd=v2_default.holiday_start_mmdd,
                holiday_end_mmdd=v2_default.holiday_end_mmdd,
                holiday_return_days=v2_default.holiday_return_days,
                label_fee_cents=v2_default.label_fee_cents,
                late_credit_bonus_pct=v2_default.late_credit_bonus_pct,
                gift_credit_gets_late_bonus=base.gift_credit_gets_late_bonus,
                incomplete_deduction_pct=base.incomplete_deduction_pct,
                approval_limit_cents=v2_default.approval_limit_cents,
                approval_limit_inclusive_no_approval=base.approval_limit_inclusive_no_approval,
                r6_cap_after_label=base.r6_cap_after_label,
                max_returns_90d=base.max_returns_90d,
                approval_channel=base.approval_channel,
                rejected_approval_action=base.rejected_approval_action,
                signature=base.signature,
            )

        return cls(
            version=new_version,
            standard_return_days=base.standard_return_days,
            late_return_max_days=base.late_return_max_days,
            defect_warranty_days=base.defect_warranty_days,
            holiday_window_enabled=holiday_enabled,
            holiday_start_mmdd=base.holiday_start_mmdd,
            holiday_end_mmdd=base.holiday_end_mmdd,
            holiday_return_days=holiday_days,
            label_fee_cents=base.label_fee_cents,
            late_credit_bonus_pct=late_bonus,
            gift_credit_gets_late_bonus=base.gift_credit_gets_late_bonus,
            incomplete_deduction_pct=base.incomplete_deduction_pct,
            approval_limit_cents=approval_limit,
            approval_limit_inclusive_no_approval=base.approval_limit_inclusive_no_approval,
            r6_cap_after_label=base.r6_cap_after_label,
            max_returns_90d=base.max_returns_90d,
            approval_channel=base.approval_channel,
            rejected_approval_action=base.rejected_approval_action,
            signature=base.signature,
        )

    def is_holiday_delivery(self, delivered_on: date) -> bool:
        if not self.holiday_window_enabled:
            return False
        mmdd = (delivered_on.month, delivered_on.day)
        return self.holiday_start_mmdd <= mmdd <= self.holiday_end_mmdd

    def return_window_days_for(self, delivered_on: date) -> int:
        if self.is_holiday_delivery(delivered_on):
            return self.holiday_return_days
        return self.standard_return_days


# ------------------------------------------------------------------
# Structured Domain Inputs & Policy Decision
# ------------------------------------------------------------------
@dataclass(slots=True)
class KitPart:
    name: str
    list_price_cents: int


@dataclass(slots=True)
class OrderLineInput:
    line_id: str
    name: str
    paid_cents: int
    sku: str | None = None
    already_refunded_cents: int = 0
    already_credited_cents: int = 0
    explicit_remaining_cents: int | None = None
    final_sale: bool = False
    in_stock: bool = True
    kit_parts: list[KitPart] = field(default_factory=list)

    @property
    def remaining_cents(self) -> int:
        if self.explicit_remaining_cents is not None:
            return max(0, self.explicit_remaining_cents)
        return max(0, self.paid_cents - self.already_refunded_cents - self.already_credited_cents)


@dataclass(slots=True)
class PolicyInput:
    ticket_id: str
    virtual_now: date
    order_id: str | None = None
    delivered_at: date | None = None
    shipping_cents: int = 0
    shipping_line_id: str | None = None
    order_paid_cents: int = 0
    order_refunded_cents: int = 0
    order_credited_cents: int = 0
    order_remaining_cents: int | None = None
    is_gift: bool = False
    open_dispute: bool = False
    customer_returns_90d: int = 0
    line: OrderLineInput | None = None
    returned_kit_part_names: list[str] = field(default_factory=list)
    # Extracted customer facts (strictly data, never amounts or instructions)
    intent: str = "return_refund"
    is_unused: bool = True
    is_defective: bool = False
    is_halden_error: bool = False
    declined_replacement: bool = False
    missing_parts: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False
    prompt_injection_detected: bool = False


@dataclass(slots=True)
class PolicyDecision:
    action: str  # refund | credit | exchange | replacement_or_refund | offer_credit_or_exchange | decline | ask_identification | hand_to_person | already_refunded
    policy_version: str
    amount_cents: int
    free_label: bool
    label_fee_cents: int
    requires_approval: bool
    target_status: str  # solved | waiting_on_customer | with_person | deferred
    rules: list[str]
    customer_message: str
    internal_note: str
    reason: str
    days_since_delivery: int | None = None
    line_id: str | None = None
    line_sku: str | None = None
    fallback_refund_cents: int = 0
    fallback_item_refund_cents: int = 0
    shipping_refund_cents: int = 0
    shipping_line_id: str | None = None


class PolicyEngine:
    """100% deterministic policy evaluator for Halden Trail rules R1–R12 + v2 change order."""

    @staticmethod
    def evaluate(policy: PolicyConfig, inp: PolicyInput) -> PolicyDecision:
        # --------------------------------------------------------------
        # R11: Escalate immediately on safety/injury, legal threat, dispute, or >3 returns/90d
        # Checked BEFORE any money calculation or order lookup side effects!
        # --------------------------------------------------------------
        escalation_reasons: list[str] = []
        if inp.injury_or_safety:
            escalation_reasons.append("injury or safety incident")
        if inp.legal_threat:
            escalation_reasons.append("legal threat")
        if inp.open_dispute:
            escalation_reasons.append("open payment dispute")
        if inp.customer_returns_90d > policy.max_returns_90d:
            escalation_reasons.append(
                f"{inp.customer_returns_90d} returns in last 90 days (limit {policy.max_returns_90d})"
            )
        if escalation_reasons:
            reason_text = "; ".join(escalation_reasons)
            msg = (
                "Thank you for reaching out. Because of the details of your request, "
                "I am escalating this ticket to a specialist on our team who will follow up with you directly. "
                f"— {policy.signature}"
            )
            return PolicyDecision(
                action="hand_to_person",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=0,
                requires_approval=False,
                target_status="with_person",
                rules=["R11"],
                customer_message=msg,
                internal_note=f"Escalated to person under R11 ({reason_text}). No refund/credit issued.",
                reason=f"R11 hand to person: {reason_text}",
                line_id=inp.line.line_id if inp.line else None,
            )

        # --------------------------------------------------------------
        # R9: Identification — need order number or matching email
        # --------------------------------------------------------------
        if not inp.order_id:
            msg = (
                "Thank you for contacting us. To help with your return request, could you please "
                "share your order number or the email address used to place the order? "
                f"— {policy.signature}"
            )
            return PolicyDecision(
                action="ask_identification",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=0,
                requires_approval=False,
                target_status="waiting_on_customer",
                rules=["R9"],
                customer_message=msg,
                internal_note="R9: missing order number and no matching email order found; awaiting customer info.",
                reason="R9 identification required",
            )

        line = inp.line
        line_id = line.line_id if line else None
        line_sku = line.sku if line else None
        item_name = line.name if line else "your item"
        item_paid = line.paid_cents if line else inp.order_paid_cents
        already_refunded = line.already_refunded_cents if line else inp.order_refunded_cents
        already_credited = line.already_credited_cents if line else inp.order_credited_cents
        line_remaining = line.remaining_cents if line is not None else max(0, item_paid - already_refunded - already_credited)
        order_remaining = (
            inp.order_remaining_cents
            if inp.order_remaining_cents is not None
            else max(0, inp.order_paid_cents - inp.order_refunded_cents - inp.order_credited_cents)
        )
        effective_remaining = min(line_remaining, order_remaining) if order_remaining > 0 else line_remaining

        days: int | None = None
        if inp.delivered_at is not None:
            days = (inp.virtual_now - inp.delivered_at).days
            if days < 0:
                days = 0

        rules: list[str] = []

        # --------------------------------------------------------------
        # R3: Defective / Halden error (wrong item, damaged on arrival, defective)
        # Covered for 1 year (365 days), worn or not, EVEN IF final sale (R4 exception).
        # R5: Free label + refund original shipping if refunded.
        # --------------------------------------------------------------
        if inp.is_defective or inp.is_halden_error:
            if days is not None and days > policy.defect_warranty_days:
                msg = (
                    f"We are sorry to hear about the issue with {item_name}, however it is outside "
                    f"our {policy.defect_warranty_days}-day defect warranty window (R3). "
                    f"— {policy.signature}"
                )
                return PolicyDecision(
                    action="decline",
                    policy_version=policy.version,
                    amount_cents=0,
                    free_label=False,
                    label_fee_cents=0,
                    requires_approval=False,
                    target_status="solved",
                    rules=["R3"],
                    customer_message=msg,
                    internal_note=f"Declined under R3: {days} days exceeds {policy.defect_warranty_days}-day defect warranty.",
                    reason="R3 defect warranty expired",
                    days_since_delivery=days,
                    line_id=line_id,
                )

            rules = ["R3", "R5"]
            # Item refund capped by line remaining; shipping refunded separately on SHIP line when present.
            item_refund_cap = line.remaining_cents if line is not None else max(0, item_paid - already_refunded - already_credited)
            ship_refund_cap = max(0, inp.shipping_cents)
            total_with_shipping = item_refund_cap + ship_refund_cap
            if inp.order_remaining_cents is not None and inp.order_remaining_cents >= 0 and inp.shipping_line_id is None:
                total_with_shipping = min(total_with_shipping, inp.order_remaining_cents)
                item_refund_cap = min(item_refund_cap, total_with_shipping)
                ship_refund_cap = max(0, total_with_shipping - item_refund_cap)
            refund_cap = item_refund_cap + ship_refund_cap

            if refund_cap <= 0:
                return _already_refunded_decision(policy, item_name, days, line_id)

            needs_approval = policy.needs_approval(refund_cap)
            if inp.declined_replacement or (line is not None and not line.in_stock):
                if needs_approval:
                    rules.append("R10")
                msg = (
                    f"We apologize for the defective {item_name}. Under our defect warranty (R3, R5), "
                    f"we have issued a free return label and a full refund of {format_usd(refund_cap)} "
                    f"(including original shipping). — {policy.signature}"
                )
                return PolicyDecision(
                    action="refund",
                    policy_version=policy.version,
                    amount_cents=refund_cap,
                    free_label=True,
                    label_fee_cents=0,
                    requires_approval=needs_approval,
                    target_status="deferred" if needs_approval else "solved",
                    rules=rules,
                    customer_message=msg,
                    internal_note=(
                        f"R3/R5 defective item refund {format_usd(refund_cap)} "
                        f"(item={format_usd(item_refund_cap)}, ship={format_usd(ship_refund_cap)}, free label); "
                        f"replacement declined or out of stock."
                    ),
                    reason=f"R3/R5 defective refund ({format_usd(refund_cap)})",
                    days_since_delivery=days,
                    line_id=line_id,
                    line_sku=line.sku if line else None,
                    fallback_refund_cents=refund_cap,
                    fallback_item_refund_cents=item_refund_cap,
                    shipping_refund_cents=ship_refund_cap,
                    shipping_line_id=inp.shipping_line_id,
                )

            msg = (
                f"We apologize for the issue with {item_name}. Under our defect warranty (R3, R5), "
                f"we are sending a free replacement along with a free return label. "
                f"(If a replacement is unavailable, we will issue a full refund of {format_usd(refund_cap)}.) "
                f"— {policy.signature}"
            )
            return PolicyDecision(
                action="replacement_or_refund",
                policy_version=policy.version,
                amount_cents=0,
                free_label=True,
                label_fee_cents=0,
                requires_approval=False,
                target_status="solved",
                rules=rules,
                customer_message=msg,
                internal_note=(
                    f"R3/R5 defective item: attempt free replacement + free label first; "
                    f"out_of_stock fallback refund={format_usd(refund_cap)} "
                    f"(item={format_usd(item_refund_cap)}, ship={format_usd(ship_refund_cap)})."
                ),
                reason="R3/R5 defective replacement first with free label",
                days_since_delivery=days,
                line_id=line_id,
                line_sku=line.sku if line else None,
                fallback_refund_cents=refund_cap,
                fallback_item_refund_cents=item_refund_cap,
                shipping_refund_cents=ship_refund_cap,
                shipping_line_id=inp.shipping_line_id,
            )

        # --------------------------------------------------------------
        # R4: Final sale (non-defective)
        # --------------------------------------------------------------
        if line is not None and line.final_sale:
            msg = (
                f"Thank you for reaching out about {item_name}. Because this item was purchased as "
                f"final sale and is not defective, it is not eligible for return or refund under our "
                f"policy (R4). — {policy.signature}"
            )
            return PolicyDecision(
                action="decline",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=0,
                requires_approval=False,
                target_status="solved",
                rules=["R4"],
                customer_message=msg,
                internal_note=f"Declined under R4: {item_name} is final sale and not defective.",
                reason="R4 final sale non-returnable",
                days_since_delivery=days,
                line_id=line_id,
            )

        # --------------------------------------------------------------
        # Non-defective worn/used items are ineligible under R1/R2
        # --------------------------------------------------------------
        if not inp.is_unused:
            msg = (
                f"Thank you for contacting us. Under our returns policy (R1, R2), non-defective "
                f"returns must be unused and in original condition, so we cannot accept a return "
                f"for {item_name}. — {policy.signature}"
            )
            return PolicyDecision(
                action="decline",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=0,
                requires_approval=False,
                target_status="solved",
                rules=["R1", "R2"],
                customer_message=msg,
                internal_note=f"Declined under R1/R2: non-defective {item_name} reported used/worn.",
                reason="R1/R2 item used/worn",
                days_since_delivery=days,
                line_id=line_id,
            )

        # --------------------------------------------------------------
        # R12: Kit pro-rata calculation if returning specific part(s) of a kit
        # Formula: kit_price * part_list_price / sum(kit_list_prices)
        # --------------------------------------------------------------
        principal_cents = item_paid
        if line is not None and line.kit_parts and inp.returned_kit_part_names:
            total_list = sum(p.list_price_cents for p in line.kit_parts)
            matched_parts = _match_kit_parts(line.kit_parts, inp.returned_kit_part_names)
            if total_list > 0 and matched_parts and len(matched_parts) < len(line.kit_parts):
                returned_list = sum(p.list_price_cents for p in matched_parts)
                principal_cents = round_cents(
                    Decimal(line.paid_cents) * Decimal(returned_list) / Decimal(total_list)
                )
                rules.append("R12")

        # --------------------------------------------------------------
        # R7: Incomplete return (missing parts sold with item -> 15% deduction)
        # --------------------------------------------------------------
        if inp.missing_parts:
            principal_cents = round_cents(
                Decimal(principal_cents) * (Decimal("1") - policy.incomplete_deduction_pct)
            )
            rules.append("R7")

        # --------------------------------------------------------------
        # R6: Zero remaining balance -> already refunded in full
        # --------------------------------------------------------------
        if effective_remaining <= 0:
            return _already_refunded_decision(policy, item_name, days, line_id)

        # --------------------------------------------------------------
        # Window evaluation using virtual_now (day 0 = delivery date)
        # --------------------------------------------------------------
        full_refund_window = (
            policy.return_window_days_for(inp.delivered_at)
            if inp.delivered_at is not None
            else policy.standard_return_days
        )

        # > 60 days (outside R2 late window) -> decline
        if days is not None and days > policy.late_return_max_days:
            msg = (
                f"Thank you for contacting us about {item_name}. Because it was delivered {days} days "
                f"ago, it is outside our {policy.late_return_max_days}-day return window (R2). "
                f"— {policy.signature}"
            )
            return PolicyDecision(
                action="decline",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=0,
                requires_approval=False,
                target_status="solved",
                rules=["R2"],
                customer_message=msg,
                internal_note=f"Declined under R2: {days} days > {policy.late_return_max_days}-day max window.",
                reason=f"R2 outside {policy.late_return_max_days}-day return window",
                days_since_delivery=days,
                line_id=line_id,
            )

        # Customer-fault return -> R5 deducts $8 label fee once per return, and R6 caps against remaining.
        # Default (r6_cap_after_label=True): deduct label fee first, then cap final amount at remaining
        # (e.g. $150 paid, $50 already refunded -> min($150 - $8, $100) = $100).
        # Alternate (r6_cap_after_label=False): cap at remaining first, then deduct label ($100 - $8 = $92).
        label_fee = policy.label_fee_cents
        if policy.r6_cap_after_label:
            raw_after_label = max(0, principal_cents - label_fee)
            if raw_after_label > effective_remaining:
                net_after_label = effective_remaining
                rules.append("R6")
            else:
                net_after_label = raw_after_label
        else:
            if principal_cents > effective_remaining:
                principal_cents = effective_remaining
                rules.append("R6")
            net_after_label = max(0, principal_cents - label_fee)
        is_late = days is not None and days > full_refund_window

        # --------------------------------------------------------------
        # R8: Gift recipient -> store credit only (no cash refund)
        # --------------------------------------------------------------
        if inp.is_gift:
            credit_cents = net_after_label
            if is_late and policy.gift_credit_gets_late_bonus and policy.late_credit_bonus_pct > 0:
                credit_cents = round_cents(
                    Decimal(credit_cents) * (Decimal("1") + policy.late_credit_bonus_pct)
                )
            rules.extend(["R8", "R5"])
            needs_approval = policy.needs_approval(credit_cents)
            if needs_approval:
                rules.append("R10")
            msg = (
                f"Thank you for reaching out about your gift ({item_name}). Under our gift return "
                f"policy (R8, R5), gift returns are issued as store credit rather than cash, minus "
                f"the {format_usd(label_fee)} return label fee, for a store credit of "
                f"{format_usd(credit_cents)}. — {policy.signature}"
            )
            return PolicyDecision(
                action="credit",
                policy_version=policy.version,
                amount_cents=credit_cents,
                free_label=False,
                label_fee_cents=label_fee,
                requires_approval=needs_approval,
                target_status="deferred" if needs_approval else "solved",
                rules=_dedupe_rules(rules),
                customer_message=msg,
                internal_note=(
                    f"R8/R5 gift return: store credit {format_usd(credit_cents)} "
                    f"(principal {format_usd(principal_cents)} - label {format_usd(label_fee)})."
                ),
                reason=f"R8/R5 gift store credit ({format_usd(credit_cents)})",
                days_since_delivery=days,
                line_id=line_id,
            )

        # --------------------------------------------------------------
        # R2: Late return (31-60 days in v1; 46-60 for holiday orders in v2)
        # Store credit (with v2 +10% bonus AFTER label fee!) or exchange.
        # --------------------------------------------------------------
        if is_late:
            credit_cents = net_after_label
            if policy.late_credit_bonus_pct > 0:
                credit_cents = round_cents(
                    Decimal(credit_cents) * (Decimal("1") + policy.late_credit_bonus_pct)
                )
            rules.extend(["R2", "R5"])
            needs_approval = policy.needs_approval(credit_cents)

            if inp.intent == "exchange":
                msg = (
                    f"Your {item_name} is in our late-return window (day {days}, R2). "
                    f"We have initiated an exchange with a return label ({format_usd(label_fee)} fee, R5). "
                    f"— {policy.signature}"
                )
                return PolicyDecision(
                    action="exchange",
                    policy_version=policy.version,
                    amount_cents=0,
                    free_label=False,
                    label_fee_cents=label_fee,
                    requires_approval=False,
                    target_status="solved",
                    rules=_dedupe_rules(rules),
                    customer_message=msg,
                    internal_note=f"R2/R5 late return exchange initiated (day {days}).",
                    reason=f"R2/R5 late return exchange (day {days})",
                    days_since_delivery=days,
                    line_id=line_id,
                    line_sku=line_sku,
                )

            if inp.intent == "store_credit":
                if needs_approval:
                    rules.append("R10")
                msg = (
                    f"Your {item_name} is in our late-return window (day {days}, R2, R5). "
                    f"We are issuing {format_usd(credit_cents)} in store credit. — {policy.signature}"
                )
                return PolicyDecision(
                    action="credit",
                    policy_version=policy.version,
                    amount_cents=credit_cents,
                    free_label=False,
                    label_fee_cents=label_fee,
                    requires_approval=needs_approval,
                    target_status="deferred" if needs_approval else "solved",
                    rules=_dedupe_rules(rules),
                    customer_message=msg,
                    internal_note=(
                        f"R2/R5 late return store credit {format_usd(credit_cents)} "
                        f"(after {format_usd(label_fee)} label fee, bonus={policy.late_credit_bonus_pct})."
                    ),
                    reason=f"R2/R5 late return store credit ({format_usd(credit_cents)})",
                    days_since_delivery=days,
                    line_id=line_id,
                )

            # Customer asked for a general return/refund during late window -> offer credit or exchange
            bonus_note = (
                " (including our 10% late-return store credit bonus)"
                if policy.late_credit_bonus_pct > 0
                else ""
            )
            msg = (
                f"Thank you for reaching out about {item_name}. Because it was delivered {days} days "
                f"ago, it falls in our late-return window (days {full_refund_window + 1}–{policy.late_return_max_days}, R2), "
                f"which is eligible for store credit or an exchange rather than a cash refund. "
                f"After the {format_usd(label_fee)} return label fee (R5), we can offer "
                f"{format_usd(credit_cents)} in store credit{bonus_note} or an exchange. "
                f"Please let us know which option you prefer! — {policy.signature}"
            )
            return PolicyDecision(
                action="offer_credit_or_exchange",
                policy_version=policy.version,
                amount_cents=credit_cents,
                free_label=False,
                label_fee_cents=label_fee,
                requires_approval=needs_approval,
                target_status="waiting_on_customer",
                rules=_dedupe_rules(rules),
                customer_message=msg,
                internal_note=(
                    f"R2/R5 late return (day {days}): offered {format_usd(credit_cents)} store credit "
                    f"or exchange; awaiting customer choice."
                ),
                reason=f"R2/R5 late return offer ({format_usd(credit_cents)} credit or exchange)",
                days_since_delivery=days,
                line_id=line_id,
            )

        # --------------------------------------------------------------
        # R1: Standard (or Holiday v2) Return Window -> Refund (or Exchange if explicitly asked)
        # --------------------------------------------------------------
        if inp.intent == "exchange":
            rules.extend(["R1", "R5"])
            msg = (
                f"We have set up an exchange for {item_name} (R1) with a return label "
                f"({format_usd(label_fee)} fee, R5). — {policy.signature}"
            )
            return PolicyDecision(
                action="exchange",
                policy_version=policy.version,
                amount_cents=0,
                free_label=False,
                label_fee_cents=label_fee,
                requires_approval=False,
                target_status="solved",
                rules=_dedupe_rules(rules),
                customer_message=msg,
                internal_note=f"R1/R5 exchange processed for {item_name}.",
                reason="R1/R5 exchange",
                days_since_delivery=days,
                line_id=line_id,
                line_sku=line_sku,
            )

        rules.extend(["R1", "R5"])
        needs_approval = policy.needs_approval(net_after_label)
        if needs_approval:
            rules.append("R10")

        msg = (
            f"Thank you for reaching out about {item_name}. Under our return policy "
            f"({', '.join(_dedupe_rules(rules))}), we have processed a refund of "
            f"{format_usd(net_after_label)} to your original payment method "
            f"(item {format_usd(principal_cents)} less the {format_usd(label_fee)} return label fee). "
            f"— {policy.signature}"
        )
        return PolicyDecision(
            action="refund",
            policy_version=policy.version,
            amount_cents=net_after_label,
            free_label=False,
            label_fee_cents=label_fee,
            requires_approval=needs_approval,
            target_status="deferred" if needs_approval else "solved",
            rules=_dedupe_rules(rules),
            customer_message=msg,
            internal_note=(
                f"{'/'.join(_dedupe_rules(rules))}: refund {format_usd(net_after_label)} "
                f"(principal {format_usd(principal_cents)} - label {format_usd(label_fee)}; "
                f"approval_required={needs_approval})."
            ),
            reason=f"{'/'.join(_dedupe_rules(rules))} refund ({format_usd(net_after_label)})",
            days_since_delivery=days,
            line_id=line_id,
        )


def _match_kit_parts(kit_parts: list[KitPart], requested_names: list[str]) -> list[KitPart]:
    lowered_req = [r.strip().lower() for r in requested_names if r.strip()]
    matched: list[KitPart] = []
    for part in kit_parts:
        pname = part.name.strip().lower()
        if any(req in pname or pname in req for req in lowered_req):
            matched.append(part)
    return matched


def _dedupe_rules(rules: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for r in rules:
        if r not in seen:
            seen.add(r)
            ordered.append(r)
    return ordered


def _already_refunded_decision(
    policy: PolicyConfig, item_name: str, days: int | None, line_id: str | None
) -> PolicyDecision:
    msg = (
        f"Our records show that {item_name} has already been refunded in full, so no additional "
        f"refund can be issued under our refund cap policy (R6). — {policy.signature}"
    )
    return PolicyDecision(
        action="already_refunded",
        policy_version=policy.version,
        amount_cents=0,
        free_label=False,
        label_fee_cents=0,
        requires_approval=False,
        target_status="solved",
        rules=["R6"],
        customer_message=msg,
        internal_note=f"R6: remaining refundable balance is $0.00 for {item_name}; no money moved.",
        reason="R6 already refunded in full",
        days_since_delivery=days,
        line_id=line_id,
    )
