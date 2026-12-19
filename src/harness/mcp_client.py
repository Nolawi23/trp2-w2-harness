"""MCP Streamable HTTP client shared by Relay and World endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx

from harness.backoff import backoff_delay, parse_retry_after

from harness.config import HARNESS_NAME, HARNESS_VERSION
from harness.redaction import redact_string

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_MCP_TIMEOUT = httpx.Timeout(connect=20.0, read=30.0, write=15.0, pool=15.0)


class MCPError(RuntimeError):
    """Base error for MCP client failures."""


class MCPRpcError(MCPError):
    """JSON-RPC error returned by an MCP server."""

    def __init__(self, code: int | str, message: str, data: Any = None) -> None:
        self.code = code
        self.rpc_message = message
        self.data = data
        super().__init__(f"MCP JSON-RPC error ({code}): {redact_string(message)}")


class MCPToolError(MCPError):
    """Tool-level error (isError=true) returned by tools/call."""

    def __init__(self, tool_name: str, message: str, raw_result: Any = None) -> None:
        self.tool_name = tool_name
        self.tool_message = message
        self.raw_result = raw_result
        super().__init__(f"MCP tool {tool_name!r} failed: {redact_string(message)}")


def parse_sse_jsonrpc_messages(body_text: str) -> list[dict[str, Any]]:
    """Parse one or more JSON-RPC objects from a text/event-stream (SSE) payload."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw or raw == "[DONE]":
            return
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MCPError(f"Invalid JSON in SSE event: {exc}") from exc
        if isinstance(parsed, dict):
            messages.append(parsed)
        elif isinstance(parsed, list):
            messages.extend(item for item in parsed if isinstance(item, dict))

    for raw_line in body_text.splitlines():
        line = raw_line.rstrip("\r")
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            payload = line[5:]
            if payload.startswith(" "):
                payload = payload[1:]
            data_lines.append(payload)

    _flush()
    return messages


def extract_tool_result(tool_name: str, rpc_result: Any) -> Any:
    """Extract structured dict/value from an MCP tools/call result payload."""
    if not isinstance(rpc_result, dict):
        return rpc_result

    if rpc_result.get("isError"):
        error_text = _extract_text_from_content(rpc_result.get("content"))
        if not error_text:
            error_text = json.dumps(rpc_result, ensure_ascii=False)
        raise MCPToolError(tool_name, error_text, raw_result=rpc_result)

    structured = rpc_result.get("structuredContent")
    if structured is not None:
        return structured

    content = rpc_result.get("content")
    if isinstance(content, list):
        text = _extract_text_from_content(content)
        if text is not None:
            stripped = text.strip()
            if not stripped:
                return {}
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return {"text": text}
        return {}

    return rpc_result


def _extract_text_from_content(content: Any) -> str | None:
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    if not parts:
        return None
    return "\n".join(parts)


