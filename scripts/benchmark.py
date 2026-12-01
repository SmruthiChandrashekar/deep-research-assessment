"""Benchmark the three architectures through the public API.

For each query: POST /research/compare, wait for the stored evaluation, collect
scores. Then write per-architecture medians to ``docs/EVALUATION.md`` (between the
benchmark markers) and the raw results to ``docs/benchmark_results.json``.

Only measured numbers are written. With real providers each comparison makes
roughly 40–60 model calls, so on free tiers run a few queries at a time:

    uv run python scripts/benchmark.py --limit 2                 # first two queries
    uv run python scripts/benchmark.py --only 3,4 --append       # add more later
    uv run python scripts/benchmark.py --dry-run                 # list the queries
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "docs" / "benchmark_results.json"
DOC = ROOT / "docs" / "EVALUATION.md"
START, END = "<!-- benchmark:start -->", "<!-- benchmark:end -->"
POLL_SECONDS = 7  # not a multiple of uvicorn's 5 s keep-alive, which races with reused connections

# Two per category: factual, comparative, recent, technical deep dive, contested.
QUERIES: list[tuple[str, str]] = [
    ("factual", "How do heat pumps perform in cold climates?"),
    ("factual", "What causes the northern lights and where can they be seen?"),
    ("comparative", "Compare lithium iron phosphate and NMC batteries for electric cars."),
    ("comparative", "PostgreSQL vs MongoDB for a startup's first product: what are the tradeoffs?"),
    ("recent", "What are the main provisions of the EU AI Act and when do they apply?"),
    ("recent", "What is the current state of solid-state battery commercialisation?"),
    ("technical", "How does retrieval-augmented generation reduce hallucinations, and where does it fail?"),
    ("technical", "How does the Raft consensus algorithm handle leader failure?"),
    ("contested", "Is nuclear power cheaper than solar over a 30-year horizon?"),
    ("contested", "Does remote work reduce productivity?"),
]


def run_comparison(http: httpx.Client, query: str, timeout: float) -> dict[str, Any]:
    response = http.post("/research/compare", json={"query": query})
    response.raise_for_status()
    comparison_id = response.json()["comparison_id"]
    print(f"    comparison {comparison_id}", flush=True)
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        time.sleep(POLL_SECONDS)
        try:
            body = http.get(f"/research/compare/{comparison_id}").json()
        except httpx.TransportError:
            continue  # e.g. a keep-alive connection the server just closed; poll again
        if body["status"] in ("done", "failed"):
            body["wall_seconds"] = round(time.monotonic() - started, 1)
            return body
    raise TimeoutError(f"comparison {comparison_id} did not finish within {timeout:.0f} s")


def _median(values: list[float]) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 2) if values else None


def aggregate(results: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    rows: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        for e in result["comparison"]["evaluations"]:
            rows.setdefault(e["architecture"], []).append(e)
    table = {}
    for arch, evals in sorted(rows.items()):
        done = [e for e in evals if e["metrics"].get("status") == "done"]
        rubric = [e["judge_scores"].get("rubric", {}) for e in done if e["judge_scores"]]
        table[arch] = {
            "comparisons": len(evals),
            "wins": sum(e["rank"] == 1 and e["metrics"].get("status") == "done" for e in evals),
            "failed": len(evals) - len(done),
            "overall": _median([e["overall_score"] for e in done]),
            "quality": _median([e["metrics"].get("quality") for e in done]),
            "grounding": _median([e["metrics"].get("grounding_rate") for e in done]),
            "sources": _median([e["metrics"].get("distinct_sources_cited") for e in done]),
            **{
                dim: _median([r.get(dim) for r in rubric])
                for dim in ("comprehensiveness", "depth", "relevance", "clarity")
            },
            "judge_grounding": _median([r.get("grounding") for r in rubric]),
            "latency_p50": _median([e["metrics"].get("latency_seconds") for e in done]),
            "tokens": _median([e["metrics"].get("tokens") for e in done]),
            "llm_calls": _median([e["metrics"].get("llm_calls") for e in done]),
            "cost_usd": round(sum(e["metrics"].get("cost_usd") or 0 for e in evals), 4),
        }
    return table


def markdown(results: list[dict[str, Any]], table: dict[str, dict[str, Any]]) -> str:
    def cell(v: Any) -> str:
        return "—" if v is None else str(v)

    n = len(results)
    judge = next((e["judge_model"] for r in results for e in r["comparison"]["evaluations"]), "?")
    # Each pair appears in both runs' pairings, so count it once.
    pairings = [
        p
        for r in results
        for e in r["comparison"]["evaluations"]
        for p in e["judge_scores"].get("pairings", [])
    ]
    consistent, total_pairs = sum(p["consistent"] for p in pairings) // 2, len(pairings) // 2
    lines = [
        f"_Measured {datetime.now(UTC):%Y-%m-%d} over {n} quer{'y' if n == 1 else 'ies'}; judge `{judge}`, "
        f"prompt `judge-v1`. Medians per architecture; win = ranked first. Raw data: "
        "[benchmark_results.json](benchmark_results.json)._",
        "",
        "| Architecture | Wins | Overall | Quality | Grounding | Sources cited | Comprehensive | Depth | "
        "Judge grounding | Relevance | Clarity | Latency p50 (s) | Tokens | Model calls | Failed |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for arch, r in table.items():
        lines.append(
            f"| {arch} | {r['wins']}/{r['comparisons']} | {cell(r['overall'])} | {cell(r['quality'])} | "
            f"{cell(r['grounding'])} | {cell(r['sources'])} | {cell(r['comprehensiveness'])} | {cell(r['depth'])} | "
            f"{cell(r['judge_grounding'])} | {cell(r['relevance'])} | {cell(r['clarity'])} | "
            f"{cell(r['latency_p50'])} | {cell(r['tokens'])} | {cell(r['llm_calls'])} | {r['failed']} |"
        )
    lines += ["", "| # | Category | Query | Winner | Summary |", "|---|---|---|---|---|"]
    for i, r in enumerate(results, start=1):
        evals = r["comparison"]["evaluations"]
        winner = next(
            (e["architecture"] for e in evals if e["rank"] == 1 and e["metrics"].get("status") == "done"),
            "none",
        )
        summary = (r["comparison"].get("summary") or "").replace("|", "/")
        lines.append(f"| {i} | {r['category']} | {r['query']} | {winner} | {summary} |")
    if total_pairs:
        lines += [
            "",
            f"_Position-bias check: {consistent} of {total_pairs} pairwise verdicts agreed when the reports "
            "were swapped; the rest counted as ties._",
        ]
    return "\n".join(lines)


def write_doc(text: str) -> None:
    doc = DOC.read_text(encoding="utf-8")
    if START not in doc or END not in doc:
        raise SystemExit(f"{DOC} has no {START} / {END} markers")
    before, rest = doc.split(START, 1)
    _, after = rest.split(END, 1)
    DOC.write_text(f"{before}{START}\n{text}\n{END}{after}", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--api-key", default=None, help="sent as X-API-Key when API keys are enabled")
    parser.add_argument("--limit", type=int, default=len(QUERIES), help="run the first N queries")
    parser.add_argument("--only", default="", help="comma-separated 1-based query numbers")
    parser.add_argument(
        "--append", action="store_true", help="add to the existing results instead of replacing"
    )
    parser.add_argument("--timeout", type=float, default=1800, help="seconds to wait per comparison")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    chosen = [int(n) for n in args.only.split(",") if n.strip()] or list(range(1, args.limit + 1))
    selected = [(i, *QUERIES[i - 1]) for i in chosen if 1 <= i <= len(QUERIES)]
    if args.dry_run:
        for i, category, query in selected:
            print(f"{i:>2}. [{category}] {query}")
        return 0

    results = json.loads(RESULTS.read_text(encoding="utf-8")) if args.append and RESULTS.exists() else []
    headers = {"X-API-Key": args.api_key} if args.api_key else {}
    with httpx.Client(base_url=args.base_url, headers=headers, timeout=30) as http:
        for i, category, query in selected:
            print(f"[{i}] {query}", flush=True)
            comparison = run_comparison(http, query, args.timeout)
            ranking = ", ".join(
                f"{e['architecture']} {e['overall_score']}" for e in comparison["evaluations"]
            )
            print(f"    {comparison['status']} in {comparison['wall_seconds']} s: {ranking}", flush=True)
            results = [r for r in results if r["query"] != query]
            results.append({"number": i, "category": category, "query": query, "comparison": comparison})
            RESULTS.write_text(json.dumps(results, indent=2), encoding="utf-8")  # keep progress

    results.sort(key=lambda r: r["number"])
    write_doc(markdown(results, aggregate(results)))
    print(f"wrote {DOC.relative_to(ROOT)} and {RESULTS.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
