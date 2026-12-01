"""Pieces every architecture shares: the graph base class, the run state, budget
handling, evidence formatting, and the synthesizer that writes the report.

Keeping these identical across architectures means a difference in scores comes
from the control flow, not from better tools or prompts (requirement N11).
"""

from __future__ import annotations

import operator
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, TypedDict, TypeVar, cast

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from langgraph.graph import StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from pydantic import Field

from app.agents import prompts
from app.agents.base import BudgetExceeded, RunContext
from app.domain.enums import StepType
from app.domain.report import ReportSection, ResearchReport
from app.domain.run_state import RunPhase
from app.llm.routing import ModelRole
from app.llm.schemas import StrictModel

T = TypeVar("T")


class ResearchState(TypedDict, total=False):
    query: str
    # A · react
    messages: Annotated[list[AnyMessage], add_messages]
    turns: int
    nudges: int
    searched: list[str]
    finished: bool
    finish_refusals: int
    # B · plan_parallel
    plan: list[dict[str, Any]]
    findings: Annotated[list[dict[str, Any]], operator.add]
    pending: list[dict[str, Any]]
    gap_round: int
    question: str  # payload of one Send to a worker
    search_queries: list[str]
    index: int
    # C · critique
    outline: dict[str, Any]
    queries: list[str]
    draft: ResearchReport
    critique: dict[str, Any]
    rounds: int
    done: bool
    # all
    report: ResearchReport


Node = Callable[[ResearchState], Awaitable[dict[str, Any]]]
Graph = StateGraph[ResearchState, None, ResearchState, ResearchState]


async def _noop(state: ResearchState) -> dict[str, Any]:
    return {}


def graph_with_nodes(nodes: dict[str, Node]) -> Graph:
    graph: Graph = StateGraph(ResearchState)
    for name, fn in nodes.items():
        # LangGraph's add_node overloads do not accept a plain async callable type alias.
        graph.add_node(name, cast(Any, fn))
    return graph


class GraphArchitecture:
    """Base for the three architectures. Subclasses define node names, node bodies
    (closures over the run context) and the wiring; the wiring alone is the
    architecture's shape, which is why ``graph_mermaid`` needs no run."""

    name: str
    description: str
    control_flow: str
    model_roles: Sequence[ModelRole]
    allowed_tools: frozenset[str]
    implementation = "langgraph"
    node_names: tuple[str, ...]

    def wire(self, graph: Graph) -> None:
        raise NotImplementedError

    def nodes(self, ctx: RunContext) -> dict[str, Node]:
        raise NotImplementedError

    def build_graph(self, ctx: RunContext) -> CompiledStateGraph[Any, Any, Any, Any]:
        graph = graph_with_nodes(self.nodes(ctx))
        self.wire(graph)
        return graph.compile()

    def graph_mermaid(self) -> str:
        graph = graph_with_nodes(dict.fromkeys(self.node_names, _noop))
        self.wire(graph)
        return str(graph.compile().get_graph().draw_mermaid())

    async def run(self, ctx: RunContext) -> ResearchReport:
        result = await self.build_graph(ctx).ainvoke(
            {"query": ctx.query},
            config={
                # A hard stop on top of the budget: LangGraph counts supersteps.
                "recursion_limit": max(25, ctx.budget.budget.max_steps * 3 + 10),
                "max_concurrency": ctx.options.worker_fanout,
            },
        )
        return cast(ResearchReport, result["report"])


# --------------------------------------------------------------------------- budget


async def within_budget[R](ctx: RunContext, work: Callable[[], Awaitable[R]]) -> R | None:
    """Run gathering work; if a budget runs out, note it and return None so the
    graph moves on to synthesis instead of failing."""
    try:
        return await work()
    except BudgetExceeded as exc:
        ctx.add_limitation(f"Research stopped early: the {exc.limit.replace('_', ' ')} budget was reached.")
        return None


# --------------------------------------------------------------------------- evidence


