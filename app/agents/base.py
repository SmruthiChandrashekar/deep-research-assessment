"""Contracts every agent architecture shares.

The run orchestrator builds one ``RunContext`` per run and hands it to the chosen
``ResearchArchitecture``. Architectures differ only in control flow; models,
tools, budgets, recording and guardrails come from the context, which keeps the
comparison between architectures fair (requirement N11).

Each architecture is a LangGraph ``StateGraph`` (docs/adr/009-langgraph-langchain.md);
models and tools are LangChain objects handed out by the AI gateway and tool layer.

The protocols below are implemented in later phases:
``ModelGateway`` (Phase 6), ``ResearchTools`` (Phase 6), ``StepRecorder`` (Phase 4).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar, runtime_checkable

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import Runnable
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel

from app.domain.enums import StepType
from app.domain.report import ResearchReport
from app.domain.run_state import RunPhase
from app.guardrails.base import GuardrailPipeline
from app.llm.routing import ModelRole

T = TypeVar("T", bound=BaseModel)


# --------------------------------------------------------------------------- budget


@dataclass(frozen=True, slots=True)
class Budget:
    max_steps: int = 12
    max_searches: int = 15
    max_llm_calls: int = 40
    max_tokens: int = 200_000
    deadline_seconds: float = 600.0

    def __post_init__(self) -> None:
        for name in ("max_steps", "max_searches", "max_llm_calls", "max_tokens", "deadline_seconds"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")


@dataclass(slots=True)
class Usage:
    llm_calls: int = 0
    searches: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    est_cost_usd: float = 0.0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


class BudgetExceeded(Exception):
    """Raised when a limit is reached. Architectures catch it and synthesize early;
    it is not a run failure."""

    def __init__(self, limit: str) -> None:
        super().__init__(f"{limit} budget exhausted")
        self.limit = limit


class BudgetTracker:
    def __init__(self, budget: Budget, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.budget = budget
        self.usage = Usage()
        self._clock = clock
        self._started = clock()
        self._grace = 0

    @contextmanager
    def grace(self) -> Iterator[None]:
        """Allow the final synthesis even if gathering used up the call, search or
        token budget, so a run that hits its budget still ends with a report. The
        deadline is never waived."""
        self._grace += 1
        try:
            yield
        finally:
            self._grace -= 1

    def elapsed(self) -> float:
        return self._clock() - self._started

    def _fractions_used(self) -> dict[str, float]:
        b, u = self.budget, self.usage
        return {
            "llm_calls": u.llm_calls / b.max_llm_calls,
            "searches": u.searches / b.max_searches,
            "tokens": u.tokens / b.max_tokens,
            "deadline": self.elapsed() / b.deadline_seconds,
        }

    def remaining_fraction(self) -> float:
        """Share of the tightest limit still available, 0–1. Feeds the model router."""
        return max(0.0, 1.0 - max(self._fractions_used().values()))

    def check(self, *limits: str) -> None:
        """Raise ``BudgetExceeded`` for the first used-up limit among ``limits``
        (all of them when none are given). A model call checks only model calls,
        tokens and the deadline, so running out of searches never blocks writing."""
        wanted = set(limits) or {"llm_calls", "searches", "tokens", "deadline"}
        for limit, used in self._fractions_used().items():
            if limit in wanted and used >= 1.0 and (limit == "deadline" or not self._grace):
                raise BudgetExceeded(limit)

    def reserve_search(self) -> None:
        """Check and count a search before it runs, so parallel workers cannot all
        pass the check at once. ``refund_search`` gives the slot back (cache hit)."""
        self.check("searches", "deadline")
        self.usage.searches += 1

    def refund_search(self) -> None:
        self.usage.searches = max(0, self.usage.searches - 1)

    def record_llm_call(self, tokens_in: int, tokens_out: int, cost_usd: float = 0.0) -> None:
        self.usage.llm_calls += 1
        self.usage.tokens_in += tokens_in
        self.usage.tokens_out += tokens_out
        self.usage.est_cost_usd += cost_usd

    def record_search(self) -> None:
        self.usage.searches += 1


# --------------------------------------------------------------------------- collaborators


@runtime_checkable
class ModelGateway(Protocol):
    """AI gateway: callers pass a role; routing, fallback and accounting happen inside."""

    def chat_model(
        self, role: ModelRole, *, tools: Sequence[Any] | None = None
    ) -> Runnable[LanguageModelInput, BaseMessage]:
        """The routed model for ``role``: every provider in the chain has the tools
        bound, with rate limiting, retries, fallback and recording applied."""
        ...

    async def chat(
        self, role: ModelRole, messages: LanguageModelInput, *, tools: Sequence[Any] | None = None
    ) -> AIMessage: ...

    async def structured(self, role: ModelRole, messages: LanguageModelInput, schema: type[T]) -> T: ...


@runtime_checkable
class ResearchTools(Protocol):
    async def search(self, query: str) -> list[Any]: ...

    async def read(self, source: Any, *, question: str) -> list[Any]:
        """Fetch a source, store and return its evidence notes for ``question``."""
        ...

    def notes_for(self, question: str | None = None) -> list[Any]: ...

    def sources(self) -> list[Any]:
        """Every source found so far, in citation-number order."""
        ...

    def langchain_tools(self) -> list[Any]:
        """The architecture's allowed tools as LangChain tools (for tool-calling agents)."""
        ...


