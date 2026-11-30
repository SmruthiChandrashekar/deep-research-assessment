"""Placeholder graphs for the three architectures, used until Phase 7.

Each one already has the real **graph shape** from docs/ARCHITECTURES.md §6 (a
cycle for A, a ``Send`` fan-out for B, a critic loop for C) and records steps,
plans and phases exactly as the real one will. The node bodies are deterministic
stubs: no LLM call and no web search happens, and the report says so plainly.

This lets the API, queue, worker, orchestrator, recorder and trace endpoints run
end to end now; Phase 6 adds models and tools, Phase 7 replaces these node bodies.
"""

from __future__ import annotations

import operator
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send

from app.agents.base import RunContext
from app.domain.enums import StepType
from app.domain.report import ReportSection, ResearchReport
from app.domain.run_state import RunPhase
from app.llm.routing import ModelRole

PLACEHOLDER_NOTE = (
    "Placeholder run: the {name} graph structure ran, but no web search or model call was made. "
    "Real models and tools arrive in Phase 6 and the real node logic in Phase 7."
)


class PlaceholderState(TypedDict, total=False):
    query: str
    plan: list[str]
    findings: Annotated[list[str], operator.add]
    turns: int
    rounds: int
    draft: bool
    score: int
    report: ResearchReport
    question: str  # set on each Send to a worker (B)
    index: int


Node = Callable[[PlaceholderState], Awaitable[dict[str, Any]]]


async def _noop(state: PlaceholderState) -> dict[str, Any]:
    return {}


def _graph_with_nodes(
    nodes: dict[str, Node],
) -> StateGraph[PlaceholderState, None, PlaceholderState, PlaceholderState]:
    graph: StateGraph[PlaceholderState, None, PlaceholderState, PlaceholderState] = StateGraph(
        PlaceholderState
    )
    for name, fn in nodes.items():
        # LangGraph's add_node overloads do not accept a plain async callable type alias.
        graph.add_node(name, cast(Any, fn))
    return graph


class _Placeholder:
    name: str
    description: str
    control_flow: str
    model_roles: Sequence[ModelRole]
    allowed_tools: frozenset[str]
    implementation = "placeholder"

    def _graph(self, nodes: dict[str, Node]) -> CompiledStateGraph[Any, Any, Any, Any]:
        raise NotImplementedError

    def _nodes(self, ctx: RunContext) -> dict[str, Node]:
        raise NotImplementedError

    def build_graph(self, ctx: RunContext) -> CompiledStateGraph[Any, Any, Any, Any]:
        return self._graph(self._nodes(ctx))

    def graph_mermaid(self) -> str:
        names = self._node_names()
        return str(self._graph(dict.fromkeys(names, _noop)).get_graph().draw_mermaid())

    def _node_names(self) -> list[str]:
        raise NotImplementedError

    async def run(self, ctx: RunContext) -> ResearchReport:
        graph = self.build_graph(ctx)
        result = await graph.ainvoke(
            {"query": ctx.query}, config={"recursion_limit": max(25, ctx.budget.budget.max_steps * 4)}
        )
        report: ResearchReport = result["report"]
        return report

    async def _synthesize(self, ctx: RunContext, findings: list[str]) -> dict[str, Any]:
        await ctx.set_phase(RunPhase.SYNTHESIZING)
        async with ctx.recorder.step(StepType.SYNTHESIZE, "agent.synthesize", node="synthesize") as step:
            note = PLACEHOLDER_NOTE.format(name=self.name)
            ctx.add_limitation(note)
            report = ResearchReport(
                title=f"Placeholder report: {ctx.query[:80]}",
                executive_summary=note,
                sections=[
                    ReportSection(
                        heading="What ran", content=f"The `{self.name}` graph: {self.control_flow}."
                    ),
                    ReportSection(heading="What the real architecture does", content=self.description),
                ],
                key_findings=findings,
                limitations=list(ctx.limitations),
            )
            step.output = {"sections": len(report.sections), "findings": len(findings)}
        return {"report": report}


# --------------------------------------------------------------------------- A · react


