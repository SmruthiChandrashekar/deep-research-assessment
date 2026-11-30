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
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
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
    deadline_seconds: float = 300.0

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

    def check(self) -> None:
        """Raise ``BudgetExceeded`` for the first limit that is used up."""
        for limit, used in self._fractions_used().items():
            if used >= 1.0:
                raise BudgetExceeded(limit)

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
    implementation: str  # "langgraph" for the real graph, "placeholder" until Phase 7

    def build_graph(self, ctx: RunContext) -> CompiledStateGraph[Any, Any, Any, Any]:
        """The architecture's LangGraph graph; its shape is the architecture."""
        ...

    def graph_mermaid(self) -> str:
        """Mermaid diagram of the graph, generated from the code (no run needed)."""
        ...

    async def run(self, ctx: RunContext) -> ResearchReport: ...
