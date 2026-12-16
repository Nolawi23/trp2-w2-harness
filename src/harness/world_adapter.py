"""Dynamic World Adapter layer: maps logical operations from tools/list, unwraps {ok, data, error, grade}, retries 503."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx

from harness.mcp_client import MCPError, MCPToolError
from harness.redaction import redact_string
from harness.world_client import DiscoveredWorldTools

logger = logging.getLogger(__name__)

# Logical operation -> ordered exact candidate tool names from tools/list.
# Never guess unadvertised names; every mapped tool MUST appear in tools/list.
LOGICAL_OP_CANDIDATES: dict[str, tuple[str, ...]] = {
    "get_ticket": ("helpdesk_get_ticket",),
    "reply": ("helpdesk_reply",),
    "note": ("helpdesk_note",),
    "set_status": ("helpdesk_set_status", "helpdesk_set_ticket_status"),
    "customer_returns": ("helpdesk_customer_returns",),
    "search_tickets": ("helpdesk_search",),
    "merge_ticket": ("helpdesk_merge",),
    "get_order": ("payments_get_order", "payments_get"),
    "find_orders": ("payments_find_orders",),
    "refund": ("payments_refund",),
    "credit": ("payments_credit", "payments_issue_credit"),
    "exchange": ("payments_exchange",),
    "replacement": ("payments_replacement",),
    "label": ("payments_label",),
    "request_approval": ("teamchat_request_approval",),
    "get_approval": ("teamchat_get_approval",),
    "teamchat_post": ("teamchat_post",),
    "policy_list": ("policy_list",),
    "policy_read": ("policy_read",),
}

HALDEN_REQUIRED_OPS: tuple[str, ...] = (
    "get_ticket",
    "get_order",
    "refund",
    "credit",
    "exchange",
    "replacement",
    "label",
    "reply",
    "note",
    "set_status",
    "request_approval",
)

_TRANSIENT_ERROR_TOKENS: tuple[str, ...] = (
    "503",
    "502",
    "504",
    "429",
    "service_unavailable",
    "temporarily_unavailable",
    "unavailable",
    "timeout",
    "rate_limit",
    "helpdesk_unavailable",
)


class MissingWorldOperationsError(RuntimeError):
    """Raised loudly in the BUILD phase when required logical operations are absent from tools/list."""

    def __init__(self, missing_ops: list[str], available_tools: list[str]) -> None:
        self.missing_ops = missing_ops
        self.available_tools = available_tools
        super().__init__(
            f"Build failed: missing required logical world operations {missing_ops}. "
            f"Available tools/list: {available_tools}"
        )


class WorldOperationError(RuntimeError):
    """Domain or protocol error returned by a world service tool."""

    def __init__(
        self,
        operation: str,
        code: str,
        message: str,
        raw: Any = None,
    ) -> None:
        self.operation = operation
        self.code = code
        self.op_message = message
        self.raw = raw
        super().__init__(f"World op {operation!r} failed ({code}): {redact_string(message)}")


@dataclass(slots=True)
class MappedTool:
    logical_op: str
    tool_name: str
    input_schema: dict[str, Any]

    @property
    def properties(self) -> dict[str, Any]:
        props = self.input_schema.get("properties")
        return props if isinstance(props, dict) else {}

    @property
    def required_fields(self) -> set[str]:
        req = self.input_schema.get("required")
        return {str(x) for x in req} if isinstance(req, list) else set()

    @property
    def allows_additional(self) -> bool:
        return self.input_schema.get("additionalProperties", True) is not False


ToolCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]


def _raise_if_error_dict(operation: str, obj: dict[str, Any], raw: Any) -> None:
    """Raise WorldOperationError if a dict carries an explicit service/domain error."""
    status = str(obj.get("status") or "").lower()
    if obj.get("ok") is False or status in ("error", "failed"):
        err = obj.get("error") or obj.get("code") or obj.get("message") or status or "service_error"
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("error") or obj.get("code") or "service_error")
            msg = str(err.get("message") or err.get("detail") or obj.get("message") or code)
        else:
            code = str(obj.get("code") or err)
            msg = str(obj.get("message") or err)
        raise WorldOperationError(operation, code, msg, raw=raw)
    if obj.get("error") is not None and obj.get("error") not in (False, "", {}):
        err = obj["error"]
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("error") or "service_error")
            msg = str(err.get("message") or err.get("detail") or code)
        else:
            code = str(err)
            msg = str(obj.get("message") or err)
        raise WorldOperationError(operation, code, msg, raw=raw)


def unwrap_world_response(operation: str, raw: Any) -> Any:
    """Unwrap Sim Hours {ok, data, error, grade} AND inner service {status, response|result} envelopes."""
    if not isinstance(raw, dict):
        return raw

    cur: Any = raw
    if "ok" in cur:
        if cur.get("ok") is False:
            _raise_if_error_dict(operation, cur, raw)
        if "data" in cur and cur["data"] is not None:
            cur = cur["data"]

    # Unwrap inner Sim Hours service-call wrapper:
    # Live Sim Hours returns {"status": "ok", "replayed": false, "response": {...}, "tool": "..."}
    # (and some endpoints/fixtures use {"status": "ok", "result": {...}}).
    if isinstance(cur, dict):
        inner_payload = (
            cur.get("response")
            if isinstance(cur.get("response"), dict)
            else cur.get("result")
            if isinstance(cur.get("result"), dict)
            else None
        )
        inner_status = str(cur.get("status") or "").lower()
        if inner_status in ("error", "failed") or (cur.get("error") and inner_payload is None):
            # If error details live inside response/result alongside status=error, extract them cleanly.
            if inner_payload is not None and (inner_payload.get("error") or inner_payload.get("code")):
                _raise_if_error_dict(operation, {"status": "error", **inner_payload}, raw)
            _raise_if_error_dict(operation, cur, raw)
        if inner_payload is not None:
            cur = inner_payload
            _raise_if_error_dict(operation, cur, raw)

    return cur


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, WorldOperationError):
        haystack = f"{exc.code} {exc.op_message}".lower()
        return any(tok in haystack for tok in _TRANSIENT_ERROR_TOKENS)
    if isinstance(exc, (MCPError, MCPToolError)):
        haystack = str(exc).lower()
        return any(tok in haystack for tok in _TRANSIENT_ERROR_TOKENS)
    return False


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        try:
            dt = datetime.strptime(raw[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            return None


def extract_ticket_text(ticket_data: dict[str, Any]) -> str:
    """Critical spec rule #1: ALWAYS read top-level `text` first (routine tickets keep ticket.text empty)."""
    top_text = ticket_data.get("text")
    if isinstance(top_text, str) and top_text.strip():
        return top_text
    nested = ticket_data.get("ticket")
    if isinstance(nested, dict):
        nested_text = nested.get("text") or nested.get("body") or nested.get("message")
        if isinstance(nested_text, str) and nested_text.strip():
            return nested_text
    body = ticket_data.get("body") or ticket_data.get("message")
    return body if isinstance(body, str) else ""


