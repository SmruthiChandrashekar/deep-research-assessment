# One request, start to finish

This follows a single research question through the whole system and names every
file it passes through. The example uses architecture **B (`plan_parallel`)**,
because it touches the most components; the other two differ only inside the
graph (step 6).

> **Example question:** "How do heat pumps perform in cold climates?"
> **Architecture:** `plan_parallel` · **Providers:** Groq (writers), Gemini (judge), Tavily (search)

JSON shown below is illustrative: shapes and field names are real, values are
shortened.

---

## The whole journey on one page

```mermaid
sequenceDiagram
    autonumber
    actor U as You (Postman / curl)
    participant MW as Gateway middleware
    participant API as research.py routes
    participant SVC as services/research.py
    participant DB as PostgreSQL
    participant WK as worker.py
    participant OR as orchestrator.py
    participant G as plan_parallel graph
    participant AI as AI gateway (llm/)
    participant T as Tools (tools/)

    U->>MW: POST /research/query
    MW->>API: request ID, body size, API key, rate limit
    API->>API: validate (QueryIn), input guardrails
    API->>SVC: submit(...)
    SVC->>DB: INSERT query, run(queued), job, guardrail flags
    API-->>U: 202 {run_id, links}
    loop every 1.5 s
        WK->>DB: claim job (FOR UPDATE SKIP LOCKED)
    end
    WK->>OR: execute(run_id)
    OR->>DB: run → planning
    OR->>G: architecture.run(ctx)
    G->>AI: plan (planner role, structured Plan)
    G->>T: Send × N workers: search, read, notes
    T->>AI: notes (notes role)
    G->>AI: worker answers, gap check
    G->>AI: synthesize (synthesizer role)
    G-->>OR: ResearchReport
    OR->>OR: output guardrails, citation validation
    OR->>DB: save report, mark cited sources, run → done
    WK->>DB: job → done
    U->>API: GET /status, /result, /trace
    API-->>U: status, report with citations, step tree
```

---

## Step 1: You submit the question

```bash
curl -s -X POST localhost:8000/research/query \
  -H 'Content-Type: application/json' \
  -d '{"query": "How do heat pumps perform in cold climates?", "architecture": "plan_parallel"}'
```

### 1a. Through the gateway middleware

Every request passes five middleware layers, outermost first (installed by
`app/gateway/__init__.py`). The OpenTelemetry server span (`app/core/telemetry.py`)
wraps all of them, so even a rejected request is traced:

```mermaid
flowchart LR
    R["HTTP request"] --> M0["metrics.py<br/>latency by route template"]
    M0 --> M1["request_id.py<br/>X-Request-ID, access log,<br/>500s as problem+json"]
    M1 --> M2["body_limit.py<br/>413 if over 16 KB"]
    M2 --> M3["auth.py<br/>401 if API_KEYS set<br/>and key missing"]
    M3 --> M4["rate_limit.py<br/>429 + Retry-After<br/>(5 submits/min)"]
    M4 --> APP["FastAPI routes"]
```

| File | What happens |
|------|--------------|
| `app/gateway/metrics.py` | Times the request into `http_server_request_duration_seconds`, labelled by route template (never the raw path) |
| `app/gateway/request_id.py` | Reads or creates `X-Request-ID`, stores it in a context variable (`app/core/context.py`) so every log line and error body carries it |
| `app/gateway/body_limit.py` | Rejects bodies over `MAX_BODY_BYTES` before parsing |
| `app/gateway/auth.py` | If `API_KEYS` is set, checks `X-API-Key` in constant time |
| `app/gateway/rate_limit.py` | Token bucket per client; submit routes have a stricter bucket |
| `app/gateway/_asgi.py` | Shared helpers: read a header, send a problem response |

### 1b. The route validates and checks the input

`app/api/research.py` → `submit_query()`:

1. **Body validation** with `QueryIn` (`app/schemas/research.py`): query 5–2000
   characters, optional architecture and budget. Bad bodies become 422 via
   `app/api/errors.py`.
2. **Architecture check** against `app/agents/registry.py`. Unknown name → 422.
3. **Input guardrails** (`app/guardrails/input.py`, run by the pipeline in
   `app/guardrails/base.py`): `query_hygiene` blocks empty or junk queries;
   `prompt_injection_heuristic` flags (but allows) injection-looking text.
4. **Trace context** from `app/api/deps.py` → `current_trace()`: the request
   span's W3C `traceparent`, stored on the job so the worker can continue the
   same trace.

### 1c. One transaction writes three rows

