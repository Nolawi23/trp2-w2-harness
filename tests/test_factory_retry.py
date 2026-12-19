"""mark_build_complete / report_change_live retry transient platform errors, never run_ended."""
import asyncio

import pytest

from harness import world_client as wc
from harness.mcp_client import MCPToolError


def _client(monkeypatch, errors):
    cls = next(c for c in vars(wc).values() if isinstance(c, type) and hasattr(c, "_call_factory_tool_retrying"))
    obj = cls.__new__(cls)
    calls = []

    async def fake_call(name, arguments, **kw):
        calls.append(name)
        if errors:
            raise errors.pop(0)
        return {"ok": True}

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(obj, "call_factory_tool", fake_call, raising=False)
    monkeypatch.setattr(wc.asyncio, "sleep", no_sleep)
    return obj, calls


def test_retries_internal_error_then_succeeds(monkeypatch):
    err = MCPToolError("mark_build_complete", '{"error":{"code":"internal","message":"the call failed; try again"}}')
    obj, calls = _client(monkeypatch, [err, err])
    res = asyncio.run(obj._call_factory_tool_retrying("mark_build_complete", {"order_id": "o"}))
    assert res == {"ok": True}
    assert len(calls) == 3


def test_never_retries_run_ended(monkeypatch):
    err = MCPToolError("report_change_live", '{"error":{"code":"run_ended","message":"the run has ended"}}')
    obj, calls = _client(monkeypatch, [err])
    with pytest.raises(MCPToolError):
        asyncio.run(obj._call_factory_tool_retrying("report_change_live", {"order_id": "o"}))
    assert len(calls) == 1


def test_gives_up_after_bounded_attempts(monkeypatch):
    err = MCPToolError("mark_build_complete", '{"error":{"code":"internal","message":"try again"}}')
    obj, calls = _client(monkeypatch, [err] * 10)
    with pytest.raises(MCPToolError):
        asyncio.run(obj._call_factory_tool_retrying("mark_build_complete", {"order_id": "o"}))
    assert len(calls) == 6
