"""Architecture B: planner + parallel workers (docs/ARCHITECTURES.md §4).

A planner splits the question into sub-questions; one worker per sub-question
researches at the same time (LangGraph ``Send``); a coverage check may add one
round of extra sub-questions; the synthesizer merges everything.

    START → plan ─Send×N→ worker → gap_check ─Send×M→ worker (once) …
                                             └→ synthesize → END

A worker that fails adds a limitation instead of failing the run; the run fails
with ``all_workers_failed`` only if no worker produced anything.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import Send
from pydantic import Field

from app.agents import prompts
from app.agents.base import AllWorkersFailed, BudgetExceeded, RunContext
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
from app.llm.errors import ProviderUnavailable
from app.llm.routing import ModelRole
from app.llm.schemas import StrictModel


class SubQuestion(StrictModel):
    question: str = Field(min_length=5)
    search_queries: list[str] = Field(min_length=1, max_length=2)


class Plan(StrictModel):
    subquestions: list[SubQuestion] = Field(min_length=2, max_length=5)


class SubFinding(StrictModel):
    answer: str = Field(min_length=1, description="Answer citing sources as [n]")
    confidence: Literal["low", "medium", "high"]


class Coverage(StrictModel):
    covered: bool
    missing: list[SubQuestion] = Field(default_factory=list, max_length=2)


def fan_out(items: list[dict[str, Any]], start: int = 0) -> list[Send]:
    return [
        Send(
            "worker", {"question": sq["question"], "search_queries": sq["search_queries"], "index": start + i}
        )
        for i, sq in enumerate(items)
    ]


def route_after_plan(state: ResearchState) -> list[Send] | str:
    plan = state.get("plan") or []
    return fan_out(plan) if plan else "synthesize"


def route_after_gap_check(state: ResearchState) -> list[Send] | str:
    pending = state.get("pending") or []
    return fan_out(pending, start=len(state.get("plan") or [])) if pending else "synthesize"


def findings_block(findings: list[dict[str, Any]]) -> str:
    done = [f for f in findings if f.get("answer")]
    if not done:
        return ""
    lines = ["Sub-question findings (written by research workers from the same evidence):"]
    for f in sorted(done, key=lambda f: f["index"]):
        lines.append(f"Q: {f['question']}\nA ({f['confidence']} confidence): {f['answer']}")
    return "\n\n".join(lines)


class PlanParallelArchitecture(GraphArchitecture):
    name = "plan_parallel"
    description = (
        "A planner splits the query into 2–5 sub-questions; one worker per sub-question searches, reads "
        "and answers in parallel; a coverage check can add one round; a synthesizer merges the findings."
    )
    control_flow = "Plan-driven DAG: plan → parallel workers (Send) → gap check → synthesize"
    model_roles: Sequence[ModelRole] = (
        ModelRole.PLANNER,
        ModelRole.WORKER,
        ModelRole.NOTES,
        ModelRole.SYNTHESIZER,
    )
    allowed_tools = frozenset({"web_search", "read_source"})
    node_names = ("plan", "worker", "gap_check", "synthesize")

    def wire(self, graph: Graph) -> None:
        graph.set_entry_point("plan")
        graph.add_conditional_edges("plan", route_after_plan, ["worker", "synthesize"])
        graph.add_edge("worker", "gap_check")
        graph.add_conditional_edges("gap_check", route_after_gap_check, ["worker", "synthesize"])
        graph.set_finish_point("synthesize")

    def nodes(self, ctx: RunContext) -> dict[str, Node]:
        async def plan(state: ResearchState) -> dict[str, Any]:
            async def make() -> Plan:
                async with ctx.recorder.step(
                    StepType.PLAN, "agent.plan", {"query": state["query"]}, node="plan"
                ) as s:
                    result = await ctx.llm.structured(
                        ModelRole.PLANNER,
                        [
                            SystemMessage(prompts.PLANNER_SYSTEM),
                            HumanMessage(f"Research question: {state['query']}"),
                        ],
                        Plan,
                    )
                    s.output = result.model_dump()
                    s.attributes["plan.subquestion_count"] = len(result.subquestions)
                return result

            result = await within_budget(ctx, make)
            if result is None:
                return {"plan": []}
            await ctx.save_plan(result.model_dump(), "initial decomposition")
            return {"plan": [sq.model_dump() for sq in result.subquestions]}

        async def worker(state: ResearchState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            i, question = state["index"], state["question"]
            base = {"index": i, "question": question}
            try:
                async with ctx.recorder.step(
                    StepType.WORKER, f"agent.worker[{i}]", {"question": question}, node="worker"
                ) as step:
                    await gather_for(ctx, state.get("search_queries") or [question], question=question)
                    if not ctx.tools.notes_for(question):
                        step.output = {"notes": 0}
                        ctx.add_limitation(f"No usable evidence found for: {question}")
                        return {"findings": [{**base, "error": "no evidence"}]}
                    finding = await ctx.llm.structured(
                        ModelRole.WORKER,
                        [
                            SystemMessage(prompts.WORKER_SYSTEM),
                            HumanMessage(
                                f"{evidence_block(ctx, question=question)}\n\nSub-question: {question}"
                            ),
                        ],
                        SubFinding,
                    )
                    step.output = finding.model_dump()
                return {"findings": [{**base, **finding.model_dump()}]}
            except BudgetExceeded as exc:
                ctx.add_limitation(
                    f"Sub-question cut short by the {exc.limit.replace('_', ' ')} budget: {question}"
                )
                return {"findings": [{**base, "error": "budget"}]}
            except ProviderUnavailable:
                raise  # no model at all: the run cannot succeed
            except Exception as exc:  # one failing worker must not fail the run
                ctx.add_limitation(f"Could not research: {question} ({type(exc).__name__})")
                return {"findings": [{**base, "error": type(exc).__name__}]}

        async def gap_check(state: ResearchState) -> dict[str, Any]:
            findings = state.get("findings", [])
            answered = [f for f in findings if f.get("answer")]
            failed = [f for f in findings if f.get("error") not in (None, "budget", "no evidence")]
            if not answered and not ctx.tools.notes_for() and failed and len(failed) == len(findings):
                # Every worker broke (not merely ran out of budget or found nothing).
                raise AllWorkersFailed("no sub-question produced any evidence")
            gap_round = state.get("gap_round", 0)
            if gap_round >= ctx.options.max_gap_rounds or ctx.budget.remaining_fraction() < 0.35:
                return {"pending": []}

            async def check() -> Coverage:
                async with ctx.recorder.step(StepType.NODE, "agent.gap_check", node="gap_check") as s:
                    result = await ctx.llm.structured(
                        ModelRole.PLANNER,
                        [
                            SystemMessage(prompts.COVERAGE_SYSTEM),
                            HumanMessage(
                                f"{findings_block(findings)}\n\nOriginal question: {state['query']}"
                            ),
                        ],
                        Coverage,
                    )
                    s.output = result.model_dump()
                return result

            coverage = await within_budget(ctx, check)
            if coverage is None or coverage.covered or not coverage.missing:
                return {"pending": [], "gap_round": gap_round + 1}
            extra = [sq.model_dump() for sq in coverage.missing]
            await ctx.save_plan({"added_subquestions": extra}, "coverage gap found after the first round")
            await ctx.set_phase(RunPhase.REPLANNING)
            return {"pending": extra, "gap_round": gap_round + 1}

        async def write(state: ResearchState) -> dict[str, Any]:
            return {"report": await synthesize(ctx, extra=findings_block(state.get("findings", [])))}

        return {"plan": plan, "worker": worker, "gap_check": gap_check, "synthesize": write}
