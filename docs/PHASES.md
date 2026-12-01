# The ten phases, explained

How the Agentic Deep Research Platform was built, one phase at a
time: what each phase is for, what it produced, how it works, the decisions made
along the way, and how it was verified.

| Phase | Topic | Status |
|------:|-------|--------|
| 1 | Discovery, clarifying questions, assumptions | Done |
| 2 | System architecture and design | Done |
| 3 | Project foundation (config, Docker, CI) | Done |
| 4 | Data model, migrations, repositories, step recorder | Done |
| 5 | API, gateway layer, orchestrator, queue worker | Done |
| 6 | AI gateway (models) and tool layer | Done |
| 7 | The three agent architectures (LangGraph) | Done (verified on real providers) |
| 8 | Observability and monitoring (OpenTelemetry, Jaeger, metrics) | Done |
| 9 | Evaluation and comparison (LLM judge, benchmark) | Done (benchmark pending quota) |
| 10 | Hardening, docs, Postman, MCP server, submission | Done (screenshot, AI-usage review and full benchmark left) |

Related reading: [WORKFLOW.md](WORKFLOW.md) (one request end to end),
[CODEBASE.md](CODEBASE.md) (every file), [INTERVIEW_SCRIPT.md](INTERVIEW_SCRIPT.md)
(how to present it), [ARCHITECTURE.md](ARCHITECTURE.md) (system design),
[ARCHITECTURES.md](ARCHITECTURES.md) (the three agents), [adr/](adr/README.md).

---

## The big picture

```mermaid
flowchart LR
    U["You: curl / Postman"] --> GW["API gateway layer<br/>request ID, size limit,<br/>API key, rate limit"]
    GW --> API["FastAPI routes"]
    API --> SVC["Research services"]
    SVC -->|"query + run + job<br/>in one transaction"| DB[("PostgreSQL")]
    W["Worker process"] -->|"claim job<br/>SKIP LOCKED"| DB
    W --> ORCH["Run orchestrator<br/>state machine, deadline, cancel"]
    ORCH --> G{"LangGraph graph"}
    G --> A["A: ReAct"]
    G --> B["B: plan + parallel workers"]
    G --> C["C: draft-critique-revise"]
    A & B & C --> AIGW["AI gateway<br/>router, retries, fallback,<br/>breakers, budgets"]
    A & B & C --> T["Tools<br/>search, fetch, notes, MCP"]
    AIGW --> M[("Groq / Gemini / OpenRouter / fake")]
    T --> WEB[("Tavily / DuckDuckGo / web pages")]
    ORCH -->|"steps, sources,<br/>plans, report"| DB
```

Two processes share one database. The **API** never runs research; it validates,
stores and answers. The **worker** claims jobs and runs research. Everything a run
does is written to Postgres as it happens.

---

## Phase 1: Discovery, clarifying questions and assumptions

**Goal.** Show judgment before writing code. The brief grades "the clarifying
questions asked before/while building".

**What was produced**

| File | Content |
|------|---------|
| [REQUIREMENTS.md](REQUIREMENTS.md) | Every requirement from the brief with an ID (R = functional, D = deliverable, C = constraint), plus our own non-functional requirements (N1–N14), each with an acceptance criterion, owning phase and status |
| [ASSUMPTIONS.md](ASSUMPTIONS.md) | 18 ambiguities, each with the assumption made, why, and the impact if wrong |
| [clarifications.md](clarifications.md) | The 8-question email to the hiring team, and a table for their answers |

**How decisions were sorted**

```mermaid
flowchart LR
    A["Unclear point in the brief"] --> B{"Costly to change later?"}
    B -- yes --> D["Ask in the Day-1 email<br/>and build on a stated default"]
    B -- no --> C{"Changes what the<br/>reviewer runs or sees?"}
    C -- yes --> D
    C -- no --> E["Decide and log it<br/>in ASSUMPTIONS.md"]
    D --> E
```

