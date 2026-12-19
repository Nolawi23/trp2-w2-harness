"""Dynamic World MCP client (world.mcp_url with factory_token and app_token)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from harness.mcp_client import DEFAULT_MCP_TIMEOUT, MCPError, MCPHttpClient, MCPToolError
from harness.redaction import redact_data

logger = logging.getLogger(__name__)


def is_real_world_url(mcp_url: Any) -> bool:
    """Guard against synthetic Check contract URLs; only real https:// URLs may be contacted."""
    return isinstance(mcp_url, str) and mcp_url.strip().startswith("https://")


@dataclass(slots=True)
class DiscoveredWorldTools:
    """Tool schemas dynamically discovered via tools/list at order time."""

    factory_tools: list[dict[str, Any]]
    app_tools: list[dict[str, Any]]

    @property
    def factory_tool_names(self) -> list[str]:
        return [str(t["name"]) for t in self.factory_tools if "name" in t]

    @property
    def app_tool_names(self) -> list[str]:
        return [str(t["name"]) for t in self.app_tools if "name" in t]

    def resolve_factory_tool(
        self, canonical_name: str, aliases: tuple[str, ...] = ()
    ) -> str | None:
        return _resolve_tool_name(self.factory_tool_names, canonical_name, aliases)

    def resolve_app_tool(
        self, canonical_name: str, aliases: tuple[str, ...] = ()
    ) -> str | None:
        return _resolve_tool_name(self.app_tool_names, canonical_name, aliases)

    def summary_for_log(self) -> dict[str, Any]:
        """Return sanitized tool list with schemas suitable for ledger logging."""
        return redact_data(
            {
                "factory_tool_names": self.factory_tool_names,
                "factory_tools": [
                    {
                        "name": t.get("name"),
                        "description": t.get("description"),
                        "inputSchema": t.get("inputSchema"),
                    }
                    for t in self.factory_tools
                ],
                "app_tool_names": self.app_tool_names,
                "app_tools": [
                    {
                        "name": t.get("name"),
                        "description": t.get("description"),
                        "inputSchema": t.get("inputSchema"),
                    }
                    for t in self.app_tools
                ],
            }
        )


def _resolve_tool_name(
    available: list[str], canonical_name: str, aliases: tuple[str, ...] = ()
) -> str | None:
    candidates = (canonical_name, *aliases)
    for cand in candidates:
        if cand in available:
            return cand
    lower_map = {name.lower(): name for name in available}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for cand in candidates:
        suffix = f"_{cand.lower()}"
        for name in available:
            if name.lower().endswith(suffix):
                return name
    return None


ClientFactory = Callable[[str, str | None], MCPHttpClient]


