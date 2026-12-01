"""Each architecture's control flow, run for real on the offline providers.

The fake model behaves deterministically: the ReAct agent searches twice with the
same query (tripping the repeat guard), reads one source, then finishes; coverage
checks report one gap; the critic always scores 5/10 with one follow-up query.
"""

import pytest

pytestmark = pytest.mark.integration

QUERY = "How do heat pumps perform in cold climates?"


def flatten(nodes):
    for node in nodes:
        yield node
        yield from flatten(node["children"])


async def run(client, worker, architecture, budget=None):
    body = {"query": QUERY, "architecture": architecture}
    if budget:
        body["budget"] = budget
    run_id = (await client.post("/research/query", json=body)).json()["run_id"]
    await worker.drain()
    status = (await client.get(f"/research/{run_id}/status")).json()
    trace = (await client.get(f"/research/{run_id}/trace")).json()
    result = (await client.get(f"/research/{run_id}/result")).json()
    return status, trace, result


async def test_react_loops_agent_and_tools_and_blocks_repeated_searches(client, worker):
    status, trace, result = await run(client, worker, "react")
    assert status["status"] == "done"
    steps = list(flatten(trace["steps"]))
    decisions = [s for s in steps if s["name"] == "agent.decide"]
    called = [c["name"] for d in decisions for c in (d["output"] or {}).get("tool_calls", [])]
    # One source is not enough evidence: the first finish is refused, the agent reads another.
    assert called == ["web_search", "web_search", "read_source", "finish", "read_source", "finish"]
    assert [s["name"] for s in steps if s["name"].startswith("guardrail.")] == [
        "guardrail.repeat_action",
        "guardrail.finish_without_evidence",
        "guardrail.output",
    ]
    assert [p["reason"] for p in trace["plans"]] == ["implicit plan: the agent's first action"]
    # Each decision is a model call recorded under the agent node, on the worker role's fast model.
    for d in decisions:
        assert [c["model"] for c in d["children"]] == ["fake-writer-fast"]
    assert result["citation_stats"]["invalid"] == 0


async def test_plan_parallel_fans_out_then_adds_one_gap_round(client, worker):
    status, trace, _ = await run(client, worker, "plan_parallel")
    assert status["status"] == "done"
    root, output_check = trace["steps"]  # the output guardrail runs after the graph
    assert output_check["name"] == "guardrail.output"
    workers = [c for c in root["children"] if c["name"].startswith("agent.worker")]
    assert len(workers) == 3  # 2 planned + 1 from the coverage gap
    assert [p["reason"] for p in trace["plans"]] == [
        "initial decomposition",
        "coverage gap found after the first round",
    ]
    assert [c["name"] for c in root["children"]][-1] == "agent.synthesize"
    planner_calls = [c for c in flatten([root]) if c["name"] == "llm.chat" and c["model"] == "fake-writer"]
    assert planner_calls, "planning and synthesis use the strong model"


async def test_critique_revises_until_the_round_limit_and_says_so(client, worker):
    status, trace, result = await run(client, worker, "critique")
    assert status["status"] == "done"
    steps = list(flatten(trace["steps"]))
    names = [s["name"] for s in steps if s["name"].startswith("agent.")]
    assert names.count("agent.critique") == 4  # draft + 3 revisions, each reviewed
    assert names.count("agent.revise") == 3
    assert [s["output"]["score"] for s in steps if s["name"] == "agent.critique"] == [5, 5, 5, 5]
    reasons = [p["reason"] for p in trace["plans"]]
    assert reasons == ["initial outline"] + ["critic score 5/10"] * 3
    assert any("last score was 5/10" in item for item in result["report"]["limitations"])


async def test_a_spent_budget_still_ends_in_a_report(client, worker):
    status, trace, result = await run(
        client, worker, "plan_parallel", budget={"max_searches": 1, "max_llm_calls": 4}
    )
    assert status["status"] == "done"
    assert result["usage"]["searches"] <= 1
    assert any("budget was reached" in item or "budget" in item for item in result["report"]["limitations"])
    assert any(s["name"] == "agent.synthesize" for s in flatten(trace["steps"]))


async def test_all_three_architectures_use_the_same_tools_and_synthesizer(client, worker):
    seen = {}
    for architecture in ("react", "plan_parallel", "critique"):
        _, trace, _ = await run(client, worker, architecture)
        seen[architecture] = {s["name"] for s in flatten(trace["steps"])}
    shared = {"tool.web_search", "tool.fetch", "llm.chat"}
    assert all(shared <= names for names in seen.values())
    assert "agent.decide" in seen["react"]
    assert "agent.decide" not in seen["plan_parallel"]
    assert "agent.critique" in seen["critique"]
    assert "agent.critique" not in seen["react"]