**Examples of assumptions:** durable queue instead of in-process background
tasks (A1); offline fake providers so reviewers need no keys (A2); status values
exactly as the brief names them, with a separate `phase` field (A5); MCP is
optional and built after the graded work (A17).

**Talking point:** "I separated decisions that are cheap to reverse, which I made
and wrote down, from consequential ones, which I asked about on day one while
building on a stated default."

---

## Phase 2: System architecture and design

**Goal.** Lock the design before building, so the code follows a plan a reviewer
can read.

**What was produced**

- [ARCHITECTURE.md](ARCHITECTURE.md): components, request lifecycle, run state
  machine, API gateway layer, AI gateway (router, fallback, breakers), guardrails,
  observability and monitoring design, data model overview, API contract, failure
  modes, scaling path, security, MCP.
- [ARCHITECTURES.md](ARCHITECTURES.md): the three agent designs and why they are
  structurally different.
- Ten architecture decision records in [adr/](adr/README.md).
- Pure-logic contracts with unit tests: run state machine, budget tracker,
  routing policy, circuit breaker, guardrail pipeline, tool registry, report model.

**The run state machine** (enforced in `app/domain/run_state.py`):

```mermaid
stateDiagram-v2
    [*] --> queued: submit
    queued --> planning: worker claims job
    planning --> running: first research phase
    running --> done: report passes output guardrails
    planning --> failed: error
    running --> failed: error or deadline
    queued --> failed: max attempts reached
    planning --> queued: worker lost, retry
    running --> queued: worker lost, retry
    queued --> cancelled: cancel
    planning --> cancelled: cancel
    running --> cancelled: cancel
    done --> [*]
    failed --> [*]
    cancelled --> [*]
```

While `running`, a separate `phase` field shows progress: `researching`,
`replanning`, `critiquing`, `synthesizing`.

**The three architectures differ in who decides the next step**

| | A · ReAct | B · Plan + parallel | C · Draft-critique-revise |
|---|---|---|---|
| Next step decided by | The model, every turn | A plan made up front | A critic judging a whole draft |
| Shape | Loop | Fan-out, fan-in | Refinement loop |
| Parallel work | None | Workers run at once | Follow-up searches per round |

**Key decisions (ADRs):** Postgres job queue (001), OpenTelemetry (002), AI
gateway with router and fallback (003), Tavily search (004), hybrid evaluation
(005), layered guardrails (006), in-process API gateway (007), MCP (008),
LangGraph and LangChain (009), string enums with CHECK constraints (010).

**Talking point:** "The three architectures share tools, router, budgets and the
synthesizer, and differ only in their graph, so the comparison isolates the
architecture rather than the tooling."

---

## Phase 3: Project foundation

**Goal.** A production-shaped skeleton where one command starts everything.

```mermaid
flowchart TB
    subgraph compose["docker compose up"]
        db[("db<br/>postgres:16<br/>host port 5433")]
        migrate["migrate<br/>alembic upgrade head<br/>(runs once, exits 0)"]
        api["api<br/>uvicorn :8000"]
        worker["worker<br/>python -m app.worker.main"]
        jaeger["jaeger<br/>UI :16686"]
    end
    db -->|healthy| migrate
    migrate -->|"completed successfully"| api
    migrate -->|"completed successfully"| worker
```

**What was built**

| Area | Files | What it gives |
|------|-------|---------------|
| Dependencies | `pyproject.toml`, `uv.lock`, `.python-version` | Python 3.12, locked versions via `uv` |
| Settings | `app/core/config.py`, `.env.example` | Typed settings; secrets hidden; the worker refuses to start without keys for the providers it needs |
| Logging | `app/core/logging.py`, `app/core/context.py` | JSON logs with `request_id`, `run_id`, `trace_id` on every line |
| App | `app/main.py`, `app/api/health.py` | App factory; `/health` (process up) and `/ready` (database answers, else 503) |
| Docker | `Dockerfile`, `docker-compose.yml`, `.dockerignore` | One image for API, worker and migrations; health checks; offline fakes when there is no `.env` |
| Tasks | `Makefile`, `scripts/dev.ps1` | Same task names on macOS/Linux and Windows |
| Quality | `.pre-commit-config.yaml`, `.github/workflows/ci.yml` | ruff, strict mypy, tests against Postgres, gitleaks secret scan |