`app/services/research.py` → `submit()` calls the repositories:

| Repository call | Row written |
|-----------------|-------------|
| `repositories/runs.py` → `create_query` | `research_queries` |
| `repositories/runs.py` → `create_run` | `research_runs` with `status=queued`, budget, idempotency key |
| `repositories/guardrail_events.py` → `record` | `guardrail_events` (only flags, if any) |
| `repositories/jobs.py` → `enqueue` | `jobs` with `type=run_research`, `payload={"run_id": …}` |

All four go in one transaction, so a run never exists without its job.

### 1d. The answer comes back at once

```json
HTTP/1.1 202 Accepted
Location: /research/7c1e.../status
X-Request-ID: 0f3a...

{
  "run_id": "7c1e...",
  "status": "queued",
  "architecture": "plan_parallel",
  "links": {"status": "/research/7c1e.../status", "result": "...", "trace": "...", "cancel": "..."}
}
```

Typical latency: about 50 ms. No research has happened yet.

---

## Step 2: The worker claims the job

`app/worker/main.py` started the worker: it checked provider keys
(`app/core/config.py`), waited for the database, built the research runtime
(`app/runtime.py`) and called `Worker.run_forever()` in `app/worker/worker.py`.

```mermaid
flowchart TB
    loop["run_forever: wait for a free slot<br/>(WORKER_CONCURRENCY)"] --> claim["queue.claim()<br/>UPDATE jobs … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)"]
    claim -- "nothing ready" --> sleep["sleep WORKER_POLL_SECONDS"] --> loop
    claim -- "job" --> proc["process(job)<br/>start heartbeat every 10 s"]
    proc --> handler["_run_research → RunOrchestrator.execute(run_id)"]
    handler -- ok --> done["queue.complete()"]
    handler -- "infrastructure error" --> retry["queue.retry_or_fail()<br/>backoff 10 s, 20 s, 40 s"]
    reaper["reap_once() every 30 s:<br/>stale heartbeat → requeue"] -.-> claim
```

`SKIP LOCKED` means two workers never take the same job: a row locked by one is
skipped by the other.

`process()` opens a `job.run_research` span of kind CONSUMER from the job's
`traceparent`, so everything the worker does joins the trace the API started.
The time the job waited in the queue goes to `research_queue_wait_seconds`.

---

## Step 3: The orchestrator starts the run

`app/orchestrator/orchestrator.py` → `RunOrchestrator.execute()`:

1. `_start()` locks the run and moves it `queued → planning` through
   `repositories/runs.py` → `transition()`, which enforces the state machine in
   `app/domain/run_state.py`. If a previous worker died mid-run, it first moves
   the run back to `queued` (attempt + 1).
2. `RunRecorder.open()` (`app/agents/recorder.py`) prepares step recording,
   continuing step numbers after any earlier attempt.
3. `runtime.for_run()` (`app/runtime.py`) gives this run its own model gateway
   (`app/llm/gateway.py` → `RunModelGateway`) and tools (`app/tools/research_tools.py`
   → `RunTools`), both bound to this run's budget and recorder.
4. A `RunContext` (`app/agents/base.py`) bundles query, budget tracker, gateway,
   tools, recorder, phase callback, plan saver and options.
5. `_run_graph()` runs `architecture.run(ctx)` with the run's deadline
   (`asyncio.wait_for`) while `_watch_for_cancel()` polls for cancellation.

Everything the graph does is wrapped in a step called `research.run`, under the
job span. After the graph, the output checks run as a `guardrail.output` step
beside it. When the run ends, the orchestrator records `research_runs_total` and
`research_run_duration_seconds`, and puts `research.status` (and
`research.error_code` on failure) on the job span.

---

## Step 4: The plan node

`app/agents/plan_parallel.py` → `plan` node:

```mermaid
flowchart LR
    node["plan node"] --> st["ctx.llm.structured(PLANNER, prompt, Plan)"]
    st --> route["routing.py: planner → strong model<br/>models.py: groq openai/gpt-oss-120b"]
    route --> chain["gateway.py: json_schema output,<br/>token wait, retries, fallback"]
    chain --> cb["callbacks.py: llm.chat step,<br/>tokens and cost, breaker"]
    cb --> plan["Plan: 2–5 sub-questions"]
    plan --> save["ctx.save_plan → research_plans v1"]
```

Files: `app/agents/prompts.py` (`PLANNER_SYSTEM`), `app/llm/gateway.py`,
`app/llm/models.py`, `app/llm/routing.py`, `app/llm/token_limiter.py`,
`app/llm/errors.py`, `app/llm/callbacks.py`, `app/llm/schemas.py` (strict schema),
`app/db/repositories/plans.py`.