class MCPHttpClient:
    """Async MCP Streamable HTTP client with session tracking and JSON/SSE parsing."""

    def __init__(
        self,
        url: str,
        *,
        bearer_token: str | None = None,
        timeout: httpx.Timeout | None = None,
        client_name: str = HARNESS_NAME,
        client_version: str = HARNESS_VERSION,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url
        self._bearer_token = bearer_token
        self.timeout = timeout or DEFAULT_MCP_TIMEOUT
        self.client_name = client_name
        self.client_version = client_version

        self._session_id: str | None = None
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._req_id = 0
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            limits=httpx.Limits(
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=60.0,
            ),
            transport=transport,
        )

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def initialized(self) -> bool:
        return self._initialized

    async def __aenter__(self) -> MCPHttpClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _capture_session_id(self, response: httpx.Response) -> None:
        sid = response.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid.strip()

    def _parse_response(self, response: httpx.Response, request_id: int) -> dict[str, Any]:
        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            envelopes = parse_sse_jsonrpc_messages(response.text)
            if not envelopes:
                raise MCPError("Empty SSE stream returned by MCP server.")
            for env in envelopes:
                if env.get("id") == request_id:
                    return env
            for env in reversed(envelopes):
                if "result" in env or "error" in env:
                    return env
            return envelopes[-1]

        if not response.content:
            return {}

        try:
            parsed = response.json()
        except ValueError as exc:
            raise MCPError(
                f"Failed to parse MCP JSON response (status={response.status_code}, "
                f"content-type={content_type!r}): {exc}"
            ) from exc
        if isinstance(parsed, list):
            for env in parsed:
                if isinstance(env, dict) and env.get("id") == request_id:
                    return env
            raise MCPError("Batch JSON-RPC response did not contain matching request id.")
        if not isinstance(parsed, dict):
            raise MCPError(f"Unexpected JSON-RPC response type: {type(parsed).__name__}")
        return parsed

    async def _post_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        expect_response: bool = True,
    ) -> dict[str, Any]:
        tool_name = str((payload.get("params") or {}).get("name") or "")
        # Long-poll endpoint_inbox_next is retried by RelayWorker._poll_worker itself;
        # all other RPCs (initialize, tools/list, world calls, endpoint_reply) retry transient 5xx/network hiccups.
        max_attempts = 1 if tool_name == "endpoint_inbox_next" else 5
        response: httpx.Response | None = None
        for attempt in range(1, max_attempts + 1):
            delay = backoff_delay(attempt) if attempt < max_attempts else 0.0
            try:
                response = await self._client.post(
                    self.url,
                    json=payload,
                    headers=self._headers(),
                )
            except (httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                if delay > 0:
                    logger.warning(
                        "MCP transient transport error (%s) on %s/%s (attempt %d, retry in %.1fs)",
                        type(exc).__name__,
                        payload.get("method"),
                        tool_name or "-",
                        attempt,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            if response.status_code in (429, 502, 503, 504) and delay > 0:
                delay = backoff_delay(attempt, retry_after_s=parse_retry_after(response.headers.get("retry-after")))
                logger.warning(
                    "MCP transient HTTP %d on %s/%s (attempt %d, retry in %.1fs)",
                    response.status_code,
                    payload.get("method"),
                    tool_name or "-",
                    attempt,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            break
        assert response is not None
        self._capture_session_id(response)

        if not expect_response and response.status_code in (200, 202, 204):
            return {}

        if response.status_code >= 400:
            body_preview = redact_string(response.text[:300])
            raise MCPError(
                f"MCP HTTP {response.status_code} from {self.url}: {body_preview}"
            )

        if not expect_response:
            return {}

        req_id = payload.get("id")
        envelope = self._parse_response(response, req_id)
        if "error" in envelope and envelope["error"] is not None:
            err = envelope["error"]
            if isinstance(err, dict):
                raise MCPRpcError(
                    err.get("code", "unknown"),
                    str(err.get("message", "Unknown JSON-RPC error")),
                    data=err.get("data"),
                )
            raise MCPRpcError("unknown", str(err))
        return envelope

    async def initialize(self, *, force: bool = False) -> dict[str, Any]:
        """Run MCP initialize handshake, persist Mcp-Session-Id, and send notifications/initialized."""
        async with self._init_lock:
            if self._initialized and not force:
                return {}
            self._initialized = False
            self._session_id = None

            init_payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {
                        "name": self.client_name,
                        "version": self.client_version,
                    },
                },
            }
            envelope = await self._post_jsonrpc(init_payload, expect_response=True)

            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
            await self._post_jsonrpc(notif_payload, expect_response=False)
            self._initialized = True
            result = envelope.get("result", {})
            return result if isinstance(result, dict) else {}

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.initialize()

    async def _request_with_session_retry(
        self,
        method: str,
        params: dict[str, Any],
        *,
        retry_on_404: bool = True,
    ) -> dict[str, Any]:
        await self.ensure_initialized()
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params,
        }
        try:
            return await self._post_jsonrpc(payload, expect_response=True)
        except MCPError as exc:
            if retry_on_404 and "MCP HTTP 404" in str(exc):
                logger.warning("MCP session expired (HTTP 404); re-initializing session.")
                await self.initialize(force=True)
                retry_payload = {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": method,
                    "params": params,
                }
                return await self._post_jsonrpc(retry_payload, expect_response=True)
            raise

    async def list_tools(self) -> list[dict[str, Any]]:
        """Call tools/list and return the server's advertised tool descriptors."""
        envelope = await self._request_with_session_retry("tools/list", {})
        result = envelope.get("result", {})
        if isinstance(result, dict) and isinstance(result.get("tools"), list):
            return [t for t in result["tools"] if isinstance(t, dict)]
        return []

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        retry_on_404: bool = False,
    ) -> Any:
        """Call tools/call and parse structuredContent or JSON text content."""
        envelope = await self._request_with_session_retry(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            retry_on_404=retry_on_404,
        )
        return extract_tool_result(name, envelope.get("result", {}))
