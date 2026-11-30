"""MCP-compatible tool contract and registry.

Tools are described the way the Model Context Protocol describes them: a name,
a description and a JSON Schema for the input. A ``ToolProvider`` lists and
calls tools. Two kinds of provider plug into the same registry:

- native providers: in-process Python (search, fetch), the default;
- MCP providers: a client session to an MCP server (Phase 6), so third-party
  MCP servers can be added without changing any agent.

The registry enforces each architecture's tool allowlist (the ``tool_allowlist``
guardrail) and refuses duplicate tool names across providers.
See docs/ARCHITECTURE.md §16 and docs/adr/008-model-context-protocol.md.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class ToolSource(StrEnum):
    NATIVE = "native"
    MCP = "mcp"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    source: ToolSource = ToolSource.NATIVE
    server: str | None = None  # MCP server name when source is MCP

    def as_llm_tool(self) -> dict[str, Any]:
        """OpenAI-style function definition, used for LLM tool calling."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.input_schema),
            },
        }


@dataclass(frozen=True, slots=True)
class ToolResult:
    tool: str
    content: Any
    is_error: bool = False


@runtime_checkable
class ToolProvider(Protocol):
    name: str

    async def list_tools(self) -> list[ToolSpec]: ...

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> ToolResult: ...


class ToolNotAllowed(PermissionError):
    def __init__(self, tool: str, architecture: str) -> None:
        super().__init__(f"tool {tool!r} is not in the allowlist for architecture {architecture!r}")
        self.tool = tool
        self.architecture = architecture


class UnknownTool(LookupError):
    pass


class ToolRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._providers: dict[str, ToolProvider] = {}

    async def register(self, provider: ToolProvider) -> list[ToolSpec]:
        specs = await provider.list_tools()
        clashes = [s.name for s in specs if s.name in self._specs]
        if clashes:
            raise ValueError(f"provider {provider.name!r} redefines tools: {clashes}")
        for spec in specs:
            self._specs[spec.name] = spec
            self._providers[spec.name] = provider
        return specs

    def specs(self, allowed: Iterable[str] | None = None) -> list[ToolSpec]:
        if allowed is None:
            return list(self._specs.values())
        allow = set(allowed)
        return [s for s in self._specs.values() if s.name in allow]

    def langchain_tools(self) -> list[Any]:
        """LangChain tool objects from providers that expose them (MCP providers)."""
        tools: list[Any] = []
        for provider in dict.fromkeys(self._providers.values()):
            getter = getattr(provider, "langchain_tools", None)
            if callable(getter):
                tools.extend(getter())
        return tools

    async def call(
        self, name: str, arguments: Mapping[str, Any], *, architecture: str, allowed: Iterable[str]
    ) -> ToolResult:
        if name not in set(allowed):
            raise ToolNotAllowed(name, architecture)
        provider = self._providers.get(name)
        if provider is None:
            raise UnknownTool(name)
        return await provider.call_tool(name, arguments)
