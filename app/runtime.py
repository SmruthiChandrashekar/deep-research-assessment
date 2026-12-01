"""The research runtime: everything a worker process shares between runs (the AI
gateway, HTTP client, search service, fetcher, MCP tools), and the per-run view
of it that goes into a ``RunContext``.

    runtime = ResearchRuntime.build(settings); await runtime.start()
    llm, tools = runtime.for_run(run_id=…, recorder=…, tracker=…, sessions=…, …)
    …
    await runtime.aclose()
"""

from __future__ import annotations

import logging
import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.base import BudgetTracker
from app.agents.recorder import RunRecorder
from app.core.config import Settings
from app.llm.gateway import AIGateway, RunModelGateway
from app.tools.base import ToolRegistry
from app.tools.fetch import FakeFetcher, Fetcher
from app.tools.mcp import McpToolProvider, server_configs
from app.tools.research_tools import RunTools
from app.tools.search import SearchService, build_search_service

log = logging.getLogger(__name__)


class ResearchRuntime:
    def __init__(
        self,
        settings: Settings,
        *,
        gateway: AIGateway,
        search: SearchService,
        fetcher: Fetcher | FakeFetcher,
        http: httpx.AsyncClient | None = None,
        mcp_providers: list[McpToolProvider] | None = None,
    ) -> None:
        self.settings = settings
        self.gateway = gateway
        self.search = search
        self.fetcher = fetcher
        self.http = http
        self.mcp_providers = mcp_providers or []
        self.registry = ToolRegistry()

    @classmethod
    def build(cls, settings: Settings) -> ResearchRuntime:
        gateway = AIGateway(settings)
        http = httpx.AsyncClient(timeout=settings.fetch_timeout_seconds)
        search = build_search_service(settings, http, gateway.breakers)
        fetcher: Fetcher | FakeFetcher = (
            FakeFetcher()
            if settings.search_provider == "fake"
            else Fetcher(http, timeout=settings.fetch_timeout_seconds, max_bytes=settings.fetch_max_bytes)
        )
        providers = [
            McpToolProvider(name, config)
            for name, config in server_configs(settings.mcp_servers, settings.mcp_server_configs).items()
        ]
        return cls(
            settings, gateway=gateway, search=search, fetcher=fetcher, http=http, mcp_providers=providers
        )

    async def start(self) -> None:
        """Discover MCP tools. A server that fails to start is logged and skipped;
        research works without it."""
        for provider in self.mcp_providers:
            try:
                specs = await self.registry.register(provider)
                log.info(
                    "MCP server connected",
                    extra={"mcp_server": provider.name, "tools": [s.name for s in specs]},
                )
            except Exception:
                log.exception(
                    "MCP server unavailable; continuing without it", extra={"mcp_server": provider.name}
                )

    async def aclose(self) -> None:
        if self.http is not None:
            await self.http.aclose()

    def for_run(
        self,
        *,
        run_id: uuid.UUID,
        recorder: RunRecorder,
        tracker: BudgetTracker,
        sessions: async_sessionmaker[AsyncSession],
        allowed_tools: frozenset[str],
        architecture: str,
        question: str,
    ) -> tuple[RunModelGateway, RunTools]:
        llm = self.gateway.for_run(tracker, recorder, architecture=architecture)
        tools = RunTools(
            run_id=run_id,
            sessions=sessions,
            recorder=recorder,
            tracker=tracker,
            model=llm,
            search_service=self.search,
            fetcher=self.fetcher,
            settings=self.settings,
            registry=self.registry,
            allowed_tools=allowed_tools,
            architecture=architecture,
            question=question,
        )
        return llm, tools