**Found and fixed:** a blank `GROQ_API_KEY=` counted as a key; a locally
installed PostgreSQL on port 5432 intercepted connections, so the compose
database moved to host port 5433.

---

## Phase 4: Data model and persistence

**Goal.** Everything a run does is queryable afterwards (brief §3.1).

```mermaid
erDiagram
    research_queries ||--o{ research_runs : "is run as"
    research_queries ||--o{ comparisons : "is compared in"
    comparisons ||--o{ research_runs : "groups"
    research_runs ||--o{ research_plans : "versions"
    research_runs ||--o{ research_steps : "records"
    research_steps ||--o{ research_steps : "parent of"
    research_runs ||--o{ sources : "found"
    research_runs ||--o| reports : "produces"
    research_runs ||--o{ guardrail_events : "flagged by"
    comparisons ||--o{ evaluations : "scores"
```

Plus a `jobs` table (the queue), not linked by foreign key.

**What was built:** `app/db/models.py` (10 tables), `migrations/versions/0001_initial_schema.py`,
`app/db/repositories/*` (one module per table group), `app/agents/recorder.py`,
`scripts/seed.py`, and a one-shot `migrate` compose service.

**How a step is recorded**

```mermaid
sequenceDiagram
    participant N as Graph node
    participant R as RunRecorder
    participant DB as research_steps
    N->>R: async with recorder.step("agent.worker[0]")
    R->>DB: INSERT status=running (parent = current step)
    Note over N: child steps inside get this step as parent
    N->>R: block ends (or raises)
    R->>DB: UPDATE status=ok/error, output, latency, tokens
```

**Decisions found during the build**

- Enums are strings with named CHECK constraints (ADR 010), so adding a value is
  an ordinary migration.
- The circular foreign key between `comparisons` and `research_runs` was silently
  skipped by autogenerate; it is now created explicitly after both tables exist.
- Steps are inserted when they start and completed when they end, because a child
  finishes before its parent and the parent row must already exist.
- A retried run continues step numbering and records the attempt number.

**Verified:** migration upgrade and downgrade round-trip, `alembic check` finds no
drift, integration tests run on a separate `research_test` database.

---

## Phase 5: API, gateway layer, orchestrator, worker

**Goal.** Submission returns in milliseconds; research runs durably in the
background (brief §2, §3.3).

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Gateway middleware
    participant A as API route
    participant DB as PostgreSQL
    participant W as Worker
    participant O as Orchestrator
    C->>G: POST /research/query
    G->>A: request ID, size, auth, rate limit OK
    A->>A: validate body, input guardrails
    A->>DB: INSERT query, run, job (one transaction)
    A-->>C: 202 Accepted {run_id}
    W->>DB: claim job (FOR UPDATE SKIP LOCKED)
    W->>O: execute(run_id)
    O->>DB: queued → planning → running → done
    C->>A: GET /status, /result, /trace
```

**Endpoints:** `POST /research/query`, `GET /research/{id}/status`,
`GET /research/{id}/result` (200 done, 202 running, 409 failed/cancelled),
`GET /research/{id}/trace`, `POST /research/{id}/cancel`,
`GET /research/architectures`, `POST /research/compare`,
`GET /research/compare/{id}`, plus `/health`, `/ready`.

**The worker's job lifecycle**

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: claimed (attempts + 1)
    running --> done: handler finished
    running --> queued: error, attempts left (backoff 10 s, 20 s, 40 s)
    running --> failed: error, no attempts left
    running --> queued: reaper, heartbeat older than 60 s
    done --> [*]
    failed --> [*]
```

**Decisions found during the build**

