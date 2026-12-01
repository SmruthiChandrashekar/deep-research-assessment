"""Architecture C: draft, critique, revise (docs/ARCHITECTURES.md §5).

Write a full draft early, let a critic score it and name its gaps, research
exactly those gaps, and revise, until the critic is satisfied or the rounds run out.

    START → outline → research → draft → critique ─(done)→ finalize → END
                         ↑                    │
                         └──── (gaps) ────────┘   research → revise → critique

Every follow-up search is traceable to a critique: each round saves a new plan
version whose reason quotes the critic's score.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field

from app.agents import prompts
from app.agents.base import RunContext
from app.agents.common import (
    Graph,
    GraphArchitecture,
    Node,
    ResearchState,
    evidence_block,
    gather_for,
    synthesize,
    within_budget,
)
from app.domain.enums import StepType
from app.domain.run_state import RunPhase
from app.llm.routing import ModelRole
from app.llm.schemas import StrictModel


class Outline(StrictModel):
    sections: list[str] = Field(min_length=2, max_length=6)
    search_queries: list[str] = Field(min_length=1, max_length=4)


class Critique(StrictModel):
    score: int = Field(ge=0, le=10)
    unsupported_claims: list[str] = Field(default_factory=list, max_length=6)
    missing_angles: list[str] = Field(default_factory=list, max_length=6)
    follow_up_queries: list[str] = Field(default_factory=list, max_length=3)

    def as_feedback(self) -> str:
        lines = [f"Score: {self.score}/10"]
        lines += [f"Unsupported claim: {c}" for c in self.unsupported_claims]
        lines += [f"Missing angle: {a}" for a in self.missing_angles]
        return "\n".join(lines)


def route_after_research(state: ResearchState) -> str:
    return "revise" if state.get("draft") is not None else "draft"


def route_after_critique(state: ResearchState) -> str:
    return "finalize" if state.get("done") else "research"


class CritiqueArchitecture(GraphArchitecture):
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
    node_names = ("outline", "research", "draft", "critique", "revise", "finalize")

    def wire(self, graph: Graph) -> None:
        graph.set_entry_point("outline")
        graph.add_edge("outline", "research")
        graph.add_conditional_edges("research", route_after_research, {"draft": "draft", "revise": "revise"})
        graph.add_edge("draft", "critique")
        graph.add_edge("revise", "critique")
        graph.add_conditional_edges(
            "critique", route_after_critique, {"research": "research", "finalize": "finalize"}
        )
        graph.set_finish_point("finalize")

    def nodes(self, ctx: RunContext) -> dict[str, Node]:
        async def outline(state: ResearchState) -> dict[str, Any]:
            async def make() -> Outline:
                async with ctx.recorder.step(
                    StepType.PLAN, "agent.outline", {"query": state["query"]}, node="outline"
                ) as s:
                    result = await ctx.llm.structured(
                        ModelRole.PLANNER,
                        [
                            SystemMessage(prompts.OUTLINE_SYSTEM),
                            HumanMessage(f"Research question: {state['query']}"),
                        ],
                        Outline,
                    )
                    s.output = result.model_dump()
                return result

            result = await within_budget(ctx, make)
            if result is None:
                return {
                    "outline": {"sections": [], "search_queries": []},
                    "queries": [state["query"]],
                    "rounds": 0,
                }
            await ctx.save_plan(result.model_dump(), "initial outline")
            return {"outline": result.model_dump(), "queries": result.search_queries[:3], "rounds": 0}

        async def research(state: ResearchState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            queries = state.get("queries") or []
            async with ctx.recorder.step(
                StepType.NODE, "agent.research", {"queries": queries}, node="research"
            ) as s:
                # Each query is researched concurrently; the per-query reads run in order.
                gathered = await within_budget(
                    ctx,
                    lambda: asyncio.gather(
                        *(gather_for(ctx, [q], question=state["query"], per_query=2) for q in queries)
                    ),
                )
                s.output = {"notes_added": sum(gathered or [])}
            return {"queries": []}

        async def draft(state: ResearchState) -> dict[str, Any]:
            sections = state.get("outline", {}).get("sections") or []
            extra = ("Use these sections:\n" + "\n".join(f"- {h}" for h in sections)) if sections else ""
            return {"draft": await synthesize(ctx, extra=extra, name="agent.draft", node="draft")}

        async def critique(state: ResearchState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.CRITIQUING)
            rounds = state.get("rounds", 0)
            current = state["draft"]

            async def review() -> Critique:
                async with ctx.recorder.step(
                    StepType.CRITIQUE, "agent.critique", {"round": rounds}, node="critique"
                ) as s:
                    result = await ctx.llm.structured(
                        ModelRole.CRITIC,
                        [
                            SystemMessage(prompts.CRITIC_SYSTEM),
                            HumanMessage(
                                f"{evidence_block(ctx)}\n\nReport to review:\n{current.to_markdown()}\n\n"
                                f"Research question: {state['query']}"
                            ),
                        ],
                        Critique,
                    )
                    s.output = result.model_dump()
                    s.attributes.update({"critique.score": result.score, "critique.round": rounds})
                return result

            result = await within_budget(ctx, review)
            if result is None:
                return {"done": True}
            stop_reason = (
                "score reached the threshold"
                if result.score >= ctx.options.critique_threshold
                else "no follow-up queries"
                if not result.follow_up_queries
                else "revision limit reached"
                if rounds >= ctx.options.max_revisions
                else "budget nearly spent"
                if ctx.budget.remaining_fraction() < 0.15
                else None
            )
            async with ctx.recorder.step(
                StepType.NODE, "agent.critique_decision", {"round": rounds}, node="critique"
            ) as decision:
                decision.output = {
                    "stop_reason": stop_reason,
                    "score": result.score,
                    "rounds": rounds,
                    "max_revisions": ctx.options.max_revisions,
                    "budget_remaining": round(ctx.budget.remaining_fraction(), 3),
                }
            if stop_reason is not None:
                if result.score < ctx.options.critique_threshold:
                    ctx.add_limitation(
                        f"The reviewer's last score was {result.score}/10 after {rounds} revision round(s) "
                        f"({stop_reason})."
                    )
                return {"done": True, "critique": result.model_dump()}
            await ctx.save_plan(
                {"follow_up_queries": result.follow_up_queries, "missing_angles": result.missing_angles},
                f"critic score {result.score}/10",
            )
            return {"queries": result.follow_up_queries, "critique": result.model_dump()}

        async def revise(state: ResearchState) -> dict[str, Any]:
            feedback = Critique.model_validate(state["critique"]).as_feedback()
            report = await synthesize(
                ctx,
                previous=state["draft"],
                critique=feedback,
                name="agent.revise",
                node="revise",
                phase=RunPhase.REPLANNING,
            )
            return {"draft": report, "rounds": state.get("rounds", 0) + 1}

        async def finalize(state: ResearchState) -> dict[str, Any]:
            report = state["draft"]
            merged = list(dict.fromkeys([*report.limitations, *ctx.limitations]))
            return {"report": report.model_copy(update={"limitations": merged})}

        return {
            "outline": outline,
            "research": research,
            "draft": draft,
            "critique": critique,
            "revise": revise,
            "finalize": finalize,
        }