Example plan stored as version 1:

```json
{"subquestions": [
  {"question": "How does heat pump efficiency (COP) change at low temperatures?", "search_queries": ["heat pump COP minus 15 C"]},
  {"question": "Which heat pump types suit very cold climates?", "search_queries": ["cold climate air source vs ground source"]},
  {"question": "What design choices keep heat pumps effective in winter?", "search_queries": ["heat pump defrost backup heat sizing"]}
]}
```

---

## Step 5: Parallel workers gather evidence

The graph sends one `worker` per sub-question with LangGraph's `Send`; they run
at the same time, capped by `WORKER_FANOUT`.

```mermaid
flowchart TB
    P["plan"] -->|Send| W0["worker[0]"]
    P -->|Send| W1["worker[1]"]
    P -->|Send| W2["worker[2]"]
    subgraph inside["inside each worker (common.gather_for)"]
        S["RunTools.search(query)"] --> R["RunTools.read(source)<br/>until 2 sources gave evidence"]
        R --> N["notes: claim + verbatim quote"]
        N --> F["SubFinding via worker model"]
    end
    W0 & W1 & W2 --> GC["gap_check"]
```

**A search** (`app/tools/research_tools.py` → `search()`):

1. Reserve a search in the budget (`BudgetTracker.reserve_search`).
2. `app/tools/search.py` → `SearchService.search()`: cache, then Tavily, then
   DuckDuckGo, each with a circuit breaker.
3. Each result stored once per run by `repositories/sources.py` → `upsert()`,
   deduplicated by `app/domain/urls.py` → `normalize_url()`, and numbered [1], [2], …
4. Recorded as a `tool.web_search` step.

**A read** (`read()`):

1. `app/tools/fetch.py` → `Fetcher.fetch()`: SSRF guard (public addresses only,
   redirects re-checked), size and time caps, trafilatura extraction. Failures
   (404, login walls) become a failed `tool.fetch` step and the next result is tried.
2. Pages under 300 characters are skipped (`tool.skip_thin_page`).
3. `app/tools/notes.py` → `extract_notes()`: page text fenced by
   `app/guardrails/runtime.py` → `fence_source()`, sent to the notes model;
   notes whose quote is not in the page are dropped (`guardrail.quote_check`).

Example note:

```json
{"source_number": 4, "claim": "Modern cold-climate units keep a COP above 2 at -15 °C.",
 "quote": "maintained a coefficient of performance above 2 at -15°C"}
```

**gap_check** asks the planner whether the findings cover the question; if not,
it adds up to two sub-questions (plan version 2) and sends one more round.

---

## Step 6: The report is written

`app/agents/common.py` → `synthesize()`:

1. Builds the evidence block: every note grouped by source number.
2. Calls the synthesizer role for a `ReportDraft` (title, summary, ≥ 2 sections
   citing `[n]`, key findings, limitations, open questions), under the budget's
   **grace**, so a run that used up its budget still gets a report.
3. Adds the run's limitations (budget stops, failed sub-questions).

> **How A and C differ here.** A (`app/agents/react.py`) gets its evidence from a
> loop where the model chooses `web_search`, `read_source` or `finish` each turn.
> `finish` runs in the tools node, where `finish_without_evidence` refuses it
> until enough sources gave evidence; the prompt is kept small by
> `compact_history()`.
> C (`app/agents/critique.py`) drafts first, has a critic score it, researches the
> critic's follow-up queries, and revises up to three times. All three use the
> same tools and the same `synthesize()`.

---

## Step 7: The orchestrator checks and saves

`RunOrchestrator._finish()`:

```mermaid
flowchart LR
    rep["ResearchReport"] --> og["guardrails/output.py<br/>report_schema,<br/>secret_redaction"]
    og --> cv["agents/citations.py<br/>remove [n] not in this run's sources,<br/>rebuild citation list, count stats"]
    cv --> save["repositories/reports.py: save<br/>repositories/sources.py: mark_cited<br/>repositories/runs.py: usage, transition → done"]
    save --> cmp{"part of a comparison?"}
    cmp -- yes --> ev["services/comparisons.py: advance()<br/>queue the next run, or<br/>evaluate_comparison after the last"]
```

`secret_redaction` (`app/guardrails/secrets.py`) masks anything shaped like an
API key or private key that a page or a model copied into the report; the same
patterns mask secrets in every log line.

