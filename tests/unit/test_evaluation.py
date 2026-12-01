import uuid

from app.domain.report import Citation, ReportSection, ResearchReport
from app.evaluation.judge import PairResult
from app.evaluation.metrics import RunEvidence, SourceEvidence, claims, measured, quality_score, sample_claims
from app.evaluation.scoring import judge_component, score_runs, summarize


def report(paragraphs: list[str], cited: list[int]) -> ResearchReport:
    return ResearchReport(
        title="Heat pumps",
        executive_summary=paragraphs[0],
        sections=[ReportSection(heading=f"S{i}", content=p) for i, p in enumerate(paragraphs[1:], start=1)],
        citations=[Citation(number=n, source_id=str(n), url=f"https://d{n}.example.org/x") for n in cited],
    )


def evidence(architecture: str, rpt: ResearchReport | None, **kw) -> RunEvidence:
    sources = {
        n: SourceEvidence(
            n, str(n), f"https://d{n % 2}.example.org/{n}", f"d{n % 2}.example.org", f"excerpt {n}"
        )
        for n in range(1, 7)
    }
    return RunEvidence(
        run_id=kw.pop("run_id", uuid.uuid4()),
        architecture=architecture,
        status="done" if rpt else "failed",
        report=rpt,
        sources=sources,
        citation_stats=kw.pop("citation_stats", {"valid": 4, "invalid": 0}),
        usage=kw.pop("usage", {"llm_calls": 5, "tokens_in": 900, "tokens_out": 100}),
        latency_seconds=kw.pop("latency", 60.0),
        **kw,
    )


GOOD = report(
    [
        "Cold-climate units keep working at -15 C [1]. They lose capacity below that [2].",
        "Efficiency falls as temperature drops [1][3].",
        "Backup heat is common in very cold regions [4].",
    ],
    [1, 2, 3, 4],
)
THIN = report(["Heat pumps work in the cold [1].", "They are popular.", "Costs vary."], [1])


def test_claims_are_cited_sentences_with_their_markers():
    found = claims(GOOD)
    assert [c.numbers for c in found] == [(1,), (2,), (1, 3), (4,)]
    assert found[0].text.startswith("Cold-climate units")


def test_claim_sampling_is_reproducible_per_run():
    run_id = uuid.uuid4()
    long = report(
        [" ".join(f"Fact {i} holds [{i % 6 + 1}]." for i in range(30)), "Body [1].", "More [2]."], [1, 2]
    )
    first = sample_claims(evidence("react", long, run_id=run_id))
    again = sample_claims(evidence("react", long, run_id=run_id))
    assert len(first) == 8
    assert first == again
    assert [c.id for c in first] == list(range(1, 9))


def test_measured_metrics_from_stored_data():
    m = measured(evidence("react", GOOD))
    assert m["citation_validity"] == 1.0
    assert m["citation_density"] == 1.0
    assert m["distinct_sources_cited"] == 4
    assert m["source_coverage"] == 0.8  # 4 of the 5-source target
    assert m["distinct_domains_cited"] == 2
    assert m["tokens"] == 1000
    thin = measured(evidence("critique", THIN, citation_stats={"valid": 1, "invalid": 1}))
    assert thin["citation_validity"] == 0.5
    assert thin["citation_density"] == round(1 / 3, 3)


def test_quality_ignores_an_unchecked_grounding_rate():
    m = {"citation_validity": 1.0, "citation_density": 0.5, "source_coverage": 0.6}
    assert quality_score(m) == (1.0 + 0.5 + 0.6) / 3
    assert quality_score({**m, "grounding_rate": None}) == quality_score(m)
    assert quality_score({**m, "grounding_rate": 0.1}) < quality_score(m)


def scores(run, a, b, **rubric):
    base = dict.fromkeys(("comprehensiveness", "depth", "grounding", "relevance", "clarity"), 5)
    return {run: [dict(base, **rubric)] * 2}


def test_inconsistent_verdicts_count_as_ties():
    a, b = uuid.uuid4(), uuid.uuid4()
    pair = PairResult(a, b, winner=None, consistent=False, scores={**scores(a, a, b), **scores(b, a, b)})
    j = judge_component(a, [pair], {a: "react", b: "critique"})
    assert j["win_rate"] == 0.5
    assert j["pairings"][0]["result"] == "tie"
    assert j["pairings"][0]["consistent"] is False


def test_ranking_combines_judge_and_quality_and_failed_runs_rank_last():
    good, thin, failed = evidence("plan_parallel", GOOD), evidence("react", THIN), evidence("critique", None)
    metrics = {e.run_id: measured(e) for e in (good, thin, failed)}
    pair = PairResult(
        good.run_id,
        thin.run_id,
        winner=good.run_id,
        consistent=True,
        scores={**scores(good.run_id, 0, 0, depth=9), **scores(thin.run_id, 0, 0, depth=3)},
        reasoning=["first as A: deeper", "second as A: deeper"],
    )
    ranked = score_runs([thin, failed, good], metrics, [pair])
    assert [s.architecture for s in ranked] == ["plan_parallel", "react", "critique"]
    assert [s.rank for s in ranked] == [1, 2, 3]
    assert ranked[2].overall == 0.0
    assert ranked[0].judge["win_rate"] == 1.0
    assert "won 1 of 1" in ranked[0].rationale
    text = summarize(ranked, judge_model="judge-x", pairs=[pair])
    assert text.startswith("plan_parallel ranked first")
    assert "1 of 1 verdicts agreed" in text
    assert "critique (failed)" in text


def test_without_a_judge_the_score_is_quality_only_and_the_summary_says_so():
    good, thin = evidence("plan_parallel", GOOD), evidence("react", THIN)
    metrics = {e.run_id: measured(e) for e in (good, thin)}
    ranked = score_runs([good, thin], metrics, [])
    assert ranked[0].overall == round(100 * quality_score(metrics[good.run_id]), 1)
    assert "measured metrics only: the judge was unavailable" in summarize(
        ranked, judge_model="none", pairs=[], judge_note="the judge was unavailable"
    )
