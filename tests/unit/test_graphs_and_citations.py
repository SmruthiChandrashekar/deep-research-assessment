import uuid
from dataclasses import dataclass

import pytest

from app.agents.citations import validate_citations
from app.agents.critique import route_after_critique, route_after_research
from app.agents.plan_parallel import route_after_gap_check, route_after_plan
from app.agents.react import route_after_agent
from app.agents.registry import ARCHITECTURES, UnknownArchitecture, get_architecture
from app.domain.report import ReportSection, ResearchReport


@dataclass(frozen=True)
class Src:
    id: uuid.UUID
    number: int
    url: str
    title: str


SOURCES = [Src(uuid.uuid4(), n, f"https://site{n}.org", f"Source {n}") for n in (1, 2, 3)]


def report(**overrides):
    data = {
        "title": "T",
        "executive_summary": "Heat pumps work in the cold [1] but lose efficiency [9].",
        "sections": [
            ReportSection(heading="A", content="Measured COP stays above two [1, 2]. Claims vary [7]."),
            ReportSection(heading="B", content=" ".join(["word"] * 30) + "\n\nShort cited line [3]."),
        ],
        "key_findings": ["Efficiency drops below minus fifteen [2][8]."],
    }
    data.update(overrides)
    return ResearchReport(**data)


def test_invented_citations_are_removed_and_counted():
    cleaned, stats = validate_citations(report(), SOURCES)
    assert stats == {"valid": 5, "invalid": 3, "uncited_paragraphs": 1, "distinct_sources_cited": 3}
    assert "[9]" not in cleaned.executive_summary
    assert cleaned.executive_summary.endswith("lose efficiency.")
    assert "[1][2]" in cleaned.sections[0].content
    assert "[7]" not in cleaned.sections[0].content
    assert cleaned.key_findings == ["Efficiency drops below minus fifteen [2]."]


def test_citation_list_is_rebuilt_from_the_markers_that_remain():
    cleaned, _ = validate_citations(report(), SOURCES)
    assert [(c.number, c.url) for c in cleaned.citations] == [
        (1, "https://site1.org"),
        (2, "https://site2.org"),
        (3, "https://site3.org"),
    ]
    assert cleaned.citations[0].source_id == str(SOURCES[0].id)


def test_no_sources_means_no_citations_survive():
    cleaned, stats = validate_citations(report(), [])
    assert cleaned.citations == []
    assert stats["valid"] == 0
    assert stats["invalid"] == 8


@pytest.mark.parametrize(
    ("name", "nodes", "edges"),
    [
        (
            "react",
            {"agent", "tools", "synthesize"},
            ["agent -.-> tools", "tools -.-> agent", "tools -.-> synthesize", "agent -.-> synthesize"],
        ),
        (
            "plan_parallel",
            {"plan", "worker", "gap_check", "synthesize"},
            ["plan -.-> worker", "worker --> gap_check", "gap_check -.-> synthesize"],
        ),
        (
            "critique",
            {"outline", "research", "draft", "critique", "revise", "finalize"},
            [
                "critique -.-> research",
                "research -.-> revise",
                "revise --> critique",
                "critique -.-> finalize",
            ],
        ),
    ],
)
def test_each_graph_has_its_documented_shape(name, nodes, edges):
    architecture = ARCHITECTURES[name]
    mermaid = architecture.graph_mermaid()
    for node in nodes:
        assert f"\t{node}(" in mermaid, node
    for edge in edges:
        assert edge in mermaid, edge
    assert architecture.implementation == "langgraph"


def test_routing_functions():
    from langchain_core.messages import AIMessage

    call = AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "q"}, "id": "1"}])
    assert route_after_agent({"messages": [call]}) == "tools"
    assert route_after_agent({"messages": [AIMessage(content="no tool")]}) == "agent"
    assert route_after_agent({"finished": True}) == "synthesize"

    assert route_after_plan({"plan": []}) == "synthesize"
    sends = route_after_plan({"plan": [{"question": "a?", "search_queries": ["a"]}] * 3})
    assert [s.arg["index"] for s in sends] == [0, 1, 2]
    extra = route_after_gap_check(
        {"plan": [{}] * 3, "pending": [{"question": "b?", "search_queries": ["b"]}]}
    )
    assert [s.arg["index"] for s in extra] == [3]
    assert route_after_gap_check({"pending": []}) == "synthesize"

    assert route_after_research({}) == "draft"
    assert route_after_research({"draft": report()}) == "revise"
    assert route_after_critique({"done": True}) == "finalize"
    assert route_after_critique({}) == "research"


def test_unknown_architecture_is_rejected():
    with pytest.raises(UnknownArchitecture, match="choose one of"):
        get_architecture("nope")


def test_react_history_is_compacted_but_stays_valid():
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    from app.agents.react import SHORTENED, _prompt_tokens, compact_history

    search = "\n".join(f"[{n}] Title {n} — https://example.org/{n}\n" + "snippet " * 60 for n in range(1, 6))
    messages = [SystemMessage("system"), HumanMessage("question")]
    for turn in range(6):
        call = {"name": "web_search", "args": {"query": f"q{turn}"}, "id": f"c{turn}"}
        messages += [AIMessage("", tool_calls=[call]), ToolMessage(search, tool_call_id=f"c{turn}")]

    assert compact_history(messages, max_tokens=100_000) == messages  # small prompts are untouched
    compacted = compact_history(messages, max_tokens=2_000)
    assert _prompt_tokens(compacted) <= 2_000
    assert len(compacted) == len(messages)  # every tool call keeps its reply
    tools = [m for m in compacted if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tools] == [f"c{t}" for t in range(6)]
    assert all(m.content == search for m in tools[-2:])  # the newest results stay whole
    assert SHORTENED in tools[0].content
    assert "[3] Title 3" in tools[0].content  # source numbers survive
    assert messages[3].content == search  # the graph state is not changed