If anything went wrong earlier, `_fail()` sets `failed` with a code instead:
`deadline_exceeded`, `provider_unavailable`, `all_workers_failed`,
`guardrail_blocked`, or `internal_error`. Steps recorded so far are kept.

---

## Step 8: You read the results

```bash
curl -s localhost:8000/research/7c1e.../status
curl -s localhost:8000/research/7c1e.../result
curl -s localhost:8000/research/7c1e.../trace
```

| Endpoint | Route function | Service / repositories |
|----------|----------------|------------------------|
| `/status` | `get_status` | `services/research.py` → `progress()` counts steps, searches, model calls |
| `/result` | `get_result` | `services/research.py` → `result()`; 202 while running, 409 if failed |
| `/trace` | `get_trace` | `services/research.py` → `trace()`; `repositories/steps.py` → `build_tree()` |

Example `/status` while running:

```json
{"status": "running", "phase": "researching", "attempt": 0,
 "progress": {"steps_completed": 23, "searches": 4, "llm_calls": 9}}
```

Example `/result` (shortened):

```json
{"status": "done", "architecture": "plan_parallel",
 "report": {"title": "Heat pumps in cold climates",
            "sections": [{"heading": "Efficiency at low temperatures",
                          "content": "Cold-climate models keep a COP above 2 at -15 °C [4][7]. …"}],
            "citations": [{"number": 4, "url": "https://…"}, {"number": 7, "url": "https://…"}]},
 "citation_stats": {"valid": 11, "invalid": 0, "uncited_paragraphs": 0, "distinct_sources_cited": 6},
 "usage": {"llm_calls": 18, "searches": 5, "tokens_in": 21500, "tokens_out": 3900}}
```

Example `/trace` step tree (shortened):

```text
research.run
├─ agent.plan
│  └─ llm.chat (openai/gpt-oss-120b)
├─ agent.worker[0]
│  ├─ tool.web_search
│  ├─ tool.fetch
│  ├─ llm.chat (openai/gpt-oss-20b)        notes
│  └─ llm.chat (openai/gpt-oss-20b)        sub-answer
├─ agent.worker[1] …                        (ran at the same time)
├─ agent.worker[2] …
├─ agent.gap_check
│  └─ llm.chat
└─ agent.synthesize
   └─ llm.chat (openai/gpt-oss-120b)
guardrail.output                            (report schema, citations)
```

### 8a. The same run in Jaeger and Grafana

Every step above is also an OpenTelemetry span, exported over OTLP/HTTP to
Jaeger (`http://localhost:16686`). In Jaeger the run is one trace with a single
root, across both services:

```text
POST /research/query                 deep-research-api
└─ job.run_research (CONSUMER)       deep-research-worker
   ├─ research.run
   │  ├─ agent.plan → llm.chat → POST api.groq.com (httpx)
   │  ├─ agent.worker[0..n]          (overlapping bars: they ran in parallel)
   │  │  ├─ tool.web_search → POST api.tavily.com
   │  │  └─ llm.chat (notes)         event: token_limiter.wait
   │  └─ agent.synthesize → llm.chat
   └─ guardrail.output
```

Spans carry counts, models, tokens and decisions (`research.input.*`,
`research.output.*`, `gen_ai.*`); prompts and answers appear only with
`TRACE_CAPTURE_CONTENT=true`. The `/trace` response includes the `trace_id` and
a `jaeger_url` that opens this trace.

Across runs, metrics answer "how is the system doing": the API serves
`/metrics` on :8000 and the worker on :9464. With
`docker compose --profile monitoring up -d`, Prometheus (:9090) scrapes both
and evaluates 6 alert rules, and Grafana (:3000) shows the 19-panel dashboard.

---

## Other flows

### Compare all three architectures

```mermaid
sequenceDiagram
    participant U as You
    participant API as research.py
    participant SVC as services/comparisons.py
    participant DB as PostgreSQL
    participant WK as Worker
    participant EV as evaluation/evaluator.py
    U->>API: POST /research/compare
    API->>SVC: create(): 1 query, 1 comparison, 3 runs, a job for the first
    API-->>U: 202 {comparison_id, run_ids}
    loop each architecture, one at a time
        WK->>DB: run it (same path as a single run)
        WK->>SVC: run ended → advance() (row lock): queue the next run
    end
    WK->>SVC: last run ended → advance(): queue evaluate_comparison
    WK->>EV: evaluate_comparison(comparison_id)
    EV->>DB: load reports, cited sources, usage (short transaction)
    EV->>EV: measured metrics, grounding per run, judge per pair (both orders)
    EV->>DB: evaluations rows, winner, summary (row lock)
    U->>API: GET /research/compare/{id}
```

