"""Tests for MCP Streamable HTTP client (JSON + SSE, Mcp-Session-Id, timeouts, recovery)."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import MockMCPServer
from harness.mcp_client import (
    DEFAULT_MCP_TIMEOUT,
    MCPHttpClient,
    MCPToolError,
    parse_sse_jsonrpc_messages,
)


def test_default_timeout_prevents_5s_read_timeout() -> None:
    assert DEFAULT_MCP_TIMEOUT.connect == 20.0
    assert DEFAULT_MCP_TIMEOUT.read == 30.0  # Sim Hours tip: ~30 s per world call, then retry
    assert DEFAULT_MCP_TIMEOUT.write == 15.0
    assert DEFAULT_MCP_TIMEOUT.pool == 15.0


def test_parse_sse_jsonrpc_messages_multiline_and_comments() -> None:
    sse = (
        ": keepalive comment\n"
        "event: message\n"
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":2,\n'
        'data: "result":{"content":[{"type":"text","text":"{\\"ok\\":true}"}]}}\n\n'
    )
    msgs = parse_sse_jsonrpc_messages(sse)
    assert len(msgs) == 2
    assert msgs[1]["id"] == 2
    assert "result" in msgs[1]


@pytest.mark.parametrize("use_sse", [False, True])
@pytest.mark.parametrize("use_structured", [False, True])
async def test_mcp_handshake_session_id_and_tool_calls(
    use_sse: bool, use_structured: bool
) -> None:
    def handler(name: str, args: dict[str, Any], headers: dict[str, str]) -> Any:
        assert headers["authorization"] == "Bearer swrelay.v1.testtoken"
        assert headers["mcp-session-id"] == "sess-abc-777"
        return {"echo_tool": name, "echo_args": args}

    server = MockMCPServer(
        session_id="sess-abc-777",
        use_sse=use_sse,
        use_structured_content=use_structured,
        tools=[{"name": "endpoint_inbox_next", "inputSchema": {"type": "object"}}],
        tool_handler=handler,
    )

    async with MCPHttpClient(
        "https://simhours.10academy.org/api/mcp/relay",
        bearer_token="swrelay.v1.testtoken",
        transport=server.transport(),
    ) as client:
        tools = await client.list_tools()
        assert [t["name"] for t in tools] == ["endpoint_inbox_next"]
        assert client.session_id == "sess-abc-777"

        res = await client.call_tool("endpoint_inbox_next", {"wait_s": 20})
        assert res == {"echo_tool": "endpoint_inbox_next", "echo_args": {"wait_s": 20}}

    methods = [r["body"]["method"] for r in server.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
    # Verify Mcp-Session-Id was sent on notifications/initialized and all subsequent calls
    for req in server.requests[1:]:
        assert req["headers"]["mcp-session-id"] == "sess-abc-777"


async def test_mcp_session_404_reinitializes_and_retries() -> None:
    server = MockMCPServer(
        session_id="sess-fresh",
        tools=[{"name": "endpoint_inbox_next"}],
        tool_handler=lambda name, args, headers: {"item": None},
    )

    async with MCPHttpClient(
        "https://simhours.10academy.org/api/mcp/relay",
        bearer_token="swrelay.v1.testtoken",
        transport=server.transport(),
    ) as client:
        await client.initialize()
        server.expire_next_call = True
        res = await client.call_tool("endpoint_inbox_next", {"wait_s": 20}, retry_on_404=True)
        assert res == {"item": None}

    methods = [r["body"]["method"] for r in server.requests]
    assert methods.count("initialize") == 2


async def test_mcp_tool_is_error_raises_mcp_tool_error() -> None:
    server = MockMCPServer(
        tool_handler=lambda name, args, headers: {
            "__mcp_raw_result__": True,
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "build_not_complete"}],
            },
        }
    )

    async with MCPHttpClient(
        "https://world.example/mcp",
        bearer_token="eyJ.token.sig",
        transport=server.transport(),
    ) as client:
        with pytest.raises(MCPToolError) as exc_info:
            await client.call_tool("report_change_live", {"order_id": "o1", "version": "2.0.0"})
        assert "build_not_complete" in str(exc_info.value)
