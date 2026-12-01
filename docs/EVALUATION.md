# Evaluation: how the three architectures are compared

`POST /research/compare` runs one query on every architecture. When the last run
ends, an `evaluate_comparison` job scores each run, stores one `evaluations` row
per run (metrics, judge scores, judge model, prompt version, rationale, score,
rank) and sets the comparison's winner and summary. `GET /research/compare/{id}`
returns all of it. Code: [app/evaluation/](../app/evaluation/).

## Method

Two layers, because neither is trustworthy alone: measured metrics can't tell
whether a report is insightful, and an LLM judge can be fooled by length,
confidence or position.

### 1. Measured metrics (from what the run stored)

| Metric | How | Why |
|---|---|---|
| Citation validity | Share of `[n]` markers that pointed to a source the run retrieved (invented ones were already removed by the output guardrail and counted) | Catches fabricated citations |
| Citation density | Share of report paragraphs with at least one citation | Uncited paragraphs are unsupported claims |
| Source coverage | Distinct sources cited, full credit at 5; distinct domains reported too | Breadth of evidence |
| Grounding rate | Up to 8 cited sentences, sampled with a seed from the run id, each labelled *supported / partial / unsupported* against the cited sources' stored text (the same text the agent's notes model read), one judge call per run | Checks that citations actually back the claim, not just that they exist |
| Efficiency | Wall-clock latency, model calls, tokens, estimated cost | Reported separately, never folded into quality |

`quality` = mean of validity, density, coverage and grounding (grounding is left
out, not counted as zero, if it couldn't be checked).

### 2. Pairwise LLM judge

Every pair of reports is judged on a 1–10 rubric (*comprehensiveness, depth,
grounding, relevance, clarity*) and a preferred report (A, B or tie), with short
reasoning. Bias controls:

- **Different model family.** The judge must not share a family with the models
  that wrote the reports; the router refuses to start otherwise (Groq gpt-oss
  writes, Gemini judges).
- **Both orders.** Each pair is judged twice with positions swapped. If the two
  verdicts disagree, the pair is a **tie** and flagged as position bias.
- **Blind.** Reports are labelled A and B; architecture names never reach the judge.
- **Deterministic settings.** Temperature 0, strict output schemas (unknown fields
  trigger a repair retry), versioned prompt (`judge-v1`, stored per evaluation).

### Score

```
judge component = 0.5 × rubric mean (1–10 scaled to 0–1) + 0.5 × pairwise win rate
                  (win 1, tie or position-biased 0.5, loss 0)
overall         = 100 × (0.6 × judge component + 0.4 × quality)
```

Failed runs score 0 and rank last. If only one run produced a report, or the
judge is unavailable, `overall = 100 × quality` and the summary says so: the
comparison still completes. Ties on the score go to the run that used fewer tokens.

### Limits of this method

- One judge model; a panel of two families would reduce single-model bias further.
- Grounding checks a sample of eight claims per run against stored page text
  (up to the notes model's window), not every sentence against the full page.
- Rubric scores from an LLM are noisy; differences of under about 5 points
  between runs on one query shouldn't be read as meaningful. Medians over
  several queries are more reliable.
- Free-tier rate limits shape latency; the latency column measures this
  deployment, not the architectures in the abstract.

## Benchmark

`scripts/benchmark.py` runs ten queries, two per category (factual, comparative,
recent events, technical deep dive, contested), through `/research/compare` and
writes the table below. Only measured numbers appear here.

```powershell
uv run python scripts/benchmark.py --dry-run          # list the queries
uv run python scripts/benchmark.py --limit 2          # run the first two
uv run python scripts/benchmark.py --only 3,4 --append
```

<!-- benchmark:start -->
_Measured 2026-12-01 over 1 query; judge `gemini-3.5-flash`, prompt `judge-v1`. Medians per architecture; win = ranked first. Raw data: [benchmark_results.json](benchmark_results.json)._

| Architecture | Wins | Overall | Quality | Grounding | Sources cited | Comprehensive | Depth | Judge grounding | Relevance | Clarity | Latency p50 (s) | Tokens | Model calls | Failed |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| critique | 1/1 | 90.0 | 0.8 | 0.69 | 4 | 9 | 9 | 9.5 | 10 | 9.5 | 174.7 | 17745 | 10 | 0 |
| plan_parallel | 0/1 | — | — | — | — | — | — | — | — | — | — | — | — | 1 |
| react | 0/1 | 51.3 | 0.72 | 0.75 | 2 | 6.5 | 5.5 | 8 | 10 | 8.5 | 134.9 | 17451 | 11 | 0 |

| # | Category | Query | Winner | Summary |
|---|---|---|---|---|
| 1 | factual | How do heat pumps perform in cold climates? | critique | critique ranked first: critique (90.0), then react (51.3). Without a report: plan_parallel (failed). Judge gemini-3.5-flash compared 1 pair(s) in both orders; 1 of 1 verdicts agreed across orders (disagreements count as ties). Efficiency: react was fastest (134.9 s); react used the fewest tokens (17451). The winner used 1.0× the tokens of react. |

_Position-bias check: 1 of 1 pairwise verdicts agreed when the reports were swapped; the rest counted as ties._
<!-- benchmark:end -->

## What the measured comparison shows

So far one query has been measured end to end on real providers (Groq gpt-oss
writers, Gemini judge, Tavily search). It's one data point, not a benchmark; the
full ten-query run needs more free-tier quota than one day allows (each
comparison is roughly 75,000 tokens).

- **critique beat react clearly and consistently.** The judge preferred
  critique's report in *both* orders (no position bias on this pair), with a
  rubric mean of 9.4 vs 7.7; the gap was mostly depth (9 vs 5.5) and
  comprehensiveness (9 vs 6.5). That's the expected effect of a critic that asks
  for follow-up research before the final draft.
- **The measured layer agrees on breadth but adds nuance on grounding.**
  critique cited 4 sources from 4 domains against react's 2; both had 100% valid
  citations. But the grounding check found 2 of critique's 8 sampled claims
  *unsupported* by their cited excerpts, while react had none unsupported (3
  supported, 3 partial). The richer report took more liberties with its sources.
  The judge's "grounding" score (9.5 vs 8) missed this, which is the reason the
  measured layer exists.
- **Cost was a wash; time was not.** Both used about 17,500 tokens and 10–11
  model calls; react finished in 135 s, critique in 175 s.
- **plan_parallel failed on this run, from a routing bug now fixed.** After 38 of
  its 40 model calls, economy mode routed agent and notes calls to the fast model
  with no fallback, and that model's daily quota was spent. Economy routes now
  keep their fallbacks. Earlier single-architecture runs of plan_parallel
  (Phase 7) produced the broadest reports, 16 distinct sources with 38 valid
  citations, at about 2.5× react's tokens.

### Found by running comparisons on real providers

Each of these failed a real comparison first, then was fixed and covered by a test:

1. **Parallel runs starved each other.** With all three architectures running at
   once against one 8,000-tokens-per-minute model, every run hit the 600 s
   deadline. Comparisons now run their architectures one at a time
   (`COMPARISON_SEQUENTIAL=true`), which also makes latencies comparable.
2. **A daily quota looked like a transient error.** A Groq "tokens per day" 429
   was retried, then failed the run, although the provider's other model still
   had quota. Daily-quota errors now skip to the next target at once, circuit
   breakers are per model, and each chain tries the same provider's other model
   before other providers.
3. **Economy mode dropped fallbacks** (above).
4. **The benchmark's poll loop raced uvicorn's keep-alive** (both 5 s); it now
   polls at 7 s and retries a dropped connection.

