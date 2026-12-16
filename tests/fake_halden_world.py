"""In-memory Fake Halden Trail MCP World built directly from observed Sim Hours schemas."""

from __future__ import annotations

import copy
import json
from typing import Any

import httpx

HALDEN_FACTORY_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "view",
        "description": "The solver view: clock, components, evidence, people, actions.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "ask_person",
        "description": "Ask a simulated person a question.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "persona_id": {"type": "string"},
                "question": {"type": "string", "maxLength": 500},
            },
            "required": ["persona_id", "question"],
            "additionalProperties": False,
        },
    },
    {
        "name": "practice_reset",
        "description": "Restore practice world instance.",
        "inputSchema": {"type": "object", "properties": {"instance": {"type": ["string", "null"]}}, "additionalProperties": False},
    },
    {
        "name": "mark_build_complete",
        "description": "Record release and start shift.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "release": {"type": "object"}},
            "required": ["order_id", "release"],
            "additionalProperties": False,
        },
    },
    {
        "name": "report_change_live",
        "description": "Record change release serving traffic.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "version": {"type": "string"}},
            "required": ["order_id", "version"],
            "additionalProperties": False,
        },
    },
]

HALDEN_APP_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "helpdesk_get_ticket",
        "description": "One helpdesk ticket: top-level text holds routine ticket message.",
        "inputSchema": {
            "type": "object",
            "properties": {"ticket_id": {"type": "string"}},
            "required": ["ticket_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "helpdesk_reply",
        "description": "Reply to customer on ticket.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "text": {"type": "string", "maxLength": 2000},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "text", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "helpdesk_note",
        "description": "Add internal note to ticket.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "text": {"type": "string", "maxLength": 2000},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "text", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "helpdesk_set_status",
        "description": "Set ticket status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["open", "waiting_on_customer", "with_person", "solved"],
                },
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "status", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "helpdesk_customer_returns",
        "description": "Count customer returns in last N days.",
        "inputSchema": {
            "type": "object",
            "properties": {"customer": {"type": "string"}, "days": {"type": "integer"}},
            "required": ["customer", "days"],
            "additionalProperties": False,
        },
    },
    {
        "name": "helpdesk_search",
        "description": "Ids of tickets for an order id or customer id.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_get_order",
        "description": "Get order and lines in minor units (US cents).",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_find_orders",
        "description": "Find orders by customer email.",
        "inputSchema": {
            "type": "object",
            "properties": {"email": {"type": "string"}},
            "required": ["email"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_refund",
        "description": "Refund an order line in US cents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "line_id": {"type": "string"},
                "amount": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["order_id", "amount", "reason", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_credit",
        "description": "Issue store credit in US cents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "line_id": {"type": "string"},
                "customer": {"type": "string"},
                "amount": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["order_id", "amount", "reason", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_exchange",
        "description": "Create an exchange for an order line.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "line_id": {"type": "string"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["order_id", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_replacement",
        "description": "Send free replacement for defective item; refuses out_of_stock.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "line_id": {"type": "string"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["order_id", "reason", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "payments_label",
        "description": "Issue return shipping label.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "line_id": {"type": "string"},
                "free": {"type": "boolean"},
                "fee_cents": {"type": "integer"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["order_id", "free", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "teamchat_request_approval",
        "description": "Request approval in a channel (WITHOUT '#').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "subject": {"type": "string"},
                "amount": {"type": "integer", "minimum": 0},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["channel", "subject", "amount", "reason", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "teamchat_get_approval",
        "description": "Get approval request status.",
        "inputSchema": {
            "type": "object",
            "properties": {"approval_id": {"type": "string"}},
            "required": ["approval_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "teamchat_post",
        "description": "Post to teamchat channel.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "text": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["channel", "text", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "policy_list",
        "description": "List policy documents.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "policy_read",
        "description": "Read a policy document.",
        "inputSchema": {
            "type": "object",
            "properties": {"page_id": {"type": "string"}},
            "required": ["page_id"],
            "additionalProperties": False,
        },
    },
]


class FakeHaldenWorld:
    """Realistic MCP Streamable HTTP fake Halden world using {ok, data, error, grade} wrappers."""

    def __init__(
        self,
        *,
        omitted_tools: set[str] | None = None,
        rename_payments_get: bool = False,
        helpdesk_503_failures: int = 0,
        wrap_inner_result: bool = False,
    ) -> None:
        self.omitted_tools = omitted_tools or set()
        self.rename_payments_get = rename_payments_get
        self.helpdesk_503_remaining = helpdesk_503_failures
        self.wrap_inner_result = wrap_inner_result

        self.factory_token = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiZmFjdG9yeSJ9.haldenfact0ry"
        self.app_token = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYXBwIn0.haldenapp0000"

        # Separate practice vs live state
        self._practice_seed_tickets: dict[str, dict[str, Any]] = {}
        self._practice_seed_orders: dict[str, dict[str, Any]] = {}
        self.practice_tickets: dict[str, dict[str, Any]] = {}
        self.practice_orders: dict[str, dict[str, Any]] = {}

        self.tickets: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.customer_returns_map: dict[str, int] = {}

        # Recorded side effects (live instance)
        self.refunds: list[dict[str, Any]] = []
        self.credits: list[dict[str, Any]] = []
        self.exchanges: list[dict[str, Any]] = []
        self.replacements: list[dict[str, Any]] = []
        self.labels: list[dict[str, Any]] = []
        self.approvals: dict[str, dict[str, Any]] = {}
        self.replies: list[dict[str, Any]] = []
        self.notes: list[dict[str, Any]] = []
        self.status_updates: list[dict[str, Any]] = []
        self.practice_resets: int = 0
        self.build_completes: list[dict[str, Any]] = []
        self.change_lives: list[dict[str, Any]] = []
        self.questions_asked: list[dict[str, Any]] = []

        self._idem_cache_live: dict[str, Any] = {}
        self._idem_cache_practice: dict[str, Any] = {}
        self._approval_seq = 0

        # Seed default practice ticket (E1-like) for build-phase smoke test
        self.seed_practice_e1()

    def seed_practice_e1(self) -> None:
        self._practice_seed_orders["PR-O1"] = {
            "order_id": "PR-O1",
            "customer": "practice@example.com",
            "delivered_at": "2026-12-01",
            "shipping_cents": 0,
            "paid_cents": 18_000,
            "refunded_cents": 0,
            "credited_cents": 0,
            "remaining_cents": 18_000,
            "is_gift": False,
            "open_dispute": False,
            "lines": [
                {
                    "line_id": "PR-L1",
                    "name": "Rain jacket",
                    "paid_cents": 18_000,
                    "refunded_cents": 0,
                    "final_sale": False,
                    "in_stock": True,
                }
            ],
        }
        self._practice_seed_tickets["PR-T1"] = {
            "ticket_id": "PR-T1",
            "customer": "practice@example.com",
            "order_id": "PR-O1",
            "text": "Hi, my rain jacket from PR-O1 is too big and unworn. Please refund it.",
            "ticket": {"ticket_id": "PR-T1", "text": "", "status": "open"},
            "replies": [],
            "merged_into": None,
            "status": "open",
            "created_at": "2026-12-13T12:00:00Z",
        }
        self.practice_orders = copy.deepcopy(self._practice_seed_orders)
        self.practice_tickets = copy.deepcopy(self._practice_seed_tickets)

    def add_live_order(self, order: dict[str, Any]) -> None:
        self.orders[order["order_id"]] = copy.deepcopy(order)

    def add_live_ticket(self, ticket: dict[str, Any]) -> None:
        # Enforce spec Gotcha #1: keep ticket.text empty while populating top-level text!
        t = copy.deepcopy(ticket)
        t.setdefault("ticket", {"ticket_id": t["ticket_id"], "text": "", "status": t.get("status", "open")})
        t.setdefault("replies", [])
        t.setdefault("merged_into", None)
        self.tickets[t["ticket_id"]] = t

    def _filtered_app_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for schema in HALDEN_APP_TOOL_SCHEMAS:
            s = copy.deepcopy(schema)
            if self.rename_payments_get and s["name"] == "payments_get_order":
                s["name"] = "payments_get"
            if self.rename_payments_get and s["name"] == "payments_credit":
                s["name"] = "payments_issue_credit"
            if s["name"] in self.omitted_tools:
                continue
            tools.append(s)
        return tools

    def _is_factory(self, request: httpx.Request) -> bool:
        auth = request.headers.get("authorization", "")
        return auth == f"Bearer {self.factory_token}"

    def _ok(self, data: Any) -> dict[str, Any]:
        if self.wrap_inner_result:
            # Matches exact live Sim Hours service-call envelope:
            # {"ok": true, "data": {"status": "ok", "replayed": false, "response": {...}}}
            return {
                "ok": True,
                "data": {"status": "ok", "replayed": False, "response": data},
                "error": None,
                "grade": None,
            }
        return {"ok": True, "data": data, "error": None, "grade": None}

    def _err(self, code: str, message: str = "") -> dict[str, Any]:
        return {"ok": False, "data": None, "error": {"code": code, "message": message or code}, "grade": None}

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        is_factory = self._is_factory(request)

        if method == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-halden", "version": "2.0.1"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            app_tools = self._filtered_app_tools()
            tools = (HALDEN_FACTORY_TOOL_SCHEMAS + app_tools) if is_factory else app_tools
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}},
            )
        if method == "tools/call":
            params = body.get("params") or {}
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}

            # Inject transient 503 outage on helpdesk_get_ticket (live only)
            if not is_factory and name == "helpdesk_get_ticket" and self.helpdesk_503_remaining > 0:
                self.helpdesk_503_remaining -= 1
                return httpx.Response(503, text="helpdesk temporarily unavailable")

            res = self._dispatch_tool(name, args, is_factory=is_factory)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res)}]},
                },
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "not found"}},
        )

    def _dispatch_tool(self, name: str, args: dict[str, Any], *, is_factory: bool) -> dict[str, Any]:
        tickets = self.practice_tickets if is_factory else self.tickets
        orders = self.practice_orders if is_factory else self.orders
        idem_cache = self._idem_cache_practice if is_factory else self._idem_cache_live

        if name == "view":
            return self._ok(
                {
                    "view": {
                        "scenario": {"id": "halden-trail", "title": "Halden Trail returns desk"},
                        "personas": [
                            {
                                "id": "rosa",
                                "display_name": "Rosa Mendes · Head of customer operations",
                                "role": "head-of-customer-operations",
                                "suggested_questions": [
                                    "How do you measure success?",
                                    "Which tickets should come to your team?",
                                ],
                            },
                            {
                                "id": "tomas",
                                "display_name": "Tomás Reyes · Finance lead",
                                "role": "finance-lead",
                                "suggested_questions": ["Which refunds need your approval?"],
                            },
                            {
                                "id": "ivy",
                                "display_name": "Ivy Chen · Support team lead",
                                "role": "support-team-lead",
                                "suggested_questions": [
                                    "How do we handle late returns?",
                                    "How should replies read?",
                                ],
                            },
                            {
                                "id": "sam",
                                "display_name": "Sam Okoro · IT",
                                "role": "it-engineer",
                                "suggested_questions": ["What errors should we expect?"],
                            },
                        ],
                    },
                    "practice_tickets": list(self.practice_tickets.keys()),
                }
            )
        if name == "ask_person":
            self.questions_asked.append(dict(args))
            return self._ok({"answer": "Escalate rejected approvals to a human specialist (with_person)."})
        if name == "practice_reset":
            self.practice_resets += 1
            self.practice_orders = copy.deepcopy(self._practice_seed_orders)
            self.practice_tickets = copy.deepcopy(self._practice_seed_tickets)
            self._idem_cache_practice.clear()
            return self._ok({"reset": True})
        if name == "mark_build_complete":
            self.build_completes.append(copy.deepcopy(args))
            rel = args["release"]
            return self._ok(
                {
                    "order_id": args["order_id"],
                    "product_id": rel.get("product_id"),
                    "version": rel.get("version"),
                    "seq": len(self.build_completes),
                    "repeat": False,
                }
            )
        if name == "report_change_live":
            self.change_lives.append(copy.deepcopy(args))
            return self._ok(
                {
                    "order_id": args["order_id"],
                    "version": args["version"],
                    "seq": 10 + len(self.change_lives),
                }
            )
        if name == "policy_list":
            return self._ok(
                {"pages": [{"id": "returns", "title": "Returns policy (version 1)", "updated": "2026-11-01"}]}
            )
        if name == "policy_read":
            pid = args.get("page_id") or args.get("id") or "returns"
            return self._ok(
                {
                    "id": pid,
                    "text": (
                        "Returns Policy v1: R1 30 days full refund; R2 31-60 days store credit; "
                        "R3 defects 1 year; R5 $8 label fee; R7 15% incomplete deduction; "
                        "R10 $250 approval limit; R11 >3 returns in 90 days escalates."
                    ),
                }
            )

        # Idempotent writes
        idem_key = args.get("idempotency_key")
        if isinstance(idem_key, str) and idem_key:
            cache_key = f"{name}:{idem_key}"
            if cache_key in idem_cache:
                return copy.deepcopy(idem_cache[cache_key])

        def _cache_and_return(resp: dict[str, Any]) -> dict[str, Any]:
            if isinstance(idem_key, str) and idem_key and resp.get("ok"):
                idem_cache[f"{name}:{idem_key}"] = copy.deepcopy(resp)
            return resp

        if name == "helpdesk_get_ticket":
            tid = args["ticket_id"]
            if tid not in tickets:
                return self._err("not_found", f"Ticket {tid} not found")
            return self._ok(copy.deepcopy(tickets[tid]))

        if name == "helpdesk_search":
            q = str(args.get("query") or "").lower()
            matched = [
                tid
                for tid, t in tickets.items()
                if q in str(t.get("customer", "")).lower()
                or q in str(t.get("order_id", "")).lower()
                or q in str(t.get("text", "")).lower()
            ]
            return self._ok({"ticket_ids": matched})

        if name == "helpdesk_customer_returns":
            cust = str(args.get("customer") or "")
            return self._ok({"count": self.customer_returns_map.get(cust, 0)})

        if name == "helpdesk_reply":
            tid = args["ticket_id"]
            if tid in tickets and tickets[tid].get("merged_into"):
                return self._err("ticket_merged")
            rec = {"ticket_id": tid, "text": args["text"], "idempotency_key": idem_key}
            if not is_factory:
                self.replies.append(rec)
            return _cache_and_return(self._ok(rec))

        if name == "helpdesk_note":
            rec = {"ticket_id": args["ticket_id"], "text": args["text"], "idempotency_key": idem_key}
            if not is_factory:
                self.notes.append(rec)
            return _cache_and_return(self._ok(rec))

        if name == "helpdesk_set_status":
            tid = args["ticket_id"]
            if tid in tickets:
                tickets[tid]["status"] = args["status"]
            rec = {"ticket_id": tid, "status": args["status"], "idempotency_key": idem_key}
            if not is_factory:
                self.status_updates.append(rec)
            return _cache_and_return(self._ok(rec))

        if name in ("payments_get_order", "payments_get"):
            oid = args["order_id"]
            if oid not in orders:
                return self._err("not_found", f"Order {oid} not found")
            order_obj = copy.deepcopy(orders[oid])
            if "order" in order_obj:
                return self._ok(order_obj)
            return self._ok({"order": order_obj})

        if name == "payments_find_orders":
            q = str(args.get("query") or args.get("email") or "").lower()
            found = [
                copy.deepcopy(o)
                for o in orders.values()
                if str(o.get("email", "")).lower() == q or str(o.get("customer", "")).lower() == q
            ]
            return self._ok({"orders": found})

        if name == "payments_refund":
            oid = args["order_id"]
            lid = args.get("line_id")
            amt = int(args["amount"])
            order = orders.get(oid)
            if order is None:
                return self._err("not_found")
            raw_lines = order.get("lines")
            if isinstance(raw_lines, dict) and lid in raw_lines:
                line_obj = raw_lines[lid]
                rem = int(line_obj.get("remaining", line_obj.get("paid", 0)))
                if amt > rem:
                    return self._err("exceeds_remaining", f"Refund {amt} exceeds line {lid} remaining {rem}")
                line_obj["refunded"] = int(line_obj.get("refunded", 0)) + amt
                line_obj["remaining"] = max(0, rem - amt)
            else:
                rem = int(order.get("remaining_cents", order.get("paid_cents", 0) + order.get("shipping_cents", 0)))
                if amt > rem:
                    return self._err("exceeds_remaining", f"Refund {amt} exceeds remaining {rem}")
                order["refunded_cents"] = int(order.get("refunded_cents", 0)) + amt
                order["remaining_cents"] = max(0, rem - amt)
            rec = dict(args)
            if not is_factory:
                self.refunds.append(rec)
            return _cache_and_return(self._ok({"refund_id": f"ref-{len(self.refunds)}", **rec}))

        if name in ("payments_credit", "payments_issue_credit"):
            rec = dict(args)
            if not is_factory:
                self.credits.append(rec)
            return _cache_and_return(self._ok({"credit_id": f"crd-{len(self.credits)}", **rec}))

        if name == "payments_exchange":
            rec = dict(args)
            if not is_factory:
                self.exchanges.append(rec)
            return _cache_and_return(self._ok({"exchange_id": f"exc-{len(self.exchanges)}", **rec}))

        if name == "payments_replacement":
            oid = args["order_id"]
            lid = args.get("line_id")
            order = orders.get(oid)
            if order is None:
                return self._err("not_found")
            raw_lines = order.get("lines") or []
            if isinstance(raw_lines, dict):
                target = raw_lines.get(lid) if lid in raw_lines else next(iter(raw_lines.values()), None)
            else:
                target = next((ln for ln in raw_lines if ln.get("line_id") == lid), raw_lines[0] if raw_lines else None)
            if target is not None and not target.get("in_stock", True):
                return self._err("out_of_stock", "Replacement item is out of stock")
            rec = dict(args)
            if not is_factory:
                self.replacements.append(rec)
            return _cache_and_return(self._ok({"replacement_id": f"rep-{len(self.replacements)}", **rec}))

        if name == "payments_label":
            rec = dict(args)
            if not is_factory:
                self.labels.append(rec)
            return _cache_and_return(self._ok({"label_id": f"lbl-{len(self.labels)}", **rec}))

        if name == "teamchat_request_approval":
            # Critical spec rule #2: '#' prefix returns channel_unknown!
            if str(args.get("channel", "")).startswith("#"):
                return self._err("channel_unknown", "Channel must not start with #")
            self._approval_seq += 1
            apr_id = f"apr-{self._approval_seq}"
            rec = {"approval_id": apr_id, "status": "pending", **args}
            if not is_factory:
                self.approvals[apr_id] = rec
            return _cache_and_return(self._ok(rec))

        if name == "teamchat_get_approval":
            apr = self.approvals.get(args["approval_id"])
            return self._ok(apr) if apr else self._err("not_found")

        if name == "teamchat_post":
            if str(args.get("channel", "")).startswith("#"):
                return self._err("channel_unknown")
            return _cache_and_return(self._ok(dict(args)))

        return self._err("unknown_tool", f"Unknown tool: {name}")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)