def evidence_block(ctx: RunContext, *, question: str | None = None) -> str:
    """Notes grouped by source, each source with its citation number."""
    notes = ctx.tools.notes_for(question)
    if not notes:
        return "Evidence: none was found."
    by_source: dict[int, list[Any]] = {}
    for note in notes:
        by_source.setdefault(note.source_number, []).append(note)
    titles = {s.number: s.title for s in ctx.tools.sources()}
    lines = ["Evidence notes, by source:"]
    for number in sorted(by_source):
        lines.append(f"Source [{number}] {titles.get(number, '')}".rstrip())
        lines.extend(f'- [{number}] {n.claim} (quote: "{n.quote}")' for n in by_source[number])
    return "\n".join(lines)


async def gather_for(
    ctx: RunContext, queries: Sequence[str], *, question: str, per_query: int | None = None
) -> int:
    """Search each query, then read new results until ``per_query`` of them gave
    evidence. Pages that fail (404, login walls, no text) do not count, so the
    next result is tried, up to twice as many reads as wanted. Returns notes gathered."""
    per_query = per_query or ctx.options.sources_per_question
    seen: set[int] = set()
    gathered = 0
    for query in queries:
        refs = [r for r in await ctx.tools.search(query) if r.number not in seen]
        useful = 0
        for ref in refs[: per_query * 2]:
            if useful >= per_query:
                break
            seen.add(ref.number)
            notes = await ctx.tools.read(ref, question=question)
            gathered += len(notes)
            useful += bool(notes)
    return gathered


# --------------------------------------------------------------------------- synthesis


class DraftSection(StrictModel):
    heading: str = Field(min_length=1)
    content: str = Field(min_length=1, description="Paragraphs that cite sources as [n]")


class ReportDraft(StrictModel):
    title: str = Field(min_length=1)
    executive_summary: str = Field(min_length=1)
    sections: list[DraftSection] = Field(min_length=2, max_length=8)
    key_findings: list[str] = Field(default_factory=list, max_length=8)
    limitations: list[str] = Field(default_factory=list, max_length=6)
    open_questions: list[str] = Field(default_factory=list, max_length=6)


async def synthesize(
    ctx: RunContext,
    *,
    extra: str = "",
    previous: ResearchReport | None = None,
    critique: str | None = None,
    name: str = "agent.synthesize",
    node: str = "synthesize",
    phase: RunPhase = RunPhase.SYNTHESIZING,
) -> ResearchReport:
    """Write the report from the evidence notes (shared by all architectures).
    Runs under the budget's grace, so a run that used up its budget gathering
    still gets a report."""
    await ctx.set_phase(phase)
    if not ctx.tools.notes_for():
        ctx.add_limitation("No usable evidence was gathered, so the report cannot cite sources.")
    parts = [evidence_block(ctx)]
    if extra:
        parts.append(extra)
    if previous is not None:
        parts.append(f"Previous draft to improve:\n{previous.to_markdown()}")
    if critique:
        parts.append(f"Reviewer feedback to address:\n{critique}")
    parts.append(f"Research question: {ctx.query}")
    with ctx.budget.grace():
        async with ctx.recorder.step(
            StepType.SYNTHESIZE, name, {"revision": previous is not None}, node=node
        ) as step:
            draft = await ctx.llm.structured(
                ModelRole.SYNTHESIZER,
                [SystemMessage(prompts.SYNTHESIZER_SYSTEM), HumanMessage("\n\n".join(parts))],
                ReportDraft,
            )
            step.output = {"sections": len(draft.sections), "title": draft.title}
    return ResearchReport(
        title=draft.title,
        executive_summary=draft.executive_summary,
        sections=[ReportSection(heading=s.heading, content=s.content) for s in draft.sections],
        key_findings=draft.key_findings,
        limitations=list(dict.fromkeys([*draft.limitations, *ctx.limitations])),
        open_questions=draft.open_questions,
    )