- Cancellation without a new column: the API sets `cancelled`; a watcher in the
  orchestrator notices within `CANCEL_POLL_SECONDS` and stops the graph.
- The deadline uses `asyncio.wait_for`, which cancels the graph task itself.
- Errors inside research fail the run without retrying; infrastructure errors
  retry the job.
- Oversized chunked bodies returned 400 instead of 413 (FastAPI wraps errors
  raised while reading); the middleware now buffers small bodies itself.
- `updated_at` reads crashed async SQLAlchemy (`MissingGreenlet`); server-set
  columns are now fetched back on write (`eager_defaults`).

---

## Phase 6: AI gateway and tool layer

**Goal.** Reliable, rate-limit-aware, cost-accounted models and tools shared by
all architectures.

**One model call, step by step**

```mermaid
flowchart TB
    call["Node asks for a role<br/>e.g. structured(NOTES, …)"] --> budget{"Budget left?<br/>(model calls, tokens, deadline)"}
    budget -- no --> stop["BudgetExceeded<br/>(node synthesizes early)"]
    budget -- yes --> route["Routing policy<br/>role → ordered targets<br/>skip open breakers<br/>economy mode near budget end"]
    route --> t1["Target 1: Groq gpt-oss<br/>token-per-minute wait<br/>with_retry on transient errors"]
    t1 -- ok --> rec["Callback records step + span<br/>tokens, cost, breaker success"]
    t1 -- "transient / unusable" --> t2["Target 2: next keyed provider<br/>(never the judge's family)"]
    t2 -- ok --> rec
    t2 -- fails --> pu["ProviderUnavailable<br/>run fails: provider_unavailable"]
    t1 -- "400 bad request" --> ff["Fail fast<br/>(no fallback)"]
```

**Tools**

| Tool | Behaviour |
|------|-----------|
| Search | Tavily, then DuckDuckGo; cached per query; breaker per provider |
| Fetch | Only public http(s) addresses (SSRF guard), redirects re-checked, size and time caps, main text via trafilatura |
| Evidence notes | Page → up to 5 claims with verbatim quotes; notes whose quote is not in the page are dropped |
| MCP | Allowlisted servers' tools through `langchain-mcp-adapters`; output fenced as untrusted |

**Offline mode.** `FakeChatModel` implements tool calling, and answers structured
output with values built from the JSON Schema, so tests and keyless demos run
the same code paths as real providers.

**Real-provider lessons (found by running with your keys)**

- Default model names had been retired: models are now settings, and a model's
  family is detected from its name (`openai/gpt-oss-120b` → `gpt-oss`).
- Groq's free tier limits tokens per minute: a client-side token limiter waits
  instead of being rejected with 429.
- `gpt-oss` sometimes ignores forced tool calls: Groq now uses native
  `json_schema` structured output, and `tool_use_failed` is retried.
- A retired model on a backup provider (404), or a request too large for a
  provider (413), now moves to the next provider instead of failing the run.
- Writers never fall back to the judge's model family, so the judge never grades
  its own family.

---

## Phase 7: The three agent architectures

**Goal.** Three structurally different LangGraph graphs behind one interface
(the 25% criterion).

```mermaid
flowchart TB
    subgraph A ["A · react"]
        direction LR
        a0([start]) --> a1[agent] -- tool call --> a2[tools] --> a1
        a1 -- "text, little evidence:<br/>nudge" --> a1
        a2 -- "finish accepted" --> a3[synthesize]
        a1 -- "text with evidence,<br/>steps or budget spent" --> a3
        a3 --> a4([finish])
    end
    subgraph B ["B · plan_parallel"]
        direction LR
        b0([start]) --> b1[plan] -- "Send × N" --> b2[worker] --> b3{gap_check}
        b3 -- "gap, once" --> b2
        b3 -- covered --> b4[synthesize] --> b5([finish])
    end
    subgraph C ["C · critique"]
        direction LR
        c0([start]) --> c1[outline] --> c2[research] --> c3[draft] --> c4{critique}
        c4 -- "below 8" --> c5[research] --> c6[revise] --> c4
        c4 -- "8+, max rounds,<br/>or budget" --> c7[finalize] --> c8([finish])
    end
    A ~~~ B ~~~ C
```

