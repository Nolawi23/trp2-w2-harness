"""Shared pytest fixtures and mock MCP Streamable HTTP transport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from harness.config import HarnessConfig
from harness.front_door import FrontDoor
from harness.storage import StateStore


class MockMCPServer:
    """In-memory MCP Streamable HTTP server for httpx.MockTransport tests."""

    def __init__(
        self,
        *,
        session_id: str | None = "sess-test-001",
        use_sse: bool = False,
        tools: list[dict[str, Any]] | None = None,
        tool_handler: Callable[[str, dict[str, Any], dict[str, str]], Any] | None = None,
        use_structured_content: bool = False,
    ) -> None:
        self.session_id = session_id
        self.use_sse = use_sse
        self.tools = tools or []
        self.tool_handler = tool_handler
        self.use_structured_content = use_structured_content
        self.requests: list[dict[str, Any]] = []
        self.expire_next_call = False

    def _make_response(
        self,
        body_obj: dict[str, Any],
        *,
        status_code: int = 200,
        include_session: bool = False,
        extra_sse_notifications: list[dict[str, Any]] | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if include_session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        if self.use_sse:
            headers["Content-Type"] = "text/event-stream"
            frames: list[str] = []
            for notif in extra_sse_notifications or []:
                frames.append(f"event: message\ndata: {json.dumps(notif)}\n\n")
            frames.append(f"event: message\ndata: {json.dumps(body_obj)}\n\n")
            return httpx.Response(status_code, headers=headers, text="".join(frames))

        headers["Content-Type"] = "application/json"
        return httpx.Response(status_code, headers=headers, json=body_obj)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        headers_lower = {k.lower(): v for k, v in request.headers.items()}
        self.requests.append(
            {
                "url": str(request.url),
                "headers": headers_lower,
                "body": body,
            }
        )

        method = body.get("method")
        req_id = body.get("id")

        if method == "initialize":
            return self._make_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock-mcp", "version": "1.0.0"},
                    },
                },
                include_session=True,
            )

        if method == "notifications/initialized":
            return httpx.Response(202)

        if self.expire_next_call:
            self.expire_next_call = False
            return httpx.Response(404, text="session not found")

        if method == "tools/list":
            return self._make_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": self.tools},
                }
            )

        if method == "tools/call":
            params = body.get("params") or {}
            name = params.get("name", "")
            arguments = params.get("arguments") or {}
            if self.tool_handler is None:
                return self._make_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"isError": True, "content": [{"type": "text", "text": "no handler"}]},
                    }
                )
            raw = self.tool_handler(name, arguments, headers_lower)
            if isinstance(raw, dict) and raw.get("__mcp_raw_result__"):
                result_obj = raw["result"]
            elif self.use_structured_content:
                result_obj = {"structuredContent": raw}
            else:
                result_obj = {
                    "content": [{"type": "text", "text": json.dumps(raw)}],
                }
            return self._make_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": result_obj,
                },
                extra_sse_notifications=(
                    [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}]
                    if self.use_sse
                    else None
                ),
            )

        return self._make_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


@pytest.fixture
def tmp_config(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        env="dev",
        mode="contract_check",
        data_dir=tmp_path,
        poll_wait_s=20,
        poll_concurrency=1,
    )


@pytest.fixture
def store(tmp_config: HarnessConfig) -> StateStore:
    s = StateStore(
        db_path=tmp_config.db_path,  # type: ignore[arg-type]
        deliveries_dir=tmp_config.deliveries_dir,  # type: ignore[arg-type]
        ledger_dir=tmp_config.ledger_dir,  # type: ignore[arg-type]
        logs_dir=tmp_config.logs_dir,  # type: ignore[arg-type]
    )
    yield s
    s.close()


@pytest.fixture
def front_door(tmp_config: HarnessConfig, store: StateStore) -> FrontDoor:
    return FrontDoor(tmp_config, store)


def make_submit_order_args(
    *,
    order_id: str = "ord-001",
    run_id: str = "run-001",
    kind: str = "new_product",
    client_name: str = "Halden Trail",
    request_text: str = "Build support automation",
    virtual_now: str = "2026-12-15T10:00:00+00:00",
    mcp_url: str = "http://synthetic.check-contract.invalid/mcp",
    product_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "order_id": order_id,
        "run_id": run_id,
        "kind": kind,
        "client_name": client_name,
        "request_text": request_text,
        "virtual_now": virtual_now,
        "world": {
            "mcp_url": mcp_url,
            "factory_token": "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiZmFjdG9yeSJ9.factorysig12345",
            "app_token": "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYXBwIn0.appsig12345678",
            "webhook_secret": "whsec_supersecretwebhook123",
            "inbound_url": "https://simhours.10academy.org/api/hooks/runs/run-001",
            "inbound_secret": "whsec_supersecretinbound456",
            "expires_at": "2026-12-15T12:00:00+00:00",
        },
    }
    if product_id is not None:
        payload["product_id"] = product_id
    return payload
