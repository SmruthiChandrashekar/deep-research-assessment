"""MCP tools for agents, through ``langchain-mcp-adapters`` (docs/adr/008, 009).

Only servers named in ``MCP_SERVERS`` are connected. Connection details come from
a small catalogue of known servers, plus optional custom definitions in
``MCP_SERVER_CONFIGS`` (JSON). MCP tool output is untrusted, so it is fenced like
web text before an agent sees it, and every call is recorded as a ``tool.*`` step
by the AI gateway's callback handler (``mcp.server`` and ``mcp.tool`` attributes).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool

from app.guardrails.runtime import fence_source
from app.tools.base import ToolResult, ToolSource, ToolSpec

log = logging.getLogger(__name__)

# Known servers. Check each project's README for current install commands.
KNOWN_SERVERS: dict[str, dict[str, Any]] = {
    # Official reference server: fetches a URL and returns Markdown.
    "fetch": {"transport": "stdio", "command": "uvx", "args": ["mcp-server-fetch"]},
}


def server_configs(
    allowlist: list[str], custom: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, dict[str, Any]]:
    """Connection settings for the allowlisted servers only. Unknown names are
    skipped with a warning, never guessed."""
    custom = custom or {}
    configs: dict[str, dict[str, Any]] = {}
    for name in allowlist:
        config = dict(custom[name]) if name in custom else KNOWN_SERVERS.get(name)
        if config is None:
            log.warning("MCP server is allowlisted but not defined; skipping", extra={"mcp_server": name})
            continue
        configs[name] = config
    return configs


class McpToolProvider:
    """One MCP server's tools, discovered once at startup."""

    def __init__(self, name: str, connection: Mapping[str, Any]) -> None:
        self.name = name
        self.connection = dict(connection)
        self._tools: dict[str, BaseTool] = {}

    async def load(self) -> None:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        client = MultiServerMCPClient({self.name: self.connection})  # type: ignore[dict-item]
        for tool in await client.get_tools():
            self._tools[tool.name] = self._fenced(tool)

    def _fenced(self, tool: BaseTool) -> BaseTool:
        server = self.name

        async def call(**kwargs: Any) -> str:
            output = await tool.ainvoke(kwargs)
            text = output if isinstance(output, str) else json.dumps(output, default=str)
            return fence_source(0, f"mcp://{server}/{tool.name}", text)

        return StructuredTool.from_function(
            coroutine=call,
            name=tool.name,
            description=f"[MCP server '{server}'] {tool.description}",
            args_schema=tool.args_schema,
            metadata={"mcp_server": server},
        )

    async def list_tools(self) -> list[ToolSpec]:
        if not self._tools:
            await self.load()
        return [
            ToolSpec(
                name=t.name,
                description=t.description,
                input_schema=t.tool_call_schema.model_json_schema()
                if hasattr(t.tool_call_schema, "model_json_schema")
                else {},
                source=ToolSource.MCP,
                server=self.name,
            )
            for t in self._tools.values()
        ]

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        tool = self._tools[name]
        try:
            return ToolResult(tool=name, content=await tool.ainvoke(dict(arguments)))
        except Exception as exc:
            return ToolResult(tool=name, content=f"{type(exc).__name__}: {exc}", is_error=True)

    def langchain_tools(self) -> list[BaseTool]:
        return list(self._tools.values())