**Shared by all three** (`app/agents/common.py`): the run state, budget handling
(`within_budget`), evidence formatting, `gather_for` (search, then read until
enough sources gave evidence), and the synthesizer that writes the report under
the budget's grace so a run that ran out still ends with a report.

**What each architecture does**

| | Nodes | Guardrails specific to it |
|---|---|---|
| A | `agent` decides (worker model with tools bound), `tools` executes (including `finish`), `synthesize` | step cap, repeated-search detection, tool allowlist, nudges that name unread sources, `finish_without_evidence`, a bounded prompt (`compact_history`) |
| B | `plan` (planner, structured `Plan`), `worker` per sub-question via `Send`, `gap_check` (one extra round), `synthesize` | a failed worker adds a limitation; `all_workers_failed` only if every worker broke |
| C | `outline`, `research`, `draft`, `critique` (critic, temperature 0), `revise`, `finalize` | revision limit, threshold, budget; each round saves a plan version with the critic's score |

**After the graph** the orchestrator runs output guardrails: the report schema
check, then citation validation (`app/agents/citations.py`), which removes any
`[n]` pointing to a source the run never retrieved, rebuilds the citation list,
and marks cited sources.

**Budget fixes found by tests:** limits are checked by type (running out of
searches no longer blocks writing); searches are reserved before they run so
parallel workers cannot overshoot; budget stops are not counted as worker failures.

