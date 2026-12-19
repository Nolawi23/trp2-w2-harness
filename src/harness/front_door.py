"""Transport-agnostic Front Door handlers (factory@1.0.0)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any, Awaitable, Callable

from harness.config import (
    CONTRACT_VERSION,
    MAX_SUMMARY_CHARS,
    VALID_DELIVER_STATUSES,
    VALID_ORDER_KINDS,
    HarnessConfig,
)
from harness.backoff import backoff_delay
from harness.contract_worker import ContractCheckOrderWorker, OrderRunner
from harness.redaction import redact_data, redact_string
from harness.storage import StateStore, utc_now_iso

logger = logging.getLogger(__name__)

DELIVER_GUARD_MS = 50_000
DEFERRED_GUARD_SUMMARY = "deferred: still in progress; the ticket is finished and updated in the background"
DEFERRED_FINISH_MAX_ATTEMPTS = 4
DEFERRED_FINISH_TIMEOUT_S = 30.0

DeliverHandler = Callable[[dict[str, Any], str], Awaitable[dict[str, Any]]]


class FrontDoorError(Exception):
    """Structured error returned to transport callers (Relay error or HTTP 4xx)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class UnknownToolError(FrontDoorError):
    """Raised when an unsupported front-door tool name is invoked."""

    def __init__(self, tool_name: str) -> None:
        super().__init__("unknown_tool", f"Unsupported front door tool: {tool_name!r}")


def deterministic_product_id(
    client_name: str, order_id: str, run_id: str = ""
) -> str:
    """Generate a deterministic, run-scoped, URL-safe product_id for kind='new_product'."""
    slug = re.sub(r"[^a-z0-9]+", "-", client_name.strip().lower()).strip("-")
    slug = slug[:20] or "product"
    run_prefix = re.sub(r"[^a-z0-9]+", "", run_id.strip().lower())[:8]
    digest = hashlib.sha256(f"{client_name}:{run_id}:{order_id}".encode("utf-8")).hexdigest()[:6]
    if run_prefix:
        return f"{slug}-{run_prefix}-{digest}"
    return f"{slug}-{digest}"


def _extract_entity_key(kind: str, payload: dict[str, Any]) -> str | None:
    """Extract a generic entity key for policy pinning; returns None for jobs like schedule.<name>."""
    if kind.startswith("schedule."):
        return None
    for field in ("ticket_id", "entity_id", "case_id", "claim_id", "conversation_id"):
        val = payload.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_webhook_entity_key(event_type: str, data: dict[str, Any]) -> str | None:
    approval_id = data.get("approval_id")
    if isinstance(approval_id, str) and approval_id.strip():
        return f"approval:{approval_id.strip()}"
    refund_id = data.get("refund_id")
    if isinstance(refund_id, str) and refund_id.strip():
        return f"refund:{refund_id.strip()}"
    return None


