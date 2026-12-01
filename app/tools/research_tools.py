"""The tools one research run uses: search, read (fetch + evidence notes), and the
same operations as LangChain tools for tool-calling agents.

Every source a run finds is stored once (deduplicated by normalized URL) and gets
a stable number for the run, which is the ``[n]`` used in citations. Searches and
fetches are recorded as steps; note extraction is an LLM call recorded by the AI
gateway's callback handler.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.base import BudgetTracker, StepRecorder
from app.core.config import Settings
from app.db import repositories as repo
from app.domain.enums import StepType
from app.tools.base import ToolNotAllowed, ToolRegistry
from app.tools.fetch import FakeFetcher, Fetcher, FetchError, UnsafeURL
from app.tools.notes import StructuredModel, extract_notes
from app.tools.search import SearchService


@dataclass(frozen=True)
class SourceRef:
    id: uuid.UUID
    number: int
    url: str
    title: str
    snippet: str


@dataclass(frozen=True)
class Note:
    source_number: int
    source_id: uuid.UUID
    url: str
    question: str
    claim: str
    quote: str


MIN_TEXT_CHARS = 300  # pages shorter than this rarely hold evidence (login walls, script-only pages)


class UnknownSource(LookupError):
    pass


class _SearchArgs(BaseModel):
    query: str = Field(description="A specific web search query")


class _ReadArgs(BaseModel):
    source_id: int = Field(description="The number of a source returned by web_search")


class _FinishArgs(BaseModel):
    pass


class RunTools:
    """Implements ``app.agents.base.ResearchTools`` for one run."""

    def __init__(
        self,
        *,
        run_id: uuid.UUID,
        sessions: async_sessionmaker[AsyncSession],
        recorder: StepRecorder,
        tracker: BudgetTracker,
        model: StructuredModel,
        search_service: SearchService,
        fetcher: Fetcher | FakeFetcher,
        settings: Settings,
        registry: ToolRegistry | None = None,
        allowed_tools: frozenset[str] = frozenset({"web_search", "read_source", "finish"}),
        architecture: str = "unknown",
        question: str = "",
    ) -> None:
        self.run_id = run_id
        self.sessions = sessions
        self.recorder = recorder
        self.tracker = tracker
        self.model = model
        self.search_service = search_service
        self.fetcher = fetcher
        self.settings = settings
        self.registry = registry
        self.allowed_tools = allowed_tools
        self.architecture = architecture
        self.question = question  # default question for notes read through the LangChain tool
        self._sources: dict[int, SourceRef] = {}
        self._numbers: dict[uuid.UUID, int] = {}
        self._notes: list[Note] = []

    # ------------------------------------------------------------------ ResearchTools

    async def search(self, query: str) -> list[SourceRef]:
        self.tracker.reserve_search()
        async with self.recorder.step(StepType.SEARCH, "tool.web_search", {"query": query}) as step:
            try:
                outcome = await self.search_service.search(query, self.settings.search_results_per_query)
            except BaseException:
                self.tracker.refund_search()
                raise
            if outcome.cached:
                self.tracker.refund_search()  # cached results cost no quota
            refs = []
            async with self.sessions() as session, session.begin():
                for result in outcome.results:
                    row = await repo.sources.upsert(
                        session, self.run_id, url=result.url, title=result.title, snippet=result.snippet
                    )
                    refs.append(self._remember(row.id, result.url, result.title, result.snippet))
            step.output = {
                "provider": outcome.provider,
                "cached": outcome.cached,
                "results": [{"n": r.number, "url": r.url, "title": r.title} for r in refs],
            }
            step.attributes.update(
                {"search.provider": outcome.provider, "search.query": query[:200], "result.count": len(refs)}
            )
        return refs

    async def read(self, source: SourceRef | int, *, question: str) -> list[Note]:
        """Fetch a source and extract verified notes for ``question``. A source that
        cannot be fetched (unsafe URL, HTTP error, no text) is recorded as a failed
        step and yields no notes; research continues."""
        ref = self.source(source) if isinstance(source, int) else source
        try:
            async with self.recorder.step(
                StepType.FETCH, "tool.fetch", {"url": ref.url, "n": ref.number}
            ) as step:
                page = await self.fetcher.fetch(ref.url)
                step.output = {"chars": len(page.text), "final_url": page.final_url, "title": page.title}
                step.attributes.update({"url.domain": ref.url.split("/")[2], "content.chars": len(page.text)})
        except (UnsafeURL, FetchError, httpx.HTTPError):
            return []
        async with self.sessions() as session, session.begin():
            await repo.sources.upsert(
                session,
                self.run_id,
                url=ref.url,
                title=page.title or ref.title,
                # The text the notes model reads, so the evaluator's grounding check
                # sees the same evidence the agent did.
                content_excerpt=page.text[: self.settings.notes_max_chars_per_source],
                content_hash=page.content_hash,
            )
        if len(page.text) < MIN_TEXT_CHARS:
            async with self.recorder.step(
                StepType.GUARDRAIL, "tool.skip_thin_page", {"n": ref.number}
            ) as skip:
                skip.output = {
                    "chars": len(page.text),
                    "reason": "too little text (login wall or script-only page)",
                }
            return []
        verified, dropped = await extract_notes(
            self.model,
            question=question,
            number=ref.number,
            url=ref.url,
            text=page.text,
            max_chars=self.settings.notes_max_chars_per_source,
        )
        notes = [Note(ref.number, ref.id, ref.url, question, n.claim, n.quote) for n in verified]
        self._notes.extend(notes)
        if dropped:
            async with self.recorder.step(
                StepType.GUARDRAIL, "guardrail.quote_check", {"source": ref.number}
            ) as step:
                step.output = {"kept": len(notes), "dropped_unverified_quotes": dropped}
        return notes

    def notes_for(self, question: str | None = None) -> list[Note]:
        return [n for n in self._notes if question is None or n.question == question]

    # ------------------------------------------------------------------ sources

    def source(self, number: int) -> SourceRef:
        try:
            return self._sources[number]
        except KeyError:
            raise UnknownSource(f"no source [{number}] in this run") from None

    def sources(self) -> list[SourceRef]:
        return [self._sources[n] for n in sorted(self._sources)]

    def _remember(self, source_id: uuid.UUID, url: str, title: str, snippet: str) -> SourceRef:
        if source_id in self._numbers:
            return self._sources[self._numbers[source_id]]
        number = len(self._sources) + 1
        ref = SourceRef(source_id, number, url, title, snippet)
        self._sources[number] = ref
        self._numbers[source_id] = number
        return ref

    # ------------------------------------------------------------------ LangChain tools

    def langchain_tools(self) -> list[BaseTool]:
        """Native tools plus allowlisted MCP tools, filtered by the architecture's
        ``allowed_tools`` (the ``tool_allowlist`` guardrail)."""

        async def web_search(query: str) -> str:
            refs = await self.search(query)
            return "\n".join(f"[{r.number}] {r.title} — {r.url}\n{r.snippet}" for r in refs) or "No results."

        async def read_source(source_id: int) -> str:
            notes = await self.read(source_id, question=self.question or "the research question")
            if not notes:
                return f"Source [{source_id}] had no usable evidence."
            return "\n".join(f'- {n.claim} (quote: "{n.quote}") [{n.source_number}]' for n in notes)

        async def finish() -> str:
            return "Research finished."

        native: list[BaseTool] = [
            StructuredTool.from_function(
                coroutine=web_search,
                name="web_search",
                description="Search the web.",
                args_schema=_SearchArgs,
            ),
            StructuredTool.from_function(
                coroutine=read_source,
                name="read_source",
                description="Read a search result by its number and extract evidence.",
                args_schema=_ReadArgs,
            ),
            StructuredTool.from_function(
                coroutine=finish,
                name="finish",
                description="Call when the evidence is enough to answer.",
                args_schema=_FinishArgs,
            ),
        ]
        tools = [t for t in native if t.name in self.allowed_tools]
        if self.registry is not None:
            # "mcp:*" in an architecture's allowlist admits every allowlisted MCP server's tools.
            admit_all = "mcp:*" in self.allowed_tools
            tools.extend(
                t for t in self.registry.langchain_tools() if admit_all or t.name in self.allowed_tools
            )
        return tools

    async def call_registered(self, name: str, arguments: dict[str, Any]) -> Any:
        if self.registry is None:
            raise ToolNotAllowed(name, self.architecture)
        return await self.registry.call(
            name, arguments, architecture=self.architecture, allowed=self.allowed_tools
        )
