"""Phase 9 exit criteria: /compare produces stored evaluations with per-metric
scores, rationale and a winner, the judge sees both orders, and the evaluation
joins the comparison's trace."""

import pytest
from sqlalchemy import select

from app.db.models import Evaluation
from app.evaluation import judge as judge_module
from app.evaluation.schemas import DimensionScores, PairVerdict

pytestmark = pytest.mark.integration

QUERY = "How do heat pumps perform in cold climates?"


def scores(n: int) -> DimensionScores:
    return DimensionScores(comprehensiveness=n, depth=n, grounding=n, relevance=n, clarity=n)


async def compare(client, worker):
    comparison_id = (await client.post("/research/compare", json={"query": QUERY})).json()["comparison_id"]
    assert await worker.drain() == 4  # three runs, then the evaluation
    return comparison_id, (await client.get(f"/research/compare/{comparison_id}")).json()


async def test_a_consistent_judge_decides_the_winner(client, worker, sessions, monkeypatch, spans):
    seen = []

    async def prefers_the_longer_report(llm, question, a, b):
        seen.append((a.title, len(a.to_markdown()), len(b.to_markdown())))
        a_wins = len(a.to_markdown()) >= len(b.to_markdown())
        return PairVerdict(
            report_a=scores(8 if a_wins else 5),
            report_b=scores(5 if a_wins else 8),
            winner="A" if a_wins else "B",
            reasoning="A is more thorough." if a_wins else "B is more thorough.",
        )

    monkeypatch.setattr(judge_module, "_verdict", prefers_the_longer_report)
    _, body = await compare(client, worker)

    assert body["status"] == "done"
    assert len(seen) == 6  # three pairs, each judged in both orders
    evaluations = body["evaluations"]
    assert [e["rank"] for e in evaluations] == [1, 2, 3]
    assert body["winner_run_id"] == evaluations[0]["run_id"]
    for e in evaluations:
        assert e["judge_model"] == "fake-judge"
        assert e["judge_prompt_version"] == "judge-v1"
        assert e["architecture"] in {"react", "plan_parallel", "critique"}
        assert e["rationale"]
        for key in (
            "citation_validity",
            "citation_density",
            "source_coverage",
            "quality",
            "tokens",
            "llm_calls",
        ):
            assert key in e["metrics"]
        assert e["judge_scores"]["rubric"].keys() == {
            "comprehensiveness",
            "depth",
            "grounding",
            "relevance",
            "clarity",
        }
        assert all(p["consistent"] for p in e["judge_scores"]["pairings"])
    assert evaluations[0]["judge_scores"]["win_rate"] == 1.0
    assert "3 of 3 verdicts agreed" in body["summary"]

    # The grounding check ran against the sources' stored text.
    assert any(e["metrics"].get("claims_checked") for e in evaluations)

    # Stored rows, not only the response.
    async with sessions() as session:
        rows = (await session.execute(select(Evaluation))).scalars().all()
    assert len(rows) == 3

    # The evaluation joins the comparison's trace.
    finished = spans.get_finished_spans()
    [request] = [s for s in finished if s.name == "POST /research/compare" and s.parent is None]
    [evaluation] = [s for s in finished if s.name == "job.evaluate_comparison"]
    assert evaluation.context.trace_id == request.context.trace_id
    judge_spans = [s for s in finished if s.name == "eval.judge"]
    assert len(judge_spans) == 3
    assert {s.context.trace_id for s in judge_spans} == {request.context.trace_id}


async def test_position_bias_is_cancelled_by_swapping_orders(client, worker, monkeypatch):
    async def always_prefers_a(llm, question, a, b):
        return PairVerdict(report_a=scores(9), report_b=scores(4), winner="A", reasoning="A first.")

    monkeypatch.setattr(judge_module, "_verdict", always_prefers_a)
    _, body = await compare(client, worker)
    for e in body["evaluations"]:
        assert e["judge_scores"]["win_rate"] == 0.5  # every pairing a tie
        assert not any(p["consistent"] for p in e["judge_scores"]["pairings"])
    assert "0 of 3 verdicts agreed" in body["summary"]


async def test_an_unavailable_judge_still_completes_on_measured_metrics(client, worker, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("judge provider down")

    monkeypatch.setattr(judge_module, "_verdict", broken)
    _, body = await compare(client, worker)
    assert body["status"] == "done"
    assert body["winner_run_id"] is not None
    assert "measured metrics only: the judge was unavailable (RuntimeError)" in body["summary"]
    for e in body["evaluations"]:
        assert e["judge_scores"] == {}
        if e["metrics"]["status"] == "done":
            assert abs(e["overall_score"] - 100 * e["metrics"]["quality"]) <= 0.1


async def test_comparison_runs_go_one_at_a_time_and_cancelled_ones_are_skipped(client, worker, sessions):
    from app.db.models import Job
    from app.domain.enums import JobType

    async def queued_run_jobs():
        async with sessions() as session:
            rows = (
                (await session.execute(select(Job).where(Job.type == JobType.RUN_RESEARCH))).scalars().all()
            )
        return [j for j in rows if j.status.value == "queued"]

    body = (await client.post("/research/compare", json={"query": QUERY})).json()
    runs = body["run_ids"]  # architecture -> run id
    assert len(await queued_run_jobs()) == 1  # only the first run is queued

    # Cancel a run that is still waiting (no job yet): the chain must skip it.
    started = {j.payload["run_id"] for j in await queued_run_jobs()}
    waiting = next(rid for rid in runs.values() if rid not in started)
    assert (await client.post(f"/research/{waiting}/cancel")).status_code == 202

    assert await worker.run_once()  # the first run
    assert len(await queued_run_jobs()) == 1  # ...which queued exactly one more
    await worker.drain()
    comparison = (await client.get(f"/research/compare/{body['comparison_id']}")).json()
    statuses = {r["run_id"]: r["status"] for r in comparison["runs"]}
    assert statuses[waiting] == "cancelled"
    assert sorted(statuses.values()) == ["cancelled", "done", "done"]
    assert comparison["status"] == "done"
    assert len(comparison["evaluations"]) == 3