@runtime_checkable
class StepRecorder(Protocol):
    """Implemented by ``app.agents.recorder.RunRecorder``."""

    def step(
        self,
        step_type: StepType,
        name: str,
        input: dict[str, Any] | None = None,
        *,
        node: str | None = None,
        model: str | None = None,
    ) -> AbstractAsyncContextManager[Any]: ...

    async def save_plan(self, content: dict[str, Any], reason: str) -> int: ...


PhaseCallback = Callable[[RunPhase], Awaitable[None]]
PlanSaver = Callable[[dict[str, Any], str], Awaitable[int]]  # (plan, reason) -> version


# --------------------------------------------------------------------------- context


@dataclass(frozen=True, slots=True)
class ArchitectureOptions:
    """Tuning knobs shared by the architectures, filled from settings."""

    worker_fanout: int = 4  # B: sub-questions researched at once
    sources_per_question: int = 2  # how many search results each question reads
    max_gap_rounds: int = 1  # B: extra rounds for coverage gaps
    critique_threshold: int = 8  # C: critic score that ends revising
    max_revisions: int = 3  # C: revision rounds at most
    max_nudges: int = 2  # A: replies without a tool call before stopping
    min_sources_before_finish: int = 2  # A: sources with evidence before finish is accepted
    max_finish_refusals: int = 2  # A: how often finish may be refused for lack of evidence
    react_prompt_tokens: int = 2_500  # A: older tool results are shortened above this size


class AllWorkersFailed(Exception):
    """Architecture B: no sub-question produced any finding."""


@dataclass(slots=True)
class RunContext:
    run_id: uuid.UUID
    query: str
    budget: BudgetTracker
    llm: ModelGateway
    tools: ResearchTools
    recorder: StepRecorder
    guardrails: GuardrailPipeline
    set_phase: PhaseCallback
    save_plan: PlanSaver
    options: ArchitectureOptions = field(default_factory=ArchitectureOptions)
    limitations: list[str] = field(default_factory=list)

    def add_limitation(self, text: str) -> None:
        if text not in self.limitations:
            self.limitations.append(text)


# --------------------------------------------------------------------------- architecture


@runtime_checkable
class ResearchArchitecture(Protocol):
    name: str  # registry key: "react" | "plan_parallel" | "critique"
    description: str
    control_flow: str  # who decides the next step, in one line
    model_roles: Sequence[ModelRole]  # roles this architecture calls, for /architectures
    allowed_tools: frozenset[str]  # enforced by the tool_allowlist guardrail
    implementation: str  # "langgraph"

    def build_graph(self, ctx: RunContext) -> CompiledStateGraph[Any, Any, Any, Any]:
        """The architecture's LangGraph graph; its shape is the architecture."""
        ...

    def graph_mermaid(self) -> str:
        """Mermaid diagram of the graph, generated from the code (no run needed)."""
        ...

    async def run(self, ctx: RunContext) -> ResearchReport: ...
