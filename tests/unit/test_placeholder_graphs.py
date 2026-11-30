"""Runs each placeholder LangGraph graph with in-memory collaborators and checks
its control flow: the order of nodes it visits, its plan versions and phases."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest

from app.agents.base import Budget, BudgetTracker, RunContext
from app.agents.registry import ARCHITECTURES, UnknownArchitecture, get_architecture
from app.domain.run_state import RunPhase
from app.guardrails.base import GuardrailPipeline
from app.orchestrator.collaborators import UnavailableModelGateway, UnavailableTools


@dataclass
class Handle:
    output: dict | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    attributes: dict = field(default_factory=dict)


@dataclass
class MemoryRecorder:
    steps: list[tuple[str, str | None]] = field(default_factory=list)
    plans: list[tuple[dict, str]] = field(default_factory=list)

    @asynccontextmanager
    async def step(self, step_type, name, input=None, *, node=None, model=None):
        self.steps.append((name, node))
        yield Handle()

    async def save_plan(self, content, reason):
        self.plans.append((content, reason))
        return len(self.plans)


def make_ctx(recorder: MemoryRecorder, phases: list[RunPhase]) -> RunContext:
    async def set_phase(phase: RunPhase) -> None:
        phases.append(phase)

    return RunContext(
        run_id=uuid.uuid4(),
        query="How do heat pumps perform in cold climates?",
        budget=BudgetTracker(Budget()),
        llm=UnavailableModelGateway(),
        tools=UnavailableTools(),
        recorder=recorder,
        guardrails=GuardrailPipeline(),
        set_phase=set_phase,
        save_plan=recorder.save_plan,
    )


def run_architecture(name: str):
    recorder, phases = MemoryRecorder(), []
    report = asyncio.run(get_architecture(name).run(make_ctx(recorder, phases)))
    return report, recorder, phases


def test_react_cycles_agent_and_tools_then_synthesizes():
    report, recorder, phases = run_architecture("react")
    assert [n for _, n in recorder.steps] == ["agent", "tools", "agent", "tools", "agent", "synthesize"]
    assert len(recorder.plans) == 1
    assert phases[-1] is RunPhase.SYNTHESIZING
    assert "Placeholder run" in report.executive_summary


def test_plan_parallel_fans_out_one_worker_per_subquestion():
    report, recorder, _ = run_architecture("plan_parallel")
    names = [name for name, _ in recorder.steps]
    assert names[0] == "agent.plan"
    assert sorted(n for n in names if n.startswith("agent.worker")) == ["agent.worker[0]", "agent.worker[1]"]
    assert names[-2:] == ["agent.gap_check", "agent.synthesize"]
    assert len(report.key_findings) == 2


def test_critique_loops_once_through_research_and_revise():
    _, recorder, phases = run_architecture("critique")
    nodes = [n for _, n in recorder.steps if n]
    assert nodes == [
        "outline",
        "research",
        "draft",
        "critique",
        "research",
        "revise",
        "critique",
        "synthesize",
    ]
    assert [reason for _, reason in recorder.plans] == ["initial outline", "critic score 6/10"]
    assert RunPhase.CRITIQUING in phases
    assert RunPhase.REPLANNING in phases


@pytest.mark.parametrize("name", ["react", "plan_parallel", "critique"])
def test_every_architecture_documents_its_graph(name):
    architecture = ARCHITECTURES[name]
    mermaid = architecture.graph_mermaid()
    assert "__start__" in mermaid
    assert "synthesize" in mermaid
    assert architecture.implementation == "placeholder"


def test_unknown_architecture_is_rejected():
    with pytest.raises(UnknownArchitecture, match="choose one of"):
        get_architecture("nope")