Runs go one at a time (`COMPARISON_SEQUENTIAL=true`, the default) so they don't
share a free tier's per-model token budget and their latencies stay comparable.
A cancelled run is skipped. The evaluation (`app/evaluation/`, method in
[EVALUATION.md](EVALUATION.md)):

| Step | File | What happens |
|------|------|--------------|
| Measured metrics | `app/evaluation/metrics.py` | Citation validity and density, source coverage, efficiency; up to 8 cited sentences sampled, seeded by the run id |
| Grounding | `app/evaluation/judge.py` → `check_grounding()` | One judge call per run labels each sampled claim supported, partial or unsupported against the stored source text |
| Pairwise judge | `app/evaluation/judge.py` → `judge_pair()` | Each pair judged twice, positions swapped, names hidden; disagreement → tie (position bias) |
| Score and store | `app/evaluation/scoring.py`, `evaluator.py` | `overall = 100 × (0.6 × judge + 0.4 × quality)`; rank, winner, summary; one `evaluations` row per run |

The judge model comes from a different family than the writers (Gemini judging
Groq's gpt-oss), and its calls are spans in the comparison's trace. Example
`GET /research/compare/{id}` (shortened, from the measured heat-pump comparison):

```json
{"status": "done", "winner_run_id": "…",
 "evaluations": [
   {"architecture": "critique", "overall_score": 90.0, "rank": 1,
    "judge_model": "gemini-3.5-flash", "judge_prompt_version": "judge-v1"},
   {"architecture": "react", "overall_score": 51.3, "rank": 2}],
 "summary": "critique ranked first: critique (90.0), then react (51.3). …"}
```

### Cancel a running run

`POST /research/{id}/cancel` → `services/research.py` → `cancel()` sets
`cancelled`. The orchestrator's watcher sees it within `CANCEL_POLL_SECONDS` and
cancels the graph task; any later write from the graph fails the state-machine
check, so cancellation always wins.

### A worker crashes mid-run

The job's heartbeat stops. The reaper (`Worker.reap_once`, `queue.reap_stale`)
puts the job back on the queue after 60 s and the run back to `queued`
(attempt + 1). Another worker picks it up; step numbers continue. After the last
attempt the run fails with `worker_lost`.

### A provider has an outage

Retries with backoff on the same model, then the same provider's other model
(gpt-oss 20b ↔ 120b), then the next keyed provider; an open breaker (per
`provider:model`) skips that model for 30 s. A daily-quota 429 is not retried:
it moves straight to the next target. If no provider is left, the run fails
with `provider_unavailable` (see Phase 6 in [PHASES.md](PHASES.md)).

### The budget runs out

Nodes catch `BudgetExceeded`, note a limitation, and move on to synthesis, which
runs under the budget's grace. The run ends `done` with a report that says it was
cut short. Only the deadline cannot be waived.

### The same research through MCP

An MCP client (Claude Desktop, an IDE, another agent) connects to `/mcp`
(streamable HTTP) or launches `python -m app.mcp_server` (stdio).
`app/mcp_server.py` turns each tool call into a REST call made in-process, so
nothing in this walkthrough changes:

```mermaid
sequenceDiagram
    participant C as MCP client
    participant G as Gateway middleware
    participant M as mcp_server.py
    participant R as research.py routes
    C->>G: tools/call start_research {query}
    G->>M: API key and rate limit passed
    M->>M: Host header allowed (DNS-rebinding check)
    M->>R: POST /research/query (httpx ASGI client, no network hop)
    R-->>M: 202 {run_id}
    M-->>C: tool result {run_id, status: queued}
    C->>M: get_research_status / get_research_result
    M->>R: GET /research/{id}/status, /result
    R-->>M: JSON, or problem+json on error
    M-->>C: tool result, or a tool error with the problem's detail
```

Tools: `list_architectures`, `start_research`, `get_research_status`,
`get_research_result`, `cancel_research`, `compare_architectures`,
`get_comparison`. Resources: `research://runs/{run_id}/report` (Markdown) and
`research://runs/{run_id}/trace` (JSON).

### Checking the whole path end to end

`scripts/e2e.sh` (or `scripts/e2e.ps1`) walks a running stack with curl:
health, a guardrail 422, submit, poll, report, trace, compare, metrics and MCP.
`pytest -m e2e` (`tests/e2e/test_live_stack.py`) checks the same against
`E2E_BASE_URL`. CI runs both, plus the Postman collection through newman, on the
real compose stack with fake providers.
