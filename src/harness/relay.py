"""Relay transport loop for https://simhours.10academy.org/api/mcp/relay."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from harness.backoff import backoff_delay

from harness.config import HarnessConfig
from harness.front_door import FrontDoor, FrontDoorError
from harness.mcp_client import DEFAULT_MCP_TIMEOUT, MCPError, MCPHttpClient
from harness.redaction import redact_data, redact_string, sanitize_relay_output
from harness.storage import StateStore

logger = logging.getLogger(__name__)


def _extract_sent_wall_ms(item: dict[str, Any]) -> int | None:
    """Extract delivery sent_wall_ms (int ms since epoch) from Relay envelope."""
    raw_ms = item.get("sent_wall_ms")
    if isinstance(raw_ms, (int, float)) and raw_ms > 0:
        return int(raw_ms)
    sent_at = item.get("sent_at")
    if isinstance(sent_at, str) and sent_at.strip():
        try:
            iso = sent_at.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    deadline_ms = item.get("deadline_ms")
    if isinstance(deadline_ms, (int, float)) and deadline_ms > 60_000:
        return int(deadline_ms) - 60_000
    return None


def _case_insensitive_header(headers: Any, target: str) -> str | None:
    if not isinstance(headers, dict):
        return None
    target_lower = target.lower()
    for k, v in headers.items():
        if str(k).lower() == target_lower and isinstance(v, str) and v.strip():
            return v.strip()
    return None


def extract_call_request(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extract (tool_name, arguments) from a Relay kind='call' envelope."""
    nested_call = item.get("call") if isinstance(item.get("call"), dict) else None
    source = nested_call or item

    tool_name = ""
    for key in ("tool", "name", "tool_name", "method"):
        val = source.get(key)
        if isinstance(val, str) and val.strip():
            tool_name = val.strip()
            break

    if not tool_name and isinstance(item.get("payload"), dict):
        for key in ("tool", "name", "tool_name", "method"):
            val = item["payload"].get(key)
            if isinstance(val, str) and val.strip():
                tool_name = val.strip()
                break

    arguments: dict[str, Any] = {}
    for key in ("input", "arguments", "args", "params", "payload"):
        val = source.get(key)
        if isinstance(val, dict):
            # If payload wrapped {tool, arguments}, unwrap inner arguments.
            if key == "payload" and not any(
                k in source for k in ("tool", "name", "tool_name", "method")
            ):
                inner = (
                    val.get("input")
                    or val.get("arguments")
                    or val.get("args")
                    or val.get("params")
                )
                arguments = inner if isinstance(inner, dict) else {}
            else:
                arguments = val
            break

    return tool_name, arguments


def extract_webhook_request(
    item: dict[str, Any], message_id: str
) -> tuple[str, str, dict[str, Any], str | None]:
    """Extract (webhook_id, event_type, payload, run_id) from a Relay kind='webhook' envelope."""
    raw_payload: Any = None
    for key in ("payload", "body", "event", "webhook"):
        if key in item and item[key] is not None:
            raw_payload = item[key]
            break

    if isinstance(raw_payload, str):
        try:
            raw_payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            raw_payload = {"raw_body": raw_payload}

    if isinstance(raw_payload, dict):
        payload = raw_payload
    else:
        payload = {
            k: v
            for k, v in item.items()
            if k not in ("message_id", "id", "kind", "headers", "sent_wall_ms")
        }

    webhook_id = (
        (item.get("webhook_id") if isinstance(item.get("webhook_id"), str) else None)
        or _case_insensitive_header(item.get("headers"), "webhook-id")
        or (payload.get("webhook_id") if isinstance(payload.get("webhook_id"), str) else None)
        or message_id
    )
    webhook_id = webhook_id.strip() or message_id

    event_type = ""
    for candidate in (
        payload.get("type"),
        item.get("event_type"),
        item.get("webhook_type"),
        item.get("type"),
    ):
        if isinstance(candidate, str) and candidate.strip() and candidate.strip() != "webhook":
            event_type = candidate.strip()
            break
    if not event_type:
        event_type = "unknown"

    run_id: str | None = None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    for candidate in (item.get("run_id"), payload.get("run_id"), data.get("run_id")):
        if isinstance(candidate, str) and candidate.strip():
            run_id = candidate.strip()
            break

    return webhook_id, event_type, payload, run_id