class PlaceholderReact(_Placeholder):
    name = "react"
    description = (
        "One model with tool calling decides its next action after every observation: search, read a "
        "source, or finish. Planning is implicit."
    )
    control_flow = "LLM-driven loop: agent ⇄ tools until the agent calls finish or the budget is spent"
    model_roles: Sequence[ModelRole] = (ModelRole.WORKER, ModelRole.NOTES, ModelRole.SYNTHESIZER)
    allowed_tools = frozenset({"web_search", "read_source", "finish"})

    def _node_names(self) -> list[str]:
        return ["agent", "tools", "synthesize"]

    def _graph(self, nodes: dict[str, Node]) -> CompiledStateGraph[Any, Any, Any, Any]:
        g = _graph_with_nodes(nodes)
        g.add_edge(START, "agent")
        g.add_conditional_edges(
            "agent",
            lambda s: "tools" if s.get("turns", 0) < 2 else "synthesize",
            {"tools": "tools", "synthesize": "synthesize"},
        )
        g.add_edge("tools", "agent")
        g.add_edge("synthesize", END)
        return g.compile()

    def _nodes(self, ctx: RunContext) -> dict[str, Node]:
        async def agent(state: PlaceholderState) -> dict[str, Any]:
            turn = state.get("turns", 0)
            async with ctx.recorder.step(StepType.NODE, "agent.decide", {"turn": turn}, node="agent") as s:
                s.output = {"decision": "web_search" if turn < 2 else "finish"}
            if turn == 0:
                await ctx.save_plan({"first_action": "web_search", "query": state["query"]}, "implicit plan")
            return {}

        async def tools(state: PlaceholderState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            turn = state.get("turns", 0)
            async with ctx.recorder.step(
                StepType.TOOL_CALL, "tool.web_search", {"turn": turn}, node="tools"
            ) as s:
                s.output = {"placeholder": True}
            return {"turns": turn + 1, "findings": [f"Placeholder observation {turn + 1}"]}

        async def synthesize(state: PlaceholderState) -> dict[str, Any]:
            return await self._synthesize(ctx, state.get("findings", []))

        return {"agent": agent, "tools": tools, "synthesize": synthesize}


# --------------------------------------------------------------------------- B · plan_parallel


class PlaceholderPlanParallel(_Placeholder):
    name = "plan_parallel"
    description = (
        "A planner splits the query into 2–6 sub-questions; one worker per sub-question searches, reads "
        "and answers in parallel; a synthesizer merges the findings."
    )
    control_flow = "Plan-driven DAG: plan → parallel workers (Send) → gap check → synthesize"
    model_roles: Sequence[ModelRole] = (
        ModelRole.PLANNER,
        ModelRole.WORKER,
        ModelRole.NOTES,
        ModelRole.SYNTHESIZER,
    )
    allowed_tools = frozenset({"web_search", "read_source"})

    def _node_names(self) -> list[str]:
        return ["plan", "worker", "gap_check", "synthesize"]

    def _graph(self, nodes: dict[str, Node]) -> CompiledStateGraph[Any, Any, Any, Any]:
        g = _graph_with_nodes(nodes)
        g.add_edge(START, "plan")
        g.add_conditional_edges(
            "plan",
            lambda s: [Send("worker", {"question": q, "index": i}) for i, q in enumerate(s.get("plan", []))],
            ["worker"],
        )
        g.add_edge("worker", "gap_check")
        g.add_edge("gap_check", "synthesize")
        g.add_edge("synthesize", END)
        return g.compile()

    def _nodes(self, ctx: RunContext) -> dict[str, Node]:
        async def plan(state: PlaceholderState) -> dict[str, Any]:
            questions = [f"Background on: {state['query']}", f"Open debates about: {state['query']}"]
            async with ctx.recorder.step(
                StepType.PLAN, "agent.plan", {"query": state["query"]}, node="plan"
            ) as s:
                s.output = {"subquestions": questions}
            await ctx.save_plan({"subquestions": questions}, "initial decomposition (placeholder)")
            return {"plan": questions}

        async def worker(state: PlaceholderState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            i, question = state["index"], state["question"]
            async with (
                ctx.recorder.step(
                    StepType.WORKER, f"agent.worker[{i}]", {"question": question}, node="worker"
                ),
                ctx.recorder.step(StepType.TOOL_CALL, "tool.web_search", {"query": question}) as s,
            ):
                s.output = {"placeholder": True}
            return {"findings": [f"Placeholder finding for sub-question {i + 1}"]}

        async def gap_check(state: PlaceholderState) -> dict[str, Any]:
            async with ctx.recorder.step(StepType.NODE, "agent.gap_check", node="gap_check") as s:
                s.output = {"gap": False, "findings": len(state.get("findings", []))}
            return {}

        async def synthesize(state: PlaceholderState) -> dict[str, Any]:
            return await self._synthesize(ctx, sorted(state.get("findings", [])))

        return {"plan": plan, "worker": worker, "gap_check": gap_check, "synthesize": synthesize}


# --------------------------------------------------------------------------- C · critique


class PlaceholderCritique(_Placeholder):
    name = "critique"
    description = (
        "Writes a full draft early, lets a critic score it and list gaps, researches exactly those gaps, "
        "and revises until the critic is satisfied or the rounds run out."
    )
    control_flow = "Critic-driven loop: outline → research → draft → critique ⇄ (research → revise)"
    model_roles: Sequence[ModelRole] = (
        ModelRole.PLANNER,
        ModelRole.CRITIC,
        ModelRole.NOTES,
        ModelRole.SYNTHESIZER,
    )
    allowed_tools = frozenset({"web_search", "read_source"})

    def _node_names(self) -> list[str]:
        return ["outline", "research", "draft", "critique", "revise", "synthesize"]

    def _graph(self, nodes: dict[str, Node]) -> CompiledStateGraph[Any, Any, Any, Any]:
        g = _graph_with_nodes(nodes)
        g.add_edge(START, "outline")
        g.add_edge("outline", "research")
        g.add_conditional_edges(
            "research",
            lambda s: "revise" if s.get("draft") else "draft",
            {"draft": "draft", "revise": "revise"},
        )
        g.add_edge("draft", "critique")
        g.add_edge("revise", "critique")
        g.add_conditional_edges(
            "critique",
            lambda s: "research" if s.get("score", 0) < 8 else "synthesize",
            {"research": "research", "synthesize": "synthesize"},
        )
        g.add_edge("synthesize", END)
        return g.compile()

    def _nodes(self, ctx: RunContext) -> dict[str, Node]:
        async def outline(state: PlaceholderState) -> dict[str, Any]:
            async with ctx.recorder.step(
                StepType.PLAN, "agent.outline", {"query": state["query"]}, node="outline"
            ):
                pass
            await ctx.save_plan({"outline": ["Context", "Evidence", "Open questions"]}, "initial outline")
            return {"rounds": 0}

        async def research(state: PlaceholderState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            async with ctx.recorder.step(StepType.TOOL_CALL, "tool.web_search", node="research") as s:
                s.output = {"placeholder": True, "round": state.get("rounds", 0)}
            return {"findings": [f"Placeholder evidence, round {state.get('rounds', 0) + 1}"]}

        async def draft(state: PlaceholderState) -> dict[str, Any]:
            async with ctx.recorder.step(StepType.SYNTHESIZE, "agent.draft", node="draft"):
                pass
            return {"draft": True}

        async def critique(state: PlaceholderState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.CRITIQUING)
            round_no = state.get("rounds", 0)
            score = 6 if round_no == 0 else 9  # one revision round, then pass
            async with ctx.recorder.step(
                StepType.CRITIQUE, "agent.critique", {"round": round_no}, node="critique"
            ) as s:
                s.output = {"score": score}
            if score < 8:
                await ctx.save_plan({"follow_up_queries": ["placeholder gap"]}, f"critic score {score}/10")
            return {"score": score, "rounds": round_no + 1}

        async def revise(state: PlaceholderState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.REPLANNING)
            async with ctx.recorder.step(StepType.REVISE, "agent.revise", node="revise"):
                pass
            return {}

        async def synthesize(state: PlaceholderState) -> dict[str, Any]:
            return await self._synthesize(ctx, state.get("findings", []))

        return {
            "outline": outline,
            "research": research,
            "draft": draft,
            "critique": critique,
            "revise": revise,
            "synthesize": synthesize,
        }