**Verified:** each graph's shape is tested against its documented edges; each
architecture runs end to end offline with cited reports and zero invented
citations. On real providers (Groq `gpt-oss`, Tavily, question "How do heat
pumps perform in cold climates?") all three finished with zero invalid citations:

| Architecture | Time | Citations (valid / invalid) | Sources cited | Model calls | Searches |
|---|---|---|---|---|---|
| A · react (finish refused once at 1 source) | 131 s | 5 / 0 | 2 | 10 | 2 |
| B · plan_parallel | 489 s | 38 / 0 | 16 | 26 | 10 |
| C · critique (critic scored the first draft 8/10) | 124 s | 16 / 0 | 4 | 7 | 3 |

**Found on real providers and fixed in Phase 7:** ReAct prompts grew past
Groq's per-request limit, so the history is compacted and search snippets are
capped; a request too large for a provider (413) now falls back instead of
failing; the token limiter counts only what is sent; and a text answer with
enough evidence ends the ReAct loop instead of burning nudges.

---

## Phase 8: Observability and monitoring

**Goal.** Traces that show planning, search and synthesis as connected spans,
not just logs (the 15% criterion), plus metrics, a dashboard and alerts.

**One run is one trace across two processes.** The API stores a W3C
`traceparent` on the job. The worker opens a `job.<type>` CONSUMER span from it,
so the HTTP request, the queue hop, every node, model call, tool call and
outgoing HTTP call nest under one root.

```mermaid
flowchart TB
    subgraph api["API process (deep-research-api)"]
        s1["POST /research/query<br/>(FastAPI server span)"]
    end
    subgraph db["PostgreSQL"]
        job["jobs.traceparent"]
    end
    subgraph worker["Worker process (deep-research-worker)"]
        s2["job.run_research<br/>CONSUMER span"]
        s3["research.run"]
        s6["guardrail.output"]
        s4["nodes: agent.plan, agent.worker[i], ..."]
        s5["llm.chat / tool.web_search / tool.read_source"]
        s7["httpx client spans<br/>(Groq, Tavily, page fetches)"]
    end
    s1 -->|"inject"| job -->|"extract"| s2
    s2 --> s3 --> s4 --> s5 --> s7
    s2 --> s6
    worker -->|"OTLP/HTTP :4318"| jg["Jaeger UI :16686"]
    api -->|"OTLP/HTTP :4318"| jg
```

**What was built**

| Area | Files | What it gives |
|------|-------|---------------|
| Tracing setup | `app/core/telemetry.py` | One `TracerProvider` per process, OTLP/HTTP exporter (Jaeger in compose; Phoenix or Langfuse take the same protocol), FastAPI and httpx instrumentation, probes and `/metrics` not traced |
| Content safety | `app/core/telemetry.py` (`span_attributes`) | Step input and output become `research.input.*` / `research.output.*` attributes: numbers and labels always, prompts and answers only with `TRACE_CAPTURE_CONTENT=true` |
| Queue hop | `app/worker/worker.py` | `job.<type>` CONSUMER span continued from `jobs.traceparent`, with job id, attempt and queue wait |
| Run outcome | `app/orchestrator/orchestrator.py` | `research.status` and `research.error_code` on the job span (error status on failure); `guardrail.output` step after the graph |
| Model calls | `app/llm/callbacks.py`, `app/llm/gateway.py` | `gen_ai.operation.name` on LLM spans, model and MCP metrics, breaker changes logged and published, `token_limiter.wait` span events |
| Metrics | `app/core/metrics.py`, `app/api/metrics.py`, `app/gateway/metrics.py` | Prometheus catalogue; API `/metrics` (queue depth read from the database at scrape); worker `/metrics` on `WORKER_METRICS_PORT` (9464); request latency labelled by route template |
| Monitoring stack | `monitoring/`, `docker-compose.yml` | `--profile monitoring` adds Prometheus (:9090, 6 alert rules) and Grafana (:3000, 19-panel dashboard, provisioned) |

**Metrics catalogue** (labels are low-cardinality: never a run id, URL or query)

| Area | Metrics |
|------|---------|
| API | `http_server_request_duration_seconds`, `research_queue_depth` |
| Runs | `research_runs_total` (architecture, status, error code), `research_run_duration_seconds`, `research_queue_wait_seconds` |
| Models | `llm_requests_total`, `llm_request_duration_seconds`, `llm_tokens_total`, `llm_cost_usd_total`, `llm_fallbacks_total`, `llm_rate_limit_wait_seconds`, `circuit_breaker_state` |
| Tools and guardrails | `search_requests_total`, `mcp_tool_calls_total`, `guardrail_actions_total` |

**Alert rules** (`monitoring/alerts.yml`): `QueueBacklog` (over 20 waiting
jobs for 5 min), `RunFailureRateHigh` (over 10% of runs in 15 min),
`CircuitBreakerOpen`, `FallbackRateHigh` (over 30% of model calls),
`GuardrailBlocksSpike`, `SubmitLatencySLO` (submit p95 over 200 ms).

**Decision.** Metrics use `prometheus_client` directly, because the OpenTelemetry
metrics SDK's Prometheus exporter is still pre-release; traces stay on
OpenTelemetry (ADR 002 amended).

**Verified:** 214 tests, including one run being one connected trace and a
failed run marking its job span as an error. A real Groq and Tavily ReAct run
produced one Jaeger trace of 38 spans with a single root spanning both services;
Prometheus scraped both targets with all 6 rules loaded; the Grafana dashboard
was provisioned.

---

## Phase 9: Evaluation and comparison

**Goal.** A concrete, stored, reproducible judgment of which architecture did
better (the 20% criterion). Full method and findings: [EVALUATION.md](EVALUATION.md).

```mermaid
flowchart TB
    Q["POST /research/compare"] --> R1["run: react"]
    R1 -- "ends → advance()" --> R2["run: plan_parallel"]
    R2 -- "ends → advance()" --> R3["run: critique"]
    R3 -- "last run ends → advance()" --> EJ["evaluate_comparison job"]
    EJ --> D["Measured metrics<br/>citation validity and density,<br/>source coverage, efficiency"]
    EJ --> GR["Grounding check<br/>8 sampled claims per run<br/>vs stored source text"]
    EJ --> J["Pairwise judge<br/>both orders, blind A/B,<br/>different model family"]
    D & GR & J --> S["score, rank, winner, summary"]
    S --> DB[("evaluations table")]
```

Runs go **one at a time** by default (`COMPARISON_SEQUENTIAL=true`):
`services/comparisons.py` → `advance()` queues the next waiting run when one ends,
and the evaluation when the last one ends. On a free tier, parallel runs share one
per-model token budget, slow each other down, and stop having comparable latencies.

**Two layers, because neither is trustworthy alone**

| Layer | File | What it measures |
|-------|------|------------------|
| Measured | `app/evaluation/metrics.py` | Citation validity, citation density (paragraphs with a citation), source coverage (full credit at 5 distinct sources), efficiency (latency, calls, tokens, cost, reported apart from quality). Up to 8 cited sentences per run are sampled, seeded by the run id |
| Grounding | `app/evaluation/judge.py` → `check_grounding()` | One judge call per run labels each sampled claim *supported*, *partial* or *unsupported* against the cited sources' stored text |
| Pairwise judge | `app/evaluation/judge.py` → `judge_pair()` | Rubric 1–10 (comprehensiveness, depth, grounding, relevance, clarity) and a preference. Each pair is judged in both orders with reports labelled A and B; if the orders disagree it is a tie, flagged as position bias |

**Score** (`app/evaluation/scoring.py`)

```text
quality         = mean of validity, density, coverage, grounding (each 0–1)
judge component = 0.5 × rubric (1–10 scaled to 0–1) + 0.5 × pairwise win rate
overall         = 100 × (0.6 × judge component + 0.4 × quality)
```

Without a judge (only one report, or the judge unavailable) the score is
`100 × quality` and the summary says so. Failed runs score 0 and rank last.

**What was built:** `app/evaluation/` (`metrics.py`, `judge.py`, `scoring.py`,
`evaluator.py`, `prompts.py` with version `judge-v1`, `schemas.py`); the
`evaluate_comparison` job (load, then evaluate with no database transaction open
while models are called, then store under a row lock; a retried job replaces its
rows); judge calls recorded as spans in the comparison's trace;
`architecture` and `judge_prompt_version` in the evaluations API; metrics
`eval_pairwise_judgments_total{agreement}` and `comparisons_evaluated_total`;
`scripts/benchmark.py` (10 queries, 2 per category, `--limit`, `--only`,
`--append`), writing the table in `docs/EVALUATION.md` and
`docs/benchmark_results.json`.

**Measured so far** (one real comparison: "How do heat pumps perform in cold
climates?", Groq gpt-oss writers, Gemini judge, Tavily):

| Architecture | Overall | Judge rubric mean | Grounding (supported / partial / unsupported) | Sources cited | Latency |
|---|---|---|---|---|---|
| critique | **90.0** (winner) | 9.4 | 5 / 1 / 2 | 4 | 175 s |
| react | 51.3 | 7.7 | 3 / 3 / 0 | 2 | 135 s |
| plan_parallel | failed (economy-route bug, now fixed) | | | | |

The judge preferred critique in both orders. The measured layer added nuance the
judge missed: critique's richer report had 2 unsupported claims, react's none.
The full 10-query benchmark is waiting on free-tier quota.

**Found by running real comparisons, and fixed:** parallel runs starved each
other (now sequential); a Groq daily-quota 429 was retried as if transient (now
"unusable": skip to the next target); circuit breakers are per `provider:model`
(`ModelTarget.key`); each chain tries the same provider's other model first
(20b ↔ 120b); economy mode moves planner and critic to the fast chain and never
drops fallbacks; stored source excerpts are as long as what the notes model read
(`NOTES_MAX_CHARS_PER_SOURCE`), so grounding is checked against the same text.

**Verified:** 228 tests, including a consistent judge deciding the winner,
position bias cancelled by swapping orders, completion on measured metrics when
the judge is down, and sequential runs that skip cancelled ones.

---

## Phase 10: Hardening, documentation, submission

**Goal.** A reviewer can run everything in five minutes from a fresh clone, and
any MCP client can use the platform.

```mermaid
flowchart TB
    subgraph clients["Clients"]
        pm["Postman / curl"]
        cd["Claude Desktop, IDE,<br/>another agent"]
    end
    subgraph api["API process"]
        gw["Gateway middleware<br/>API key, rate limits, size, tracing"]
        rest["REST routes<br/>/research/..."]
        mcp["MCP server /mcp<br/>(streamable HTTP)<br/>7 tools, 2 resources"]
    end
    stdio["python -m app.mcp_server<br/>(stdio, logs on stderr)"]
    pm --> gw --> rest
    cd --> gw --> mcp
    cd -.-> stdio
    mcp -- "in-process httpx<br/>ASGI client" --> rest
    stdio -- "in-process" --> rest
```

**What was built**

| Area | Files | What it gives |
|------|-------|---------------|
| Inbound MCP server | `app/mcp_server.py`, `app/main.py` | FastMCP with 7 tools (`list_architectures`, `start_research`, `get_research_status`, `get_research_result`, `cancel_research`, `compare_architectures`, `get_comparison`) and 2 resources (a run's report and trace). Mounted at `/mcp` behind the gateway, with DNS-rebinding protection (`MCP_ALLOWED_HOSTS`); also stdio. Tools call the REST API in-process, so validation, guardrails, idempotency and errors are shared, and a REST error becomes an MCP tool error |
| Secret redaction | `app/guardrails/secrets.py`, `guardrails/output.py`, `core/logging.py` | Output guardrail `secret_redaction` masks credential-shaped strings (Groq, OpenAI, Gemini, Tavily, GitHub, AWS, Slack, bearer tokens, private keys) in reports; the JSON log formatter masks them in every message, field and traceback |
| End-to-end | `scripts/e2e.sh`, `scripts/e2e.ps1`, `tests/e2e/test_live_stack.py` | curl and PowerShell walkthroughs of a running stack (health, guardrail 422, submit, poll, report, trace, compare, metrics, MCP; retry on 429 with `Retry-After`), and pytest checks run with `-m e2e` (excluded by default) |
| CI | `.github/workflows/ci.yml` | New `e2e` job: the real compose stack with fake providers, then `e2e.sh`, `pytest -m e2e` and the Postman collection through newman |
| Postman | `postman/deep-research.postman_collection.json` | Regenerated: 6 folders, 17 requests each with tests, 16 saved example responses, self-repeating polls, an MCP folder, `api_key` via collection auth |
| Tests | `tests/integration/test_mcp_server.py`, `tests/unit/test_secret_redaction.py`, `tests/unit/test_worker_main.py` | MCP over real JSON-RPC, redaction in reports and logs, worker exit codes and graceful shutdown |
| Docs and tasks | `README.md`, `docs/AI_USAGE.md`, `Makefile`, `scripts/dev.ps1` | 5-minute quickstart, Claude Desktop MCP config, where AI helped and what was reviewed; `make e2e`, `make mcp-stdio` |

**Verified:** 247 tests plus 4 end-to-end, ruff and strict mypy clean; coverage
89% (agents 93%, llm 91%, evaluation 95%, worker 91%, up from 69% after the
entrypoint tests). A fresh copy of the repository with no `.env` installs, passes
all checks, builds and migrates in Docker, starts in 18 s, passes all 14 checks in
`scripts/e2e.sh` and 4/4 in `pytest -m e2e`, and leaves the run's trace in Jaeger.

**Found while doing it:** the e2e scripts hit the submit rate limit when run back
to back (they now wait for `Retry-After`); Windows PowerShell 5.1 wraps top-level
JSON arrays (the script unrolls them); the MCP metrics wrapper hid tool signatures
from FastMCP (fixed with `functools.wraps`).

**Left before submission:** a Jaeger screenshot in the README, the author's own
review section in `docs/AI_USAGE.md`, and the full ten-query benchmark.
