import asyncio

import pytest

from app.tools.base import ToolNotAllowed, ToolRegistry, ToolResult, ToolSource, ToolSpec, UnknownTool


class StubProvider:
    def __init__(self, name, specs):
        self.name = name
        self._specs = specs
        self.calls = []

    async def list_tools(self):
        return self._specs

    async def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        return ToolResult(tool=name, content=f"{self.name}:{name}")


SEARCH = ToolSpec(
    "web_search", "Search the web", {"type": "object", "properties": {"query": {"type": "string"}}}
)
FETCH = ToolSpec("fetch_page", "Fetch a page", source=ToolSource.MCP, server="fetch-server")


def run(coro):
    return asyncio.run(coro)


def test_native_and_mcp_tools_share_one_registry():
    registry = ToolRegistry()
    native = StubProvider("native", [SEARCH])
    mcp = StubProvider("mcp:fetch-server", [FETCH])
    run(registry.register(native))
    run(registry.register(mcp))

    result = run(
        registry.call(
            "fetch_page",
            {"url": "https://example.org"},
            architecture="react",
            allowed={"web_search", "fetch_page"},
        )
    )
    assert result.content == "mcp:fetch-server:fetch_page"
    assert mcp.calls == [("fetch_page", {"url": "https://example.org"})]


def test_allowlist_is_enforced():
    registry = ToolRegistry()
    run(registry.register(StubProvider("native", [SEARCH, FETCH])))
    with pytest.raises(ToolNotAllowed):
        run(registry.call("fetch_page", {}, architecture="plan_parallel", allowed={"web_search"}))


def test_unknown_tool_raises():
    registry = ToolRegistry()
    with pytest.raises(UnknownTool):
        run(registry.call("nope", {}, architecture="react", allowed={"nope"}))


def test_duplicate_tool_names_across_providers_are_rejected():
    registry = ToolRegistry()
    run(registry.register(StubProvider("native", [SEARCH])))
    with pytest.raises(ValueError, match="redefines"):
        run(registry.register(StubProvider("mcp:other", [SEARCH])))


def test_specs_filtered_by_allowlist_and_exported_for_llm_tool_calling():
    registry = ToolRegistry()
    run(registry.register(StubProvider("native", [SEARCH, FETCH])))
    specs = registry.specs(allowed={"web_search"})
    assert [s.name for s in specs] == ["web_search"]
    tool = specs[0].as_llm_tool()
    assert tool["function"]["name"] == "web_search"
    assert tool["function"]["parameters"]["properties"]["query"]["type"] == "string"