class WorldMCPClient:
    """Manages dynamic tools/list discovery and tool calls against world.mcp_url."""

    def __init__(
        self,
        *,
        mcp_url: str,
        factory_token: str | None = None,
        app_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        if not is_real_world_url(mcp_url):
            raise ValueError(
                f"Refusing to open WorldMCPClient for non-HTTPS URL: {mcp_url!r}"
            )
        self.mcp_url = mcp_url.strip()
        self._factory_token = factory_token
        self._app_token = app_token
        self._transport = transport
        self._client_factory = client_factory

        self._factory_client: MCPHttpClient | None = None
        self._app_client: MCPHttpClient | None = None
        self.discovered: DiscoveredWorldTools | None = None

    def _build_client(self, token: str | None) -> MCPHttpClient:
        if self._client_factory is not None:
            return self._client_factory(self.mcp_url, token)
        return MCPHttpClient(
            self.mcp_url,
            bearer_token=token,
            timeout=DEFAULT_MCP_TIMEOUT,
            transport=self._transport,
        )

    def _get_factory_client(self) -> MCPHttpClient:
        if self._factory_client is None:
            self._factory_client = self._build_client(self._factory_token)
        return self._factory_client

    def _get_app_client(self) -> MCPHttpClient:
        if self._app_client is None:
            self._app_client = self._build_client(self._app_token)
        return self._app_client

    async def __aenter__(self) -> WorldMCPClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._factory_client is not None:
            await self._factory_client.aclose()
            self._factory_client = None
        if self._app_client is not None:
            await self._app_client.aclose()
            self._app_client = None

    async def discover_tools(self) -> DiscoveredWorldTools:
        """Call tools/list on world.mcp_url with factory_token and (if present) app_token."""
        factory_tools: list[dict[str, Any]] = []
        app_tools: list[dict[str, Any]] = []

        if self._factory_token:
            factory_tools = await self._get_factory_client().list_tools()
        if self._app_token:
            app_tools = await self._get_app_client().list_tools()

        self.discovered = DiscoveredWorldTools(
            factory_tools=factory_tools,
            app_tools=app_tools,
        )
        logger.info(
            "Discovered world tools at %s: factory=%s app=%s",
            self.mcp_url,
            self.discovered.factory_tool_names,
            self.discovered.app_tool_names,
        )
        return self.discovered

    async def ensure_discovered(self) -> DiscoveredWorldTools:
        if self.discovered is None:
            return await self.discover_tools()
        return self.discovered

    async def call_factory_tool(
        self, canonical_name: str, arguments: dict[str, Any] | None = None, *, aliases: tuple[str, ...] = ()
    ) -> Any:
        tools = await self.ensure_discovered()
        resolved = tools.resolve_factory_tool(canonical_name, aliases=aliases)
        if resolved is None:
            raise MCPError(
                f"World tool {canonical_name!r} not found in factory tools/list: "
                f"{tools.factory_tool_names}"
            )
        return await self._get_factory_client().call_tool(resolved, arguments or {})

    async def call_app_tool(
        self, canonical_name: str, arguments: dict[str, Any] | None = None, *, aliases: tuple[str, ...] = ()
    ) -> Any:
        tools = await self.ensure_discovered()
        resolved = tools.resolve_app_tool(canonical_name, aliases=aliases)
        if resolved is None:
            raise MCPError(
                f"World tool {canonical_name!r} not found in app tools/list: "
                f"{tools.app_tool_names}"
            )
        return await self._get_app_client().call_tool(resolved, arguments or {})

    async def call_view(self) -> Any:
        return await self.call_factory_tool("view", {}, aliases=("world_view", "world_brief"))

    async def call_practice_reset(self, instance: str | None = None) -> Any:
        args: dict[str, Any] = {}
        if instance is not None:
            args["instance"] = instance
        return await self.call_factory_tool("practice_reset", args)

    async def call_ask_person(self, *, persona_id: str, question: str) -> Any:
        return await self.call_factory_tool(
            "ask_person",
            {"persona_id": persona_id, "question": question[:500]},
        )

    async def call_exact_factory_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        return await self._get_factory_client().call_tool(tool_name, arguments or {})

    async def call_exact_app_tool(
        self, tool_name: str, arguments: dict[str, Any] | None = None
    ) -> Any:
        return await self._get_app_client().call_tool(tool_name, arguments or {})

    async def call_mark_build_complete(
        self,
        *,
        order_id: str,
        product_id: str,
        version: str,
        notes: str | None = None,
        repo_url: str | None = None,
        commit_sha: str | None = None,
        image_digest: str | None = None,
    ) -> Any:
        """Call mark_build_complete with explicit product_id, omitting webhook_url & endpoints for Relay."""
        release: dict[str, Any] = {
            "product_id": product_id,
            "version": version,
        }
        if notes:
            release["notes"] = notes
        if repo_url:
            release["repo_url"] = repo_url
        if commit_sha:
            release["commit_sha"] = commit_sha
        if image_digest:
            release["image_digest"] = image_digest

        return await self._call_factory_tool_retrying(
            "mark_build_complete",
            {
                "order_id": order_id,
                "release": release,
            },
        )

    async def _call_factory_tool_retrying(
        self, name: str, arguments: dict[str, Any], waits: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0, 30.0)
    ) -> Any:
        """Retry a one-shot factory call on transient platform errors (internal / busy / try again).

        Never retries run_ended or other definite tool errors. Total extra wait <= ~60 s.
        """
        for attempt in range(len(waits) + 1):
            try:
                return await self.call_factory_tool(name, arguments)
            except MCPError as exc:
                text = str(getattr(exc, "tool_message", "") or exc).lower()
                transient = (
                    not isinstance(exc, MCPToolError)
                    or '"internal"' in text
                    or "try again" in text
                    or "busy" in text
                    or "503" in text
                )
                if "run_ended" in text or "run has ended" in text or not transient or attempt >= len(waits):
                    raise
                logger.warning(
                    "Factory tool %s transient failure (attempt %d), retrying in %.0fs: %s",
                    name, attempt + 1, waits[attempt], type(exc).__name__,
                )
                await asyncio.sleep(waits[attempt])
        raise RuntimeError("unreachable")

    async def call_report_change_live(
        self,
        *,
        order_id: str,
        version: str,
        commit_sha: str | None = None,
    ) -> Any:
        """Call report_change_live omitting endpoints over Relay."""
        args: dict[str, Any] = {
            "order_id": order_id,
            "version": version,
        }
        if commit_sha:
            args["commit_sha"] = commit_sha
        return await self._call_factory_tool_retrying("report_change_live", args)