class FrontDoor:
    """Transport-agnostic factory@1.0.0 Front Door.

    Serves both Relay (Milestone 1+) and $PORT HTTP (Final 2 Sandbox) through identical handlers.
    """

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        *,
        order_runner: OrderRunner | None = None,
        deliver_handler: DeliverHandler | None = None,
        webhook_callback: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.order_runner: OrderRunner = order_runner or ContractCheckOrderWorker(config, store)
        self.deliver_handler = deliver_handler
        self.webhook_callback = webhook_callback
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._deliver_locks: dict[str, asyncio.Lock] = {}

    def set_deliver_handler(self, handler: DeliverHandler | None) -> None:
        self.deliver_handler = handler

    def set_webhook_callback(
        self, callback: Callable[[], Awaitable[None]] | None
    ) -> None:
        self.webhook_callback = callback

    def _track_task(self, coro: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _finish_deferred(
        self,
        first_task: "asyncio.Future[Any] | None",
        *,
        arguments: dict[str, Any],
        served_version: str,
        run_id: str,
        request_id: str,
        ticket_id: str | None,
    ) -> None:
        """A 'deferred' reply is not done: finish the delivery in the background and ledger the outcome.

        Re-dispatch is safe: products key side effects on subject + action (never request_id).
        """
        handler = self.deliver_handler

        async def _run() -> None:
            outcome: dict[str, Any] | None = None
            last_err = ""
            attempts = 0
            if first_task is not None:
                attempts = 1
                try:
                    outcome = await first_task
                except BaseException as exc:  # noqa: BLE001 - logged, then retried
                    last_err = f"{type(exc).__name__}: {exc}"
            while outcome is None and handler is not None and attempts < DEFERRED_FINISH_MAX_ATTEMPTS:
                if attempts:
                    await asyncio.sleep(backoff_delay(attempts))
                attempts += 1
                try:
                    outcome = await asyncio.wait_for(handler(arguments, served_version), timeout=DEFERRED_FINISH_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001
                    last_err = f"{type(exc).__name__}: {exc}"
            self.store.append_ledger_log(
                run_id=run_id,
                stage="deferred_finish",
                status="ok" if outcome is not None else "error",
                details={
                    "request_id": request_id,
                    "ticket_id": ticket_id,
                    "served_by_version": served_version,
                    "attempts": attempts,
                    "final_status": str((outcome or {}).get("status") or "") if isinstance(outcome, dict) else "",
                },
                error=None if outcome is not None else redact_string(last_err)[:300],
            )

        self._track_task(_run())

    async def drain_background_tasks(self, timeout: float = 10.0) -> None:
        """Await all currently scheduled background order tasks (used in tests and shutdown)."""
        if not self._background_tasks:
            return
        tasks = list(self._background_tasks)
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)

    # ------------------------------------------------------------------
    # Front Door Tools (factory@1.0.0)
    # ------------------------------------------------------------------
    async def describe(self, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return factory@1.0.0 descriptor (deadline <= 5 s)."""
        result: dict[str, Any] = {
            "contract_version": CONTRACT_VERSION,
            "name": self.config.name,
            "version": self.config.version,
            "harnesses": list(self.config.harnesses),
            "models": list(self.config.models),
        }
        if self.config.repo_url:
            result["repo_url"] = self.config.repo_url
        return result

    async def submit_order(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Accept a new_product or change order (deadline <= 10 s), idempotent on order_id."""
        if not isinstance(arguments, dict):
            raise FrontDoorError("invalid_arguments", "submit_order arguments must be an object.")

        order_id = str(arguments.get("order_id") or "").strip()
        run_id = str(arguments.get("run_id") or "").strip()
        kind = str(arguments.get("kind") or "").strip()
        client_name = str(arguments.get("client_name") or "").strip()
        request_text = str(arguments.get("request_text") or "")
        virtual_now = str(arguments.get("virtual_now") or "").strip()
        world = arguments.get("world")

        if not order_id:
            raise FrontDoorError("invalid_arguments", "order_id is required.")
        if not run_id:
            raise FrontDoorError("invalid_arguments", "run_id is required.")
        if kind not in VALID_ORDER_KINDS:
            raise FrontDoorError(
                "invalid_arguments",
                f"kind must be one of {sorted(VALID_ORDER_KINDS)}, got {kind!r}.",
            )
        if not client_name:
            raise FrontDoorError("invalid_arguments", "client_name is required.")
        if not isinstance(world, dict):
            raise FrontDoorError("invalid_arguments", "world object is required.")
        if not virtual_now:
            raise FrontDoorError("invalid_arguments", "virtual_now is required.")

        # Idempotent on (run_id, order_id): return cached first response within the same run.
        existing = self.store.get_order(order_id, run_id=run_id)
        if existing is not None:
            return dict(existing.submit_response)

        if kind == "new_product":
            product_id = deterministic_product_id(client_name, order_id, run_id=run_id)
        else:
            incoming_product_id = str(arguments.get("product_id") or "").strip()
            if not incoming_product_id:
                raise FrontDoorError(
                    "invalid_arguments",
                    "product_id is required when kind='change'.",
                )
            product_id = incoming_product_id

        world_mcp_url = str(world.get("mcp_url") or "").strip()
        submit_response: dict[str, Any] = {
            "accepted": True,
            "product_id": product_id,
            "message": f"Order {order_id} accepted ({kind}) for product {product_id}.",
        }

        created, record = self.store.create_order_if_absent(
            order_id=order_id,
            run_id=run_id,
            kind=kind,
            product_id=product_id,
            client_name=client_name,
            request_text=request_text,
            virtual_now=virtual_now,
            world_mcp_url=world_mcp_url,
            submit_response=submit_response,
            initial_state="queued",
            stage="accepted",
            note=f"Order accepted ({kind})",
            release=None,
        )

        if not created:
            return dict(record.submit_response)

        self.store.append_ledger_log(
            run_id=run_id,
            order_id=order_id,
            stage="submit_order",
            status="ok",
            details={
                "kind": kind,
                "product_id": product_id,
                "client_name": client_name,
                "virtual_now": virtual_now,
                "world_mcp_url": world_mcp_url,
                "world_keys": sorted(world.keys()),
            },
        )

        # Schedule background processing immediately so submit_order returns well under 10 s.
        self._track_task(
            self.order_runner.process_order(
                order_id=order_id,
                run_id=run_id,
                kind=kind,
                product_id=product_id,
                client_name=client_name,
                request_text=request_text,
                virtual_now=virtual_now,
                world=dict(world),
            )
        )

        return submit_response

    async def order_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return current order state (deadline <= 5 s). release is ALWAYS a string when present."""
        if not isinstance(arguments, dict):
            raise FrontDoorError("invalid_arguments", "order_status arguments must be an object.")
        order_id = str(arguments.get("order_id") or "").strip()
        run_id_raw = str(arguments.get("run_id") or "").strip()
        run_id_opt = run_id_raw or None
        if not order_id:
            raise FrontDoorError("invalid_arguments", "order_id is required.")

        order = self.store.get_order(order_id, run_id=run_id_opt)
        if order is None:
            return {
                "state": "failed",
                "stage": "unknown",
                "note": f"Unknown order_id: {order_id}",
            }

        response: dict[str, Any] = {"state": order.state}
        if order.stage:
            response["stage"] = str(order.stage)
        if order.note:
            response["note"] = str(order.note)
        if order.release is not None:
            response["release"] = str(order.release)
        return response

    async def deliver(
        self,
        arguments: dict[str, Any],
        *,
        sent_wall_ms: int | None = None,
        receipt_wall_ms: int | None = None,
        guard_ms: int = DELIVER_GUARD_MS,
    ) -> dict[str, Any]:
        """Deliver a runtime event to a product, idempotent on request_id, with sent_wall_ms + 50s guard."""
        if not isinstance(arguments, dict):
            raise FrontDoorError("invalid_arguments", "deliver arguments must be an object.")

        product_id = str(arguments.get("product_id") or "").strip()
        request_id = str(arguments.get("request_id") or "").strip()
        kind = str(arguments.get("kind") or "").strip()
        virtual_now = str(arguments.get("virtual_now") or "").strip()
        payload = arguments.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise FrontDoorError("invalid_arguments", "payload must be an object.")

        if not product_id:
            raise FrontDoorError("invalid_arguments", "product_id is required.")
        if not request_id:
            raise FrontDoorError("invalid_arguments", "request_id is required.")
        if not kind:
            raise FrontDoorError("invalid_arguments", "kind is required.")

        # Fast-path idempotency check scoped by (product_id, request_id).
        existing = self.store.get_delivery(request_id, product_id=product_id)
        if existing is not None:
            return dict(existing.response)

        lock_key = f"{product_id}:{request_id}"
        lock = self._deliver_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            existing = self.store.get_delivery(request_id, product_id=product_id)
            if existing is not None:
                return dict(existing.response)

            received_at = utc_now_iso()
            now_wall_ms = receipt_wall_ms if receipt_wall_ms is not None else int(time.time() * 1000)
            effective_sent_ms = sent_wall_ms if sent_wall_ms is not None else now_wall_ms
            receipt_lag_ms = now_wall_ms - effective_sent_ms
            run_id = self.store.get_product_run_id(product_id) or "synthetic"

            raw_ticket_id = payload.get("ticket_id")
            ticket_id = (
                raw_ticket_id.strip()
                if isinstance(raw_ticket_id, str) and raw_ticket_id.strip()
                else None
            )
            entity_key = _extract_entity_key(kind, payload)

            # Atomically read products.active_version & pin entity inside ONE SQLite transaction
            # (respects Mold's pin_existing_entities setting; schedule.<name> gets active_version).
            served_version = self.store.pin_or_get_entity_policy(
                product_id=product_id,
                entity_key=entity_key,
                first_request_id=request_id,
                fallback_version="1.0.0",
            )

            guard_exception_type: str | None = None
            if self.deliver_handler is not None:
                remaining_s = ((effective_sent_ms + guard_ms) - int(time.time() * 1000)) / 1000.0
                if remaining_s <= 0.05:
                    guard_exception_type = "DeadlineExceededBeforeDispatch"
                    self._finish_deferred(
                        None,
                        arguments=arguments,
                        served_version=served_version,
                        run_id=run_id,
                        request_id=request_id,
                        ticket_id=ticket_id,
                    )
                    logger.warning(
                        "Deliver guard triggered before dispatch for request_id=%s (receipt_lag_ms=%d, guard_ms=%d)",
                        request_id,
                        receipt_lag_ms,
                        guard_ms,
                    )
                    self.store.append_ledger_log(
                        run_id=run_id,
                        stage="deliver_guard",
                        status="deferred",
                        started_at=received_at,
                        ended_at=utc_now_iso(),
                        details={
                            "request_id": request_id,
                            "product_id": product_id,
                            "ticket_id": ticket_id,
                            "served_by_version": served_version,
                            "sent_wall_ms": effective_sent_ms,
                            "receipt_wall_ms": now_wall_ms,
                            "receipt_lag_ms": receipt_lag_ms,
                            "exception_type": guard_exception_type,
                        },
                        error=f"{guard_exception_type}: remaining_s={remaining_s:.3f}",
                    )
                    response = {
                        "request_id": request_id,
                        "status": "deferred",
                        "served_by_version": served_version,
                        "summary": DEFERRED_GUARD_SUMMARY,
                    }
                else:
                    try:
                        handler_task = asyncio.ensure_future(self.deliver_handler(arguments, served_version))
                        try:
                            # shield: a guard timeout must NOT cancel the work; it finishes in the background.
                            raw_response = await asyncio.wait_for(asyncio.shield(handler_task), timeout=remaining_s)
                        except BaseException:
                            self._finish_deferred(
                                handler_task,
                                arguments=arguments,
                                served_version=served_version,
                                run_id=run_id,
                                request_id=request_id,
                                ticket_id=ticket_id,
                            )
                            raise
                        status = str(raw_response.get("status") or "handled")
                        if status not in VALID_DELIVER_STATUSES:
                            status = "handled"
                        summary = str(raw_response.get("summary") or "")[:MAX_SUMMARY_CHARS]
                        served_by = str(raw_response.get("served_by_version") or served_version)
                        response = {
                            "request_id": request_id,
                            "status": status,
                            "served_by_version": served_by,
                            "summary": summary,
                        }
                    except Exception as exc:
                        # A4 + Addendum #2: NEVER reply with an error; log exception_type and defer cleanly!
                        guard_exception_type = type(exc).__name__
                        elapsed_from_sent_ms = int(time.time() * 1000) - effective_sent_ms
                        logger.warning(
                            "Deliver guard caught %s for request_id=%s (elapsed_from_sent_ms=%d, receipt_lag_ms=%d): %s",
                            guard_exception_type,
                            request_id,
                            elapsed_from_sent_ms,
                            receipt_lag_ms,
                            redact_string(str(exc))[:200],
                        )
                        self.store.append_ledger_log(
                            run_id=run_id,
                            stage="deliver_guard",
                            status="deferred",
                            started_at=received_at,
                            ended_at=utc_now_iso(),
                            details={
                                "request_id": request_id,
                                "product_id": product_id,
                                "ticket_id": ticket_id,
                                "served_by_version": served_version,
                                "sent_wall_ms": effective_sent_ms,
                                "receipt_wall_ms": now_wall_ms,
                                "receipt_lag_ms": receipt_lag_ms,
                                "elapsed_from_sent_ms": elapsed_from_sent_ms,
                                "exception_type": guard_exception_type,
                            },
                            error=redact_string(f"{guard_exception_type}: {exc}")[:300],
                        )
                        response = {
                            "request_id": request_id,
                            "status": "deferred",
                            "served_by_version": served_version,
                            "summary": DEFERRED_GUARD_SUMMARY,
                        }
            elif self.config.mode == "contract_check":
                # In contract_check mode, MUST return a valid handled response even for synthetic
                # Check contract orders where no product worker booted.
                summary_parts = [
                    f"Contract-check handled {kind} for product {product_id}",
                    f"(request {request_id}) under release {served_version}.",
                ]
                if ticket_id:
                    summary_parts.append(f"ticket_id={ticket_id}")
                response = {
                    "request_id": request_id,
                    "status": "handled",
                    "served_by_version": served_version,
                    "summary": " ".join(summary_parts)[:MAX_SUMMARY_CHARS],
                }
            else:
                # Default runtime response when no product worker is bound yet.
                response = {
                    "request_id": request_id,
                    "status": "deferred",
                    "served_by_version": served_version,
                    "summary": (
                        f"No product worker attached for {product_id}; deferred {kind}."
                    )[:MAX_SUMMARY_CHARS],
                }

            created, record = self.store.record_delivery_if_absent(
                request_id=request_id,
                product_id=product_id,
                run_id=run_id,
                kind=kind,
                virtual_now=virtual_now,
                ticket_id=ticket_id,
                policy_version=served_version,
                response=response,
            )
            if not created:
                return dict(record.response)

            completed_at = utc_now_iso()
            self.store.append_delivery_log(
                run_id,
                {
                    "request_id": request_id,
                    "product_id": product_id,
                    "kind": kind,
                    "ticket_id": ticket_id,
                    "served_by_version": response["served_by_version"],
                    "status": response["status"],
                    "virtual_now": virtual_now,
                    "received_at": received_at,
                    "completed_at": completed_at,
                    "sent_wall_ms": effective_sent_ms,
                    "receipt_wall_ms": now_wall_ms,
                    "receipt_lag_ms": receipt_lag_ms,
                    "exception_type": guard_exception_type,
                    "summary": response["summary"],
                },
            )
            self.store.append_ledger_log(
                run_id=run_id,
                stage="deliver",
                status="ok",
                started_at=received_at,
                ended_at=completed_at,
                details={
                    "request_id": request_id,
                    "product_id": product_id,
                    "kind": kind,
                    "ticket_id": ticket_id,
                    "served_by_version": response["served_by_version"],
                    "deliver_status": response["status"],
                    "sent_wall_ms": effective_sent_ms,
                    "receipt_wall_ms": now_wall_ms,
                    "receipt_lag_ms": receipt_lag_ms,
                    "exception_type": guard_exception_type,
                },
            )
            return response

    # ------------------------------------------------------------------
    # Transport-agnostic dispatchers for call / health / probe / webhook
    # ------------------------------------------------------------------
    async def dispatch_call(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        sent_wall_ms: int | None = None,
        receipt_wall_ms: int | None = None,
    ) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if tool_name == "describe":
            return await self.describe(args)
        if tool_name == "submit_order":
            return await self.submit_order(args)
        if tool_name == "order_status":
            return await self.order_status(args)
        if tool_name == "deliver":
            return await self.deliver(
                args,
                sent_wall_ms=sent_wall_ms,
                receipt_wall_ms=receipt_wall_ms,
            )
        raise UnknownToolError(tool_name)

    async def handle_health(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "ok",
            "contract_version": CONTRACT_VERSION,
            "name": self.config.name,
            "version": self.config.version,
        }

    async def handle_probe(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": True, "status": "ok"}
        if isinstance(payload, dict):
            for key in ("challenge", "nonce", "echo"):
                val = payload.get(key)
                if isinstance(val, (str, int, float, bool)):
                    result[key] = val
        return result

    async def handle_webhook(
        self,
        *,
        webhook_id: str,
        event_type: str,
        payload: dict[str, Any],
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Durably persist incoming webhook to SQLite outbox BEFORE replying ok/2xx."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        entity_key = _extract_webhook_entity_key(event_type, data)
        started_at = utc_now_iso()

        is_duplicate, record = self.store.enqueue_webhook(
            webhook_id=webhook_id,
            event_type=event_type,
            payload=payload,
            run_id=run_id,
            entity_key=entity_key,
        )
        self.store.append_ledger_log(
            run_id=run_id or "webhooks",
            stage="webhook_ingest",
            status="ok",
            started_at=started_at,
            ended_at=utc_now_iso(),
            details=redact_data(
                {
                    "webhook_id": webhook_id,
                    "entity_key": entity_key,
                    "event_type": event_type,
                    "duplicate": is_duplicate,
                    "outbox_id": record.id,
                }
            ),
        )
        if not is_duplicate and self.webhook_callback is not None:
            self._track_task(self.webhook_callback())

        return {
            "ok": True,
            "received": True,
            "duplicate": is_duplicate,
            "outbox_id": record.id,
        }