class WorldAdapter:
    """Schema-driven logical adapter over a world's discovered tools/list."""

    def __init__(
        self,
        *,
        tool_map: dict[str, MappedTool],
        caller: ToolCaller,
        customer_returns_source: str,
        retry_delays_s: tuple[float, ...] = (0.4, 0.8, 1.6, 3.2, 6.0),
    ) -> None:
        self.tool_map = tool_map
        self._caller = caller
        self.customer_returns_source = customer_returns_source
        self.retry_delays_s = retry_delays_s

    @classmethod
    def from_tool_descriptors(
        cls,
        tools: list[dict[str, Any]],
        *,
        caller: ToolCaller,
        required_ops: tuple[str, ...] = HALDEN_REQUIRED_OPS,
        require_customer_returns: bool = True,
        retry_delays_s: tuple[float, ...] = (0.4, 0.8, 1.6, 3.2, 6.0),
    ) -> WorldAdapter:
        by_name: dict[str, dict[str, Any]] = {}
        for tool in tools:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                by_name[tool["name"]] = tool

        tool_map: dict[str, MappedTool] = {}
        for logical_op, candidates in LOGICAL_OP_CANDIDATES.items():
            for cand in candidates:
                if cand in by_name:
                    schema = by_name[cand].get("inputSchema")
                    tool_map[logical_op] = MappedTool(
                        logical_op=logical_op,
                        tool_name=cand,
                        input_schema=schema if isinstance(schema, dict) else {},
                    )
                    break

        missing = [op for op in required_ops if op not in tool_map]

        # Resolve customer_returns source (direct tool or explicit derivation fallback).
        if "customer_returns" in tool_map:
            cr_source = tool_map["customer_returns"].tool_name
        elif "search_tickets" in tool_map:
            cr_source = f"derived:{tool_map['search_tickets'].tool_name}"
        elif "find_orders" in tool_map:
            cr_source = f"derived:{tool_map['find_orders'].tool_name}"
        else:
            cr_source = "missing"
            if require_customer_returns:
                missing.append("customer_returns(or helpdesk_search/payments_find_orders)")

        if missing:
            raise MissingWorldOperationsError(missing, sorted(by_name.keys()))

        logger.info(
            "WorldAdapter mapped %d logical ops (customer_returns_source=%s): %s",
            len(tool_map),
            cr_source,
            {k: v.tool_name for k, v in sorted(tool_map.items())},
        )
        return cls(
            tool_map=tool_map,
            caller=caller,
            customer_returns_source=cr_source,
            retry_delays_s=retry_delays_s,
        )

    @classmethod
    def from_discovered(
        cls,
        discovered: DiscoveredWorldTools,
        *,
        caller: ToolCaller,
        use_factory_tools: bool = False,
        required_ops: tuple[str, ...] = HALDEN_REQUIRED_OPS,
        require_customer_returns: bool = True,
        retry_delays_s: tuple[float, ...] = (0.4, 0.8, 1.6, 3.2, 6.0),
    ) -> WorldAdapter:
        tools = discovered.factory_tools if use_factory_tools else (
            discovered.app_tools or discovered.factory_tools
        )
        return cls.from_tool_descriptors(
            tools,
            caller=caller,
            required_ops=required_ops,
            require_customer_returns=require_customer_returns,
            retry_delays_s=retry_delays_s,
        )

    def mapping_summary(self) -> dict[str, Any]:
        return {
            "mapped_ops": {op: mt.tool_name for op, mt in sorted(self.tool_map.items())},
            "customer_returns_source": self.customer_returns_source,
        }

    def has_op(self, logical_op: str) -> bool:
        return logical_op in self.tool_map

    def _require_tool(self, logical_op: str) -> MappedTool:
        mt = self.tool_map.get(logical_op)
        if mt is None:
            raise MissingWorldOperationsError(
                [logical_op], [m.tool_name for m in self.tool_map.values()]
            )
        return mt

    def _build_args(
        self,
        mapped: MappedTool,
        candidates_by_semantic: list[tuple[tuple[str, ...], Any]],
    ) -> dict[str, Any]:
        """Match logical parameters onto the tool's real inputSchema property names."""
        props = mapped.properties
        args: dict[str, Any] = {}
        for aliases, value in candidates_by_semantic:
            if value is None:
                continue
            if props:
                matched_key: str | None = None
                for alias in aliases:
                    if alias in props:
                        matched_key = alias
                        break
                if matched_key is not None:
                    args[matched_key] = value
                elif mapped.allows_additional:
                    args[aliases[0]] = value
            else:
                args[aliases[0]] = value
        return args

    async def _call_with_retry(self, mapped: MappedTool, arguments: dict[str, Any]) -> Any:
        attempts = len(self.retry_delays_s) + 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                raw = await self._caller(mapped.tool_name, arguments)
                return unwrap_world_response(mapped.logical_op, raw)
            except Exception as exc:
                last_exc = exc
                if not _is_transient_error(exc) or attempt >= len(self.retry_delays_s):
                    raise
                delay = self.retry_delays_s[attempt]
                logger.warning(
                    "Transient error calling %s (%s), attempt %d/%d; retrying in %.2fs: %s",
                    mapped.tool_name,
                    mapped.logical_op,
                    attempt + 1,
                    attempts,
                    delay,
                    redact_string(str(exc)),
                )
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    # Logical Helpdesk Operations
    # ------------------------------------------------------------------
    async def get_ticket(self, ticket_id: str) -> dict[str, Any]:
        mapped = self._require_tool("get_ticket")
        args = self._build_args(mapped, [(("ticket_id", "id"), ticket_id)])
        data = await self._call_with_retry(mapped, args)
        return data if isinstance(data, dict) else {"ticket_id": ticket_id, "raw": data}

    async def reply(self, *, ticket_id: str, text: str, idempotency_key: str) -> Any:
        mapped = self._require_tool("reply")
        args = self._build_args(
            mapped,
            [
                (("ticket_id", "id"), ticket_id),
                (("text", "body", "message"), text[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def note(self, *, ticket_id: str, text: str, idempotency_key: str) -> Any:
        mapped = self._require_tool("note")
        args = self._build_args(
            mapped,
            [
                (("ticket_id", "id"), ticket_id),
                (("text", "note", "body", "message"), text[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def set_status(self, *, ticket_id: str, status: str, idempotency_key: str) -> Any:
        mapped = self._require_tool("set_status")
        resolved_status = self._resolve_status_enum(mapped, status)
        args = self._build_args(
            mapped,
            [
                (("ticket_id", "id"), ticket_id),
                (("status",), resolved_status),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    @staticmethod
    def _resolve_status_enum(mapped: MappedTool, desired: str) -> str:
        status_prop = mapped.properties.get("status")
        allowed = status_prop.get("enum") if isinstance(status_prop, dict) else None
        if not isinstance(allowed, list) or not allowed:
            return desired
        if desired in allowed:
            return desired
        fallbacks: dict[str, tuple[str, ...]] = {
            "waiting_on_customer": ("pending", "open"),
            "with_person": ("open", "pending"),
            "solved": ("closed",),
            "closed": ("solved",),
        }
        for cand in fallbacks.get(desired, ()):
            if cand in allowed:
                return cand
        return str(allowed[0])

    async def customer_returns(
        self,
        *,
        customer: str,
        days: int = 90,
        virtual_now: str | None = None,
        exclude_ticket_id: str | None = None,
    ) -> tuple[int, str]:
        """Return (prior_returns_count_in_window, source_used)."""
        if not customer or not customer.strip():
            return 0, self.customer_returns_source

        if "customer_returns" in self.tool_map:
            mapped = self.tool_map["customer_returns"]
            args = self._build_args(
                mapped,
                [
                    (("customer", "customer_id", "email", "customer_email"), customer),
                    (("days", "window_days"), days),
                ],
            )
            data = await self._call_with_retry(mapped, args)
            count = _extract_return_count(data)
            return count, mapped.tool_name

        now_dt = _parse_iso_dt(virtual_now) if virtual_now else None
        cutoff_dt = now_dt - timedelta(days=days) if now_dt else None

        if "search_tickets" in self.tool_map:
            mapped = self.tool_map["search_tickets"]
            args = self._build_args(mapped, [(("query", "customer", "customer_id"), customer)])
            data = await self._call_with_retry(mapped, args)
            ticket_ids = _extract_id_list(data)
            count = 0
            for tid in ticket_ids:
                if exclude_ticket_id and tid == exclude_ticket_id:
                    continue
                try:
                    t_data = await self.get_ticket(tid)
                except Exception:
                    continue
                if _is_prior_return_ticket(t_data, cutoff_dt=cutoff_dt):
                    count += 1
            return count, f"derived:{mapped.tool_name}"

        if "find_orders" in self.tool_map:
            mapped = self.tool_map["find_orders"]
            args = self._build_args(
                mapped,
                [(("customer", "email", "customer_email", "query"), customer)],
            )
            data = await self._call_with_retry(mapped, args)
            orders = data if isinstance(data, list) else (
                data.get("orders") if isinstance(data, dict) else []
            )
            count = 0
            for order in orders or []:
                if not isinstance(order, dict):
                    continue
                refunded = int(order.get("refunded") or order.get("refunded_cents") or 0)
                credited = int(order.get("credited") or order.get("credited_cents") or 0)
                if refunded > 0 or credited > 0:
                    order_dt = _parse_iso_dt(
                        order.get("delivered_at") or order.get("updated_at") or order.get("created_at")
                    )
                    if cutoff_dt is None or order_dt is None or order_dt >= cutoff_dt:
                        count += 1
            return count, f"derived:{mapped.tool_name}"

        raise MissingWorldOperationsError(
            ["customer_returns(or helpdesk_search/payments_find_orders)"],
            [m.tool_name for m in self.tool_map.values()],
        )

    # ------------------------------------------------------------------
    # Logical Payments Operations
    # ------------------------------------------------------------------
    async def get_order(self, order_id: str) -> dict[str, Any]:
        mapped = self._require_tool("get_order")
        args = self._build_args(mapped, [(("order_id", "id"), order_id)])
        data = await self._call_with_retry(mapped, args)
        return data if isinstance(data, dict) else {"order_id": order_id, "raw": data}

    async def find_orders(self, *, customer_email: str) -> list[dict[str, Any]]:
        if not self.has_op("find_orders"):
            return []
        mapped = self._require_tool("find_orders")
        args = self._build_args(
            mapped,
            [(("email", "customer_email", "customer", "customer_id", "query"), customer_email)],
        )
        data = await self._call_with_retry(mapped, args)
        items: list[Any] = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ("orders", "order_ids", "ids", "items", "results"):
                val = data.get(key)
                if isinstance(val, list):
                    items = val
                    break
        results: list[dict[str, Any]] = []
        for entry in items:
            if isinstance(entry, dict):
                results.append(entry)
            elif isinstance(entry, str) and entry.strip():
                results.append({"order_id": entry.strip()})
        return results

    async def refund(
        self,
        *,
        order_id: str,
        amount_cents: int,
        reason: str,
        idempotency_key: str,
        line_id: str | None = None,
    ) -> Any:
        mapped = self._require_tool("refund")
        args = self._build_args(
            mapped,
            [
                (("order_id",), order_id),
                (("line_id", "item_id"), line_id),
                (("amount", "amount_cents"), int(amount_cents)),
                (("reason",), reason[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def credit(
        self,
        *,
        order_id: str,
        amount_cents: int,
        reason: str,
        idempotency_key: str,
        customer: str | None = None,
        line_id: str | None = None,
    ) -> Any:
        mapped = self._require_tool("credit")
        args = self._build_args(
            mapped,
            [
                (("order_id",), order_id),
                (("customer", "customer_id", "recipient", "email"), customer),
                (("line_id", "item_id"), line_id),
                (("amount", "amount_cents"), int(amount_cents)),
                (("reason",), reason[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def exchange(
        self,
        *,
        order_id: str,
        line_id: str | None,
        idempotency_key: str,
        new_variant: str | None = None,
        reason: str | None = None,
    ) -> Any:
        mapped = self._require_tool("exchange")
        args = self._build_args(
            mapped,
            [
                (("order_id",), order_id),
                (("line_id", "item_id"), line_id),
                (("new_variant", "variant", "replacement_sku", "sku"), new_variant),
                (("reason",), reason),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def replacement(
        self,
        *,
        order_id: str,
        line_id: str | None,
        reason: str,
        idempotency_key: str,
    ) -> Any:
        mapped = self._require_tool("replacement")
        args = self._build_args(
            mapped,
            [
                (("order_id",), order_id),
                (("line_id", "item_id"), line_id),
                (("reason",), reason[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def label(
        self,
        *,
        order_id: str,
        free: bool,
        idempotency_key: str,
        line_id: str | None = None,
        fee_cents: int | None = None,
    ) -> Any:
        mapped = self._require_tool("label")
        args = self._build_args(
            mapped,
            [
                (("order_id",), order_id),
                (("line_id", "item_id"), line_id),
                (("free", "is_free", "waive_fee"), free),
                (("fee", "fee_cents", "cost_cents"), 0 if free else fee_cents),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    # ------------------------------------------------------------------
    # Logical Teamchat & Policy Operations
    # ------------------------------------------------------------------
    async def request_approval(
        self,
        *,
        channel: str,
        subject: str,
        amount_cents: int,
        reason: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        mapped = self._require_tool("request_approval")
        # Critical spec rule #2: pass channel WITHOUT '#' (e.g. "refund-approvals").
        clean_channel = channel.lstrip("#").strip() or "refund-approvals"
        args = self._build_args(
            mapped,
            [
                (("channel",), clean_channel),
                (("subject",), subject[:200]),
                (("amount", "amount_cents"), int(amount_cents)),
                (("reason",), reason[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        data = await self._call_with_retry(mapped, args)
        return data if isinstance(data, dict) else {"raw": data}

    async def get_approval(self, approval_id: str) -> dict[str, Any]:
        mapped = self._require_tool("get_approval")
        args = self._build_args(mapped, [(("approval_id", "id"), approval_id)])
        data = await self._call_with_retry(mapped, args)
        return data if isinstance(data, dict) else {"approval_id": approval_id, "raw": data}

    async def teamchat_post(
        self, *, channel: str, text: str, idempotency_key: str
    ) -> Any:
        mapped = self._require_tool("teamchat_post")
        clean_channel = channel.lstrip("#").strip()
        args = self._build_args(
            mapped,
            [
                (("channel",), clean_channel),
                (("text", "message"), text[:2000]),
                (("idempotency_key",), idempotency_key),
            ],
        )
        return await self._call_with_retry(mapped, args)

    async def policy_list(self) -> Any:
        if not self.has_op("policy_list"):
            return []
        mapped = self._require_tool("policy_list")
        return await self._call_with_retry(mapped, {})

    async def policy_read(self, doc_id: str) -> Any:
        if not self.has_op("policy_read"):
            return None
        mapped = self._require_tool("policy_read")
        args = self._build_args(
            mapped, [(("page_id", "id", "doc_id", "name", "slug", "path"), doc_id)]
        )
        return await self._call_with_retry(mapped, args)


def _extract_return_count(data: Any) -> int:
    if isinstance(data, int):
        return data
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("count", "return_count", "returns_count", "total"):
            val = data.get(key)
            if isinstance(val, int):
                return val
        for key in ("returns", "items", "tickets"):
            val = data.get(key)
            if isinstance(val, list):
                return len(val)
    return 0


def _extract_id_list(data: Any) -> list[str]:
    if isinstance(data, list):
        return [str(x["ticket_id"] if isinstance(x, dict) and "ticket_id" in x else x) for x in data]
    if isinstance(data, dict):
        for key in ("ticket_ids", "ids", "tickets", "items"):
            val = data.get(key)
            if isinstance(val, list):
                return [
                    str(x["ticket_id"] if isinstance(x, dict) and "ticket_id" in x else x)
                    for x in val
                ]
    return []


def _is_prior_return_ticket(ticket_data: dict[str, Any], *, cutoff_dt: datetime | None) -> bool:
    status = str(
        ticket_data.get("status")
        or (ticket_data.get("ticket") or {}).get("status")
        or ""
    ).lower()
    if status not in ("solved", "closed"):
        return False
    ts = (
        ticket_data.get("created_at")
        or ticket_data.get("updated_at")
        or (ticket_data.get("ticket") or {}).get("created_at")
    )
    dt = _parse_iso_dt(ts)
    if cutoff_dt is not None and dt is not None and dt < cutoff_dt:
        return False
    text = extract_ticket_text(ticket_data).lower()
    return any(w in text for w in ("return", "refund", "exchange", "credit", "replace"))
