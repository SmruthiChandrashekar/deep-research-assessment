"""MCP tools through langchain-mcp-adapters, against a real local stdio server.

Marked integration: each MCP call starts the server process, which is slow on Windows."""

import asyncio
import sys
from pathlib import Path

import pytest

from app.guardrails.runtime import contains_delimiter
from app.tools.base import ToolNotAllowed, ToolRegistry, ToolSource
from app.tools.mcp import KNOWN_SERVERS, McpToolProvider, server_configs

pytestmark = pytest.mark.integration

SERVER = Path(__file__).resolve().parents[1] / "fixtures" / "mcp_echo_server.py"
CONNECTION = {"transport": "stdio", "command": sys.executable, "args": [str(SERVER)]}


def run(coro):
    return asyncio.run(coro)


def test_only_allowlisted_and_defined_servers_get_a_connection():
    configs = server_configs(["fetch", "echo", "unknown"], {"echo": CONNECTION})
    assert set(configs) == {"fetch", "echo"}
    assert configs["fetch"] == KNOWN_SERVERS["fetch"]
    assert server_configs([], {"echo": CONNECTION}) == {}


def test_tools_are_discovered_called_and_fenced():
    async def go():
        provider = McpToolProvider("echo", CONNECTION)
        registry = ToolRegistry()
        specs = await registry.register(provider)
        tools = {t.name: t for t in registry.langchain_tools()}
        shouted = await tools["shout"].ainvoke({"text": "heat pumps"})
        added = await registry.call("add", {"a": 2, "b": 3}, architecture="react", allowed={"add"})
        with pytest.raises(ToolNotAllowed):
            await registry.call("shout", {"text": "x"}, architecture="react", allowed={"add"})
        return specs, tools, shouted, added

    specs, tools, shouted, added = run(go())
    assert {s.name for s in specs} == {"shout", "add"}
    assert all(s.source is ToolSource.MCP and s.server == "echo" for s in specs)
    assert tools["shout"].metadata == {"mcp_server": "echo"}

    # Output is wrapped as untrusted data, and the server's fake closing tag is neutralised.
    assert shouted.startswith('<source id="0" url="mcp://echo/shout">')
    inner = shouted.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert "HEAT PUMPS" in inner
    assert not contains_delimiter(inner)
    assert "5" in str(added.content)
