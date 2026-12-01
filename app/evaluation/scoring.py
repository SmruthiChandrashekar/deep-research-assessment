"""Combine measured metrics and judge verdicts into scores, ranks and a summary.

    judge component  = 0.5 × rubric (mean 1–10 score, scaled to 0–1)
                     + 0.5 × pairwise win rate (win 1, tie or inconsistent 0.5, loss 0)
    quality          = mean of citation validity, citation density, source coverage
                       and grounding rate (each 0–1; grounding left out if unchecked)
    overall          = 100 × (0.6 × judge component + 0.4 × quality)

Without a judge (one report, or the judge unavailable), overall = 100 × quality,
and the summary says so. Failed runs score 0 and rank last. Efficiency (latency,
calls, tokens, cost) is reported next to the score, never inside it. Ties on the
score are broken by fewer tokens.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from statistics import mean
from typing import Any

from app.evaluation.judge import PairResult
from app.evaluation.metrics import RunEvidence, quality_score
from app.evaluation.schemas import DIMENSIONS

JUDGE_WEIGHT = 0.6
QUALITY_WEIGHT = 0.4


@dataclass
class RunScore:
    run_id: uuid.UUID
    architecture: str
    metrics: dict[str, Any]
    judge: dict[str, Any]
    overall: float
    rank: int
    rationale: str


def judge_component(
    run_id: uuid.UUID, pairs: list[PairResult], names: dict[uuid.UUID, str]
) -> dict[str, Any]:
    mine = [p for p in pairs if run_id in (p.first, p.second)]
    if not mine:
        return {}
    rubric_scores = [s for p in mine for s in p.scores[run_id]]
    rubric = {d: round(mean(s[d] for s in rubric_scores), 2) for d in DIMENSIONS}
    rubric_mean = mean(rubric.values())
    pairings = []
    points = 0.0
    for p in mine:
        opponent = p.second if p.first == run_id else p.first
        result = "tie" if p.winner is None else ("win" if p.winner == run_id else "loss")
        points += {"win": 1.0, "tie": 0.5, "loss": 0.0}[result]
        pairings.append(
            {
                "opponent": names[opponent],
                "result": result,
                "consistent": p.consistent,
                "reasoning": p.reasoning,
            }
        )
    win_rate = points / len(mine)
    component = 0.5 * (rubric_mean - 1) / 9 + 0.5 * win_rate
    return {
        "rubric": rubric,
        "rubric_mean": round(rubric_mean, 2),
        "win_rate": round(win_rate, 3),
        "component": round(component, 3),
        "pairings": pairings,
    }


def _rationale(e: RunEvidence, m: dict[str, Any], j: dict[str, Any]) -> str:
    if not e.has_report:
        return f"Run {e.status}" + (f" ({e.error_code})" if e.error_code else "") + "; no report to evaluate."
    parts = []
    if j:
        wins = sum(p["result"] == "win" for p in j["pairings"])
        ties = sum(p["result"] == "tie" for p in j["pairings"])
        biased = sum(not p["consistent"] for p in j["pairings"])
        parts.append(
            f"Judge: won {wins} of {len(j['pairings'])} pairings"
            + (f", {ties} tied" if ties else "")
            + (f" ({biased} tied because the two orders disagreed)" if biased else "")
            + f"; rubric mean {j['rubric_mean']}/10."
        )
    parts.append(
        f"Cited {m['distinct_sources_cited']} sources from {m['distinct_domains_cited']} domains; "
        f"{m['citation_validity']:.0%} of citations valid; {m['citation_density']:.0%} of paragraphs cited."
    )
    if m.get("grounding_rate") is not None:
        parts.append(
            f"Grounding: {m['supported']} supported, {m['partial']} partial, {m['unsupported']} unsupported "
            f"of {m['claims_checked']} sampled claims."
        )
    return " ".join(parts)


def score_runs(
    evidence: list[RunEvidence],
    metrics: dict[uuid.UUID, dict[str, Any]],
    pairs: list[PairResult],
) -> list[RunScore]:
    names = {e.run_id: e.architecture for e in evidence}
    use_judge = bool(pairs)
    scored = []
    for e in evidence:
        m = metrics[e.run_id]
        j = judge_component(e.run_id, pairs, names) if e.has_report else {}
        if not e.has_report:
            overall = 0.0
        elif use_judge and j:
            overall = 100 * (JUDGE_WEIGHT * j["component"] + QUALITY_WEIGHT * quality_score(m))
        else:
            overall = 100 * quality_score(m)
        m["quality"] = round(quality_score(m), 3) if e.has_report else 0.0
        scored.append(RunScore(e.run_id, e.architecture, m, j, round(overall, 1), 0, _rationale(e, m, j)))
    scored.sort(key=lambda s: (s.metrics.get("status") != "done", -s.overall, s.metrics.get("tokens", 0)))
    for i, s in enumerate(scored, start=1):
        s.rank = i
    return scored


def summarize(
    scores: list[RunScore], *, judge_model: str, pairs: list[PairResult], judge_note: str = ""
) -> str:
    done = [s for s in scores if s.metrics.get("status") == "done"]
    if not done:
        return "No run produced a report, so there is no winner."
    ranking = ", then ".join(f"{s.architecture} ({s.overall})" for s in done)
    lines = [f"{done[0].architecture} ranked first: {ranking}."]
    failed = [s for s in scores if s.metrics.get("status") != "done"]
    if failed:
        lines.append(
            "Without a report: "
            + ", ".join(f"{s.architecture} ({s.metrics.get('status')})" for s in failed)
            + "."
        )
    if pairs:
        consistent = sum(p.consistent for p in pairs)
        lines.append(
            f"Judge {judge_model} compared {len(pairs)} pair(s) in both orders; {consistent} of {len(pairs)} "
            "verdicts agreed across orders (disagreements count as ties)."
        )
    elif judge_note:
        lines.append(f"Scored on measured metrics only: {judge_note}.")
    if len(done) > 1:
        cheapest = min(done, key=lambda s: s.metrics.get("tokens") or 0)
        fastest = min(done, key=lambda s: s.metrics.get("latency_seconds") or float("inf"))
        best = done[0]
        lines.append(
            f"Efficiency: {fastest.architecture} was fastest ({fastest.metrics.get('latency_seconds')} s); "
            f"{cheapest.architecture} used the fewest tokens ({cheapest.metrics.get('tokens')})."
        )
        if best is not cheapest and cheapest.metrics.get("tokens"):
            ratio = (best.metrics.get("tokens") or 0) / cheapest.metrics["tokens"]
            if ratio >= 1.1:  # below that the difference is noise
                lines.append(f"The winner used {ratio:.1f}× the tokens of {cheapest.architecture}.")
            else:
                lines.append(f"The winner cost about the same in tokens as {cheapest.architecture}.")
    return " ".join(lines)