class RelayWorker:
    """Async Relay transport loop connecting /api/mcp/relay to the transport-agnostic FrontDoor."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        front_door: FrontDoor,
        *,
        relay_key: str,
        relay_client: MCPHttpClient | None = None,
        relay_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.front_door = front_door
        self._owns_client = relay_client is None
        self.relay_client = relay_client or MCPHttpClient(
            config.relay_url,
            bearer_token=relay_key,
            timeout=DEFAULT_MCP_TIMEOUT,
            transport=relay_transport,
        )

        self._stop_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._in_flight_events: dict[str, asyncio.Event] = {}

    def stop(self) -> None:
        self._stop_event.set()

    async def aclose(self) -> None:
        self.stop()
        if self._active_tasks:
            await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
        await self.front_door.drain_background_tasks(timeout=10.0)
        if self._owns_client:
            await self.relay_client.aclose()

    def _spawn_dispatch(self, item: dict[str, Any]) -> asyncio.Task[None]:
        task = asyncio.create_task(self.handle_item(item))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    async def discover_relay_tools(self) -> list[dict[str, Any]]:
        """Initialize Relay MCP session and log advertised Relay tool names/schemas."""
        await self.relay_client.ensure_initialized()
        tools = await self.relay_client.list_tools()
        tool_names = [str(t.get("name")) for t in tools if isinstance(t, dict)]
        logger.info(
            "Relay connected (env=%s mode=%s session=%s tools=%s)",
            self.config.env,
            self.config.mode,
            "present" if self.relay_client.session_id else "none",
            tool_names,
        )
        self.store.append_relay_envelope_log(
            {
                "direction": "relay_tools_list",
                "env": self.config.env,
                "mode": self.config.mode,
                "tool_names": tool_names,
                "tools": redact_data(tools),
            }
        )
        return tools

    async def poll_once(self) -> bool:
        """Execute one endpoint_inbox_next -> ack -> concurrent dispatch cycle.

        Returns True if an item was received, False if inbox was empty.
        """
        result = await self.relay_client.call_tool(
            "endpoint_inbox_next",
            {"wait_s": self.config.poll_wait_s},
            retry_on_404=True,
        )
        item = result.get("item") if isinstance(result, dict) else None
        if not isinstance(item, dict):
            return False

        redacted_item = redact_data(item)
        message_id = str(item.get("message_id") or item.get("id") or "").strip()
        kind = str(item.get("kind") or "").strip()

        logger.info(
            "Relay inbox item received: message_id=%s kind=%s keys=%s",
            message_id or "<missing>",
            kind or "<missing>",
            sorted(item.keys()),
        )
        self.store.append_relay_envelope_log(
            {
                "direction": "inbound",
                "message_id": message_id,
                "kind": kind,
                "keys": sorted(item.keys()),
                "item": redacted_item,
            }
        )

        if not message_id:
            logger.warning("Skipping Relay item without message_id: %s", redacted_item)
            return True

        # Capture wall-clock receipt timestamp immediately before dispatch (A4 + Addendum #2)
        item = {**item, "_receipt_wall_ms": int(time.time() * 1000)}
        # Dispatch FIRST (0ms delay), and send endpoint_inbox_ack concurrently in background
        # so fast 5s-deadline calls (health/describe/order_status) never burn a serial RTT on ack!
        self._spawn_dispatch(item)
        self._spawn_ack(message_id)
        return True

    def _spawn_ack(self, message_id: str) -> asyncio.Task[None]:
        async def _do_ack() -> None:
            try:
                await self.relay_client.call_tool(
                    "endpoint_inbox_ack",
                    {"message_id": message_id},
                    retry_on_404=True,
                )
            except Exception as exc:
                logger.warning(
                    "endpoint_inbox_ack failed for message_id=%s: %s",
                    message_id,
                    redact_string(str(exc)),
                )

        task = asyncio.create_task(_do_ack())
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    async def handle_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """Process one Relay item with message_id deduplication and reply via endpoint_reply."""
        message_id = str(item.get("message_id") or item.get("id") or "").strip()
        kind = str(item.get("kind") or "").strip()

        claimed, existing = self.store.claim_relay_message(message_id, kind)
        if not claimed and existing is not None:
            if existing.status == "in_flight":
                in_flight_ev = self._in_flight_events.get(message_id)
                if in_flight_ev is not None:
                    await in_flight_ev.wait()
                    existing = self.store.get_relay_message(message_id)

            if existing is not None and existing.status == "completed":
                logger.info(
                    "Duplicate Relay message_id=%s (kind=%s); returning cached first output.",
                    message_id,
                    kind,
                )
                return await self._send_reply(
                    message_id,
                    output=existing.output,
                    error=existing.error,
                )

        # New message (or orphaned in_flight from a previous crashed run)
        done_event = asyncio.Event()
        self._in_flight_events[message_id] = done_event
        output: dict[str, Any] | None = None
        error: dict[str, Any] | None = None
        try:
            raw_output = await self._dispatch_kind(item, message_id, kind)
            output = sanitize_relay_output(raw_output)
        except FrontDoorError as exc:
            error = {
                "code": exc.code,
                "message": redact_string(exc.message)[:500],
            }
        except Exception as exc:
            logger.exception(
                "Unhandled error handling Relay item message_id=%s kind=%s: %s",
                message_id,
                kind,
                redact_string(str(exc)),
            )
            error = {
                "code": "internal_error",
                "message": redact_string(str(exc))[:500],
            }
        finally:
            self.store.complete_relay_message(message_id, output=output, error=error)
            done_event.set()
            self._in_flight_events.pop(message_id, None)

        return await self._send_reply(message_id, output=output, error=error)

    async def _dispatch_kind(
        self, item: dict[str, Any], message_id: str, kind: str
    ) -> dict[str, Any]:
        if kind == "call":
            tool_name, arguments = extract_call_request(item)
            if not tool_name:
                raise FrontDoorError(
                    "invalid_envelope",
                    f"Relay call item missing tool name (keys={sorted(item.keys())}).",
                )
            if tool_name == "order_status" and "run_id" not in arguments:
                env_run_id = item.get("run_id")
                if isinstance(env_run_id, str) and env_run_id.strip():
                    arguments = {**arguments, "run_id": env_run_id.strip()}
            sent_wall_ms = _extract_sent_wall_ms(item)
            receipt_wall_ms = (
                int(item["_receipt_wall_ms"])
                if isinstance(item.get("_receipt_wall_ms"), (int, float))
                else int(time.time() * 1000)
            )
            return await self.front_door.dispatch_call(
                tool_name,
                arguments,
                sent_wall_ms=sent_wall_ms,
                receipt_wall_ms=receipt_wall_ms,
            )

        if kind == "health":
            tool_name, arguments = extract_call_request(item)
            if tool_name == "describe":
                return await self.front_door.describe(arguments)
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else item
            return await self.front_door.handle_health(payload)

        if kind == "probe":
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else item
            return await self.front_door.handle_probe(payload)

        if kind == "webhook":
            webhook_id, event_type, payload, run_id = extract_webhook_request(item, message_id)
            await self.front_door.handle_webhook(
                webhook_id=webhook_id,
                event_type=event_type,
                payload=payload,
                run_id=run_id,
            )
            # Observed Relay endpoint_reply contract: reply {} fast after durable outbox write.
            return {}

        raise FrontDoorError("unsupported_kind", f"Unsupported Relay item kind: {kind!r}")

    async def _send_reply(
        self,
        message_id: str,
        *,
        output: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"message_id": message_id}
        if error is not None:
            args["error"] = error
        else:
            args["output"] = sanitize_relay_output({} if output is None else output)

        reply_result: Any = None
        for attempt in range(1, 6):
            delay = backoff_delay(attempt, base_s=0.5) if attempt < 5 else 0.0
            try:
                reply_result = await self.relay_client.call_tool(
                    "endpoint_reply",
                    args,
                    retry_on_404=True,
                )
                break
            except (MCPError, httpx.HTTPError, asyncio.TimeoutError) as exc:
                msg = str(exc)
                transient = isinstance(exc, (httpx.HTTPError, asyncio.TimeoutError)) or any(
                    code in msg for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429")
                )
                if transient and delay > 0:
                    logger.warning(
                        "endpoint_reply transient error for message_id=%s (attempt %d, retry in %.1fs): %s",
                        message_id,
                        attempt,
                        delay,
                        redact_string(msg)[:200],
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        self.store.append_relay_envelope_log(
            {
                "direction": "outbound_reply",
                "message_id": message_id,
                "has_error": error is not None,
                "reply_status": redact_data(reply_result),
            }
        )
        return reply_result if isinstance(reply_result, dict) else {"result": reply_result}

    async def send_run_webhook(
        self,
        *,
        run_id: str,
        webhook_id: str,
        event_type: str,
        data: dict[str, Any],
        in_reply_to: str | None = None,
    ) -> Any:
        """Send an optional inbound progress webhook over Relay via run_webhook_send."""
        args: dict[str, Any] = {
            "run_id": run_id,
            "webhook_id": webhook_id,
            "type": event_type,
            "data": data,
        }
        if in_reply_to:
            args["in_reply_to"] = in_reply_to
        return await self.relay_client.call_tool("run_webhook_send", args, retry_on_404=True)

    async def _poll_worker(self, worker_idx: int) -> None:
        fail_count = 0
        backoff_s = backoff_delay(1)
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
                fail_count = 0
                backoff_s = backoff_delay(1)
            except asyncio.CancelledError:
                break
            except (httpx.HTTPError, MCPError) as exc:
                msg = redact_string(str(exc))
                if "MCP HTTP 401" in msg or "MCP HTTP 403" in msg:
                    logger.error(
                        "Relay authentication failed in worker %d (%s). Stopping.",
                        worker_idx,
                        msg,
                    )
                    self._stop_event.set()
                    raise
                logger.warning(
                    "Relay poll worker %d transient error (retry in %.1fs): %s",
                    worker_idx,
                    backoff_s,
                    msg,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
                except asyncio.TimeoutError:
                    pass
                fail_count += 1
                backoff_s = backoff_delay(fail_count + 1)
            except Exception as exc:
                logger.exception(
                    "Unexpected error in Relay poll worker %d: %s",
                    worker_idx,
                    redact_string(str(exc)),
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
                except asyncio.TimeoutError:
                    pass
                fail_count += 1
                backoff_s = backoff_delay(fail_count + 1)

    async def run_forever(self) -> None:
        """Run up to poll_concurrency (max 4) concurrent Relay poll loops until stopped."""
        init_attempt = 1
        init_backoff = backoff_delay(init_attempt)
        while not self._stop_event.is_set():
            try:
                await self.discover_relay_tools()
                break
            except (MCPError, httpx.HTTPError, asyncio.TimeoutError) as exc:
                logger.warning(
                    "Relay initial connect transient error (retry in %.1fs): %s",
                    init_backoff,
                    redact_string(str(exc))[:200],
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=init_backoff)
                except asyncio.TimeoutError:
                    pass
                init_attempt += 1
                init_backoff = backoff_delay(init_attempt)
        if self._stop_event.is_set():
            await self.aclose()
            return
        workers = [
            asyncio.create_task(self._poll_worker(idx))
            for idx in range(self.config.poll_concurrency)
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self.aclose()
