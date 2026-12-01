# System architecture

Agentic Deep Research Platform: one query in, a cited research report out,
produced by one of three agent architectures and fully recorded in PostgreSQL.

Related documents: [REQUIREMENTS.md](REQUIREMENTS.md) ·
[ASSUMPTIONS.md](ASSUMPTIONS.md) · [ARCHITECTURES.md](ARCHITECTURES.md) (the three
agent designs) · [adr/](adr/README.md) (decision records)

---

## 1. Goals and constraints

| Goal | How the design meets it |
|------|-------------------------|
| Submit returns immediately (R8) | The API only validates and enqueues; a separate worker does the research |
| Nothing is lost (R1, N9) | Every run, step, source, plan version and report is a Postgres row; jobs are durable |
| Architectures are comparable (R14, N11) | One orchestrator, one tool layer, one model router, one synthesizer; architectures differ only in control flow |
| Every decision is inspectable (R13, R19) | Each step is both a database row and an OpenTelemetry span, linked by `span_id` |
| Cost and failure are controlled (N3, N5, N6) | Budgets, role-based model routing, fallback chains and circuit breakers |
| Unsafe input and output are contained (N2–N4) | A guardrail pipeline at input, runtime and output stages |

Constraints: Python, FastAPI, PostgreSQL; API only; free-tier LLM and search
providers with low rate limits; a 5–7 day build.

Frameworks: **LangGraph** runs each agent architecture as a `StateGraph`;
**LangChain** supplies chat-model integrations, tool calling, structured output and
MCP adapters. Routing policy, circuit breakers, budgets, guardrails, recording,
the job queue and the API remain our own code
([ADR 009](adr/009-langgraph-langchain.md)).

## 2. Component view

```mermaid
flowchart LR
    client[Client<br/>curl / Postman]
    mcpc[MCP client<br/>Claude Desktop, other agents]

    subgraph edge [API process]
        gw[API gateway layer<br/>request ID · auth · rate limit<br/>size limit · idempotency]
        ig[Input guardrails]
        api[Research API<br/>REST routers]
        mcps[MCP server<br/>/mcp · same services]
        svc[Research services]
    end

    subgraph data [PostgreSQL]
        jobs[(jobs<br/>queue)]
        runs[(runs · plans · steps<br/>sources · reports<br/>comparisons · evaluations)]
    end

    subgraph worker [Worker process]
        loop[Job loop<br/>claim · heartbeat · retry]
        orch[Run orchestrator<br/>state machine · deadline<br/>cancellation · persistence]
        arch[Architecture strategy<br/>A ReAct · B plan+parallel · C critique]
        og[Output guardrails]
        rec[Run recorder<br/>step rows + spans]
        evalr[Evaluator]
    end

    subgraph aigw [AI gateway]
        router[Model router]
        fb[Fallback chain +<br/>circuit breakers]
        rl[Rate limiter · retries<br/>token + cost accounting]
    end

    subgraph tools [Tool layer · MCP-compatible registry]
        search[Search<br/>Tavily → DuckDuckGo]
        fetch[Fetch<br/>SSRF guard · extraction]
        notes[Evidence notes]
        mcpt[MCP tool providers<br/>allowlisted servers]
    end

    llms[(LLM providers<br/>Groq · OpenRouter · Gemini · fake)]
    ext[(External MCP servers)]
    obs[(Observability<br/>Jaeger · /metrics)]

    client --> gw
    mcpc --> gw
    gw --> ig
    ig --> api --> svc
    ig --> mcps --> svc
    svc -- "insert run + job<br/>(one transaction)" --> jobs
    svc -- reads --> runs
    mcpt --> ext
    loop -- "claim<br/>SKIP LOCKED" --> jobs
    loop --> orch --> arch
    orch --> og
    arch --> rec --> runs
    arch --> router --> fb --> rl --> llms
    arch --> search & fetch & notes & mcpt
    notes --> router
    loop --> evalr --> router
    evalr --> runs
    edge -. spans, metrics .-> obs
    worker -. spans, metrics .-> obs
```

Two processes share one database. The API process never calls an LLM, and the
worker never serves HTTP. Either side can be restarted or scaled independently.
REST and MCP are two front doors to the same research services (§16).

## 3. Component responsibilities

| Component | Owns | Does not own | Code (planned) |
|-----------|------|--------------|----------------|
| **API gateway layer** | Request IDs, optional API-key auth, per-client rate limiting, body-size limit, idempotency keys, error format | Business rules | `app/gateway/` |
| **Input guardrails** | Query hygiene, prompt-injection flagging | Research | `app/guardrails/input.py` |
| **Research API** | REST routes, request validation, mapping to services | Running research | `app/api/` |
| **MCP server** | MCP tools and resources mapped to the same services as REST | Its own business logic | `app/mcp_server/` |
| **Research services** | Creating query/run/job rows, reading status, results, traces and comparisons | Transport (HTTP or MCP) | `app/services/` |
| **Job queue** | Durable work items, claim, heartbeat, retry with backoff, stale-job reaper | What a job means | `app/worker/queue.py` |
| **Run orchestrator** | Run lifecycle: state transitions, building the run context, deadline, cancellation, output guardrails, saving the report, triggering evaluation | How research is done | `app/orchestrator/` |
| **Architecture strategies** | Control flow of research (who decides the next step), as one LangGraph `StateGraph` per architecture | Models, tools, persistence | `app/agents/` |
| **AI gateway** | Model routing by role; building LangChain chat models per target with rate limiter, `with_retry` and `with_fallbacks`; circuit breakers; token and cost accounting | Prompts | `app/llm/` |
| **Tool layer** | MCP-compatible tool registry exposed to agents as LangChain tools; native search with fallback, safe fetching, content extraction, evidence notes, source dedup and caching; MCP tools via `langchain-mcp-adapters` for allowlisted servers | Deciding what to search | `app/tools/` |
| **Guardrail pipeline** | Running checks per stage and applying allow / flag / redact / block | Individual policies' business meaning | `app/guardrails/` |
| **Run recorder** | One step row and one span per action, with parent/child links | Deciding what is worth recording | `app/agents/recorder.py` |
| **Evaluator** | Deterministic metrics, grounding checks, pairwise LLM judging, ranking | Running research | `app/evaluation/` |
| **Observability** | Trace export, metrics, structured logs | Business logic | `app/core/telemetry.py` |

## 4. API gateway layer

In production these duties usually sit in a managed gateway (Kong, Envoy, AWS API
Gateway). For this assessment they run in-process as FastAPI middleware, behind
the same interface, so moving them out later changes deployment, not code
([ADR 007](adr/007-in-process-api-gateway.md)).

Middleware order (outermost first):

| # | Middleware | Behaviour | On failure |
|---|------------|-----------|------------|
| 1 | Request ID | Reads `X-Request-ID` or generates one; adds it to logs, spans and the response | — |
| 2 | Body-size limit | Rejects bodies over 16 KB before parsing | 413 |
| 3 | Authentication (optional) | When `API_KEYS` is set, requires a matching `X-API-Key` | 401 |
| 4 | Rate limiting | Token bucket per client key (API key, else client IP): default 30 requests/min, and 5 submits/min for `POST` routes | 429 with `Retry-After` |
| 5 | Idempotency | `Idempotency-Key` on `POST` returns the original response for a repeated key | — |
| 6 | Error mapping | Every error becomes `application/problem+json` (RFC 7807) with `type`, `title`, `status`, `detail`, `instance`, `request_id` | — |

Input guardrails run after Pydantic validation and before anything is written.

## 5. Request lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as API gateway layer
    participant A as Research API
    participant DB as PostgreSQL
    participant W as Worker
    participant O as Run orchestrator
    participant S as Architecture strategy
    participant AI as AI gateway + tools

    C->>G: POST /research/query {query, architecture}
    G->>G: request ID, auth, rate limit, size limit
    G->>A: forward
    A->>A: schema validation + input guardrails
    A->>DB: INSERT query, run(queued), job (one transaction)
    A-->>C: 202 Accepted {run_id, links}
    loop poll every 1–2 s
        W->>DB: claim job (FOR UPDATE SKIP LOCKED)
    end
    W->>O: run(job), continuing the API's trace
    O->>DB: status planning
    O->>S: run(ctx)
    S->>AI: plan, search, read, take notes (routed models)
    S->>DB: steps, sources, plan versions (via recorder)
    S->>O: phase updates (researching, synthesizing)
    O->>DB: status running + phase
    S-->>O: report
    O->>O: output guardrails (schema, citations)
    O->>DB: save report, status done
    C->>G: GET /research/{id}/status
    G->>A: forward
    A-->>C: status done
    C->>A: GET /research/{id}/result
    A-->>C: report, sources, architecture
```

## 6. Run orchestrator and state machine

The orchestrator is the only component allowed to change a run's status. It
validates every transition against the table below
(`app/domain/run_state.py`), so an illegal move such as `done → running` raises
instead of corrupting data.

```mermaid
stateDiagram-v2
    [*] --> queued: submit
    queued --> planning: worker claims job
    planning --> running: plan saved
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

Statuses match the brief exactly (`queued`, `planning`, `running`, `done`,
`failed`), plus `cancelled`. While `running`, a separate **phase** field shows
progress: `researching`, `replanning`, `critiquing`, `synthesizing`
([ASSUMPTIONS.md A5](ASSUMPTIONS.md)).

A failed run always carries an error code:

| Code | Meaning |
|------|---------|
| `deadline_exceeded` | The run's deadline passed |
| `provider_unavailable` | Every provider in a role's fallback chain failed |
| `guardrail_blocked` | An output guardrail blocked the report |
| `all_workers_failed` | Architecture B: no sub-question produced findings |
| `worker_lost` | The job's worker died and the attempt limit was reached |
| `internal_error` | Anything else; details in the step and span |

Running out of budget is **not** a failure: the strategy stops gathering,
synthesizes from the evidence it has, and adds a line to the report's
limitations.

Orchestrator responsibilities, in order:

1. Load the run, continue the API's trace from the job's `traceparent`.
2. Move `queued → planning`; set `started_at`.
3. Build the `RunContext`: budget tracker, AI gateway, tools, recorder,
   guardrail pipeline, phase callback.
4. Call `strategy.run(ctx)` inside `asyncio.timeout(deadline)`, checking a
   cancellation flag between steps.
5. Run output guardrails on the report; save it; move to `done`.
6. On error, move to `failed` with a code; partial steps stay for `/trace`.
7. If the run belongs to a comparison and it was the last to finish, enqueue
   `evaluate_comparison` (row lock on the comparison prevents double enqueue),
   continuing the current trace so a comparison's runs and its evaluation are one
   trace. The evaluator (measured metrics, grounding check, pairwise judge in both
   orders) is described in [EVALUATION.md](EVALUATION.md).

## 7. AI gateway

Every LLM call from an architecture, the notes extractor or the evaluator goes
through one gateway. Callers name a **role**, never a model. The gateway returns a
LangChain chat model for that role: the router picks the ordered targets
(skipping providers whose breaker is open), each target becomes a LangChain model
(`ChatGroq`, `ChatGoogleGenerativeAI`, `ChatOpenAI` pointed at OpenRouter, or a fake
model) with an `InMemoryRateLimiter` and `with_retry`, and the chain is combined
with `with_fallbacks`. A callback reports each outcome to the breakers.

```mermaid
flowchart LR
    call[LLM call<br/>role = planner] --> router[Model router]
    router -->|"ordered targets"| cb1{Breaker:<br/>groq open?}
    cb1 -- closed --> rl[Rate limiter] --> try1[Call primary<br/>retries with backoff]
    try1 -- ok --> acct[Record tokens, cost,<br/>latency on span + usage]
    try1 -- "retryable error,<br/>retries exhausted" --> cb2{Breaker:<br/>openrouter open?}
    cb1 -- open --> cb2
    cb2 -- closed --> try2[Call fallback]
    try2 -- ok --> acct
    try2 -- fails --> err[provider_unavailable]
    cb2 -- open --> err
```

**As built (Phase 6).** `app/llm/models.py` turns settings into the routing
policy and builds one LangChain model per target with a shared per-provider
`InMemoryRateLimiter` (SDK retries disabled). `app/llm/gateway.py` composes the
chain per call: `bind_tools` / `with_structured_output` on each target,
`with_retry` on transient errors only (`app/llm/errors.py`), a wrapper that turns
an exhausted target into `ProviderUnavailable`, then `with_fallbacks` on that
error. `app/llm/callbacks.py` records each call as an `llm.chat` step and span,
updates usage and cost, enforces the budget before the call, and feeds the
breakers. `app/llm/fake.py` is a deterministic tool-calling model that answers
structured-output calls with values built from the JSON Schema
(`app/llm/schema_example.py`), so offline runs use the same code paths.

### 7.1 Model router

The routing policy maps each role to an ordered list of model targets
(`app/llm/routing.py`). Models are examples and are set through configuration;
check each provider's current model list before use.

| Role | Used by | Primary (tier) | Fallback | Why |
|------|---------|----------------|----------|-----|
| `planner` | B planner, C outline | Strong (Groq, Llama 70B class) | OpenRouter, same family | Decomposition quality drives everything after it |
| `worker` | A decisions, B sub-answers | Fast (Groq, Llama 8B class) | OpenRouter | Many calls; latency and rate limits matter most |
| `notes` | Evidence extraction | Fast | OpenRouter | Highest call volume, simple task |
| `critic` | C critique | Strong, temperature 0 | OpenRouter | Must spot gaps reliably |
| `synthesizer` | Final report | Strong | OpenRouter | One call per run; quality matters most |
| `judge` | Evaluation | Different family (Gemini) | OpenRouter, non-Llama | Reduces self-preference bias |

Two routing rules beyond the table:

- **Economy mode.** When a run has less than 20% of its budget left, roles that
  have an economy route (`worker`, `notes`) switch to it. The decision is
  recorded on the span as `router.economy=true`.
- **Judge independence.** The policy refuses to load if the judge's primary model
  family equals the synthesizer's (N11).

### 7.2 Fallback and circuit breakers

- **What triggers a fallback:** rate limits (429), timeouts, connection errors and
  5xx responses, after the retry policy is exhausted (up to 4 tries, exponential
  backoff with jitter, honouring `Retry-After`).
- **What does not:** 400-class errors such as invalid requests. Those indicate a
  bug, so they fail fast instead of being repeated against another provider.
- **Circuit breaker per model** (`provider:model`, because providers limit each
  model separately): after 5 consecutive failures the breaker opens and the router
  skips that model for 30 seconds. Then it allows one probe call (half-open):
  success closes it, failure reopens it. State changes are logged and counted as
  metrics.
- **Targets that cannot serve the model or the request** (401, 403, 404: wrong key, no
  access, a retired model; 413: a request larger than the provider accepts; a 429
  for a *daily* quota, which resets in hours) are skipped without retries and the
  chain moves on; they also count against the breaker.
- **Chain order:** the role's model, then the same provider's other tier (its quota
  is separate: when Groq's 20b runs out of daily tokens, 120b usually still works),
  then other keyed providers.
- **Writers never fall back to the judge's model family**, so the judge cannot end up
  grading a report its own family wrote.
- **Free-tier throughput:** a tokens-per-minute limiter per *model* (Groq limits each
  model separately), low reasoning effort for Groq-hosted gpt-oss models, and Groq's
  native JSON-schema mode for structured output (its forced tool calls are unreliable).
- **Search fallback:** Tavily first, DuckDuckGo second, with the same breaker logic.
- **Offline fallback:** `fake` providers for LLM and search return deterministic
  output for tests, CI and keyless demos.

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: 5 consecutive failures
    open --> half_open: 30 s elapsed
    half_open --> closed: probe succeeds
    half_open --> open: probe fails
```

### 7.3 Rate limiting, retries and accounting

- A token-bucket limiter per provider keeps calls under the free-tier rate.
- Each call adds tokens and an estimated cost (from a configurable price table)
  to the run's usage and to the span (`gen_ai.usage.input_tokens`,
  `gen_ai.usage.output_tokens`).
- Structured output is validated with Pydantic; one repair attempt is made with
  the validation error before failing.

## 8. Guardrails

Guardrails are small, independent checks that run at three stages. Each returns
one action: **allow**, **flag** (continue, record the finding), **redact**
(continue with a modified value) or **block** (stop). The pipeline runs a stage's
guardrails in order and stops at the first block
(`app/guardrails/base.py`). Every result is recorded as a span event and counted
as a metric.

```mermaid
flowchart LR
    q[Query] --> IN[Input stage<br/>API process]
    IN -->|allow / flag| run[Research run]
    IN -->|block| r422[422 problem+json]
    run --> RT[Runtime stage<br/>inside tools and AI gateway]
    RT --> run
    run --> OUT[Output stage<br/>orchestrator]
    OUT -->|allow / flag / redact| done[status done]
    OUT -->|block| failed[status failed<br/>guardrail_blocked]
```

| Guardrail | Stage | Action | What it checks |
|-----------|-------|--------|----------------|
| `query_hygiene` | input | block | Blank after trimming, over 2,000 characters, control characters |
| `prompt_injection_heuristic` | input | flag | Phrases such as "ignore previous instructions", role-play system prompts, encoded payloads; the planner is told the query is untrusted |
| `budget` | runtime | block (soft) | LLM calls, searches, tokens and time against the run's budget; triggers early synthesis rather than failure |
| `tool_allowlist` | runtime | block | An architecture may only call the tools it declares, native or MCP |
| `mcp_server_allowlist` | runtime | block | MCP tool providers connect only to servers listed in `MCP_SERVERS` |
| `ssrf_guard` | runtime | block | Fetch targets must be http(s) and resolve to public IPs; redirects re-checked |
| `source_fencing` | runtime | redact | Web text and MCP tool output are wrapped in `<source>` delimiters and stripped of text that imitates those delimiters |
| `quote_check` | runtime | redact | Evidence notes whose quote is not found in the fetched page are dropped (`app/tools/notes.py`) |
| `repeat_action` | runtime | flag | The same search or read repeated within a run (loop detection in architecture A) |
| `report_schema` | output | block | The report parses into the report model with at least two sections |
| `citation_validity` | output | redact | Removes `[n]` markers that point to sources the run never retrieved, and counts them |
| `secret_redaction` | output | redact | Strings shaped like API keys, tokens or private keys are masked in reports and in every log line, field and traceback ([app/guardrails/secrets.py](../app/guardrails/secrets.py)); spans carry no free text unless `TRACE_CAPTURE_CONTENT=true` |

## 9. Observability and monitoring

Three signals, all correlated by `trace_id` and `run_id`
([ADR 002](adr/002-opentelemetry-observability.md)).

### 9.1 Traces (the graded artefact)

OpenTelemetry SDK ([app/core/telemetry.py](../app/core/telemetry.py)), exported
over OTLP/HTTP (port 4318) to Jaeger (`http://localhost:16686`); Arize Phoenix or
Langfuse accept the same protocol, so switching is a change of
`OTEL_EXPORTER_OTLP_ENDPOINT`. The API's server span (FastAPI instrumentation)
injects its W3C `traceparent` into the job row; the worker opens a `job.*`
consumer span from it, so a run is **one trace across both processes**. Inside the
worker, every recorded step is also a span (the run recorder), the LangChain
callback handler turns model and MCP tool calls into `llm.chat` and `tool.*`
spans with `gen_ai.*` attributes, and httpx instrumentation adds a client span
for every call to a model provider, search API or source page. Parallel `Send`
branches nest under their own worker span (the recorder's parent lives in a
`ContextVar`, which each branch's task copies); a test asserts this.

```text
POST /research/query                      (api, SERVER)
└─ job.run_research                        (worker, CONSUMER) job.id, attempt, queue wait,
   │                                        research.status, research.error_code
   ├─ research.run                          run_id, architecture
   │  ├─ agent.plan                         research.output.* (sub-question count, …)
   │  ├─ agent.worker[i]                    (B) one per Send branch
   │  │  ├─ tool.web_search                 search.provider, search.query, result.count
   │  │  │  └─ POST api.tavily.com          (httpx client span)
   │  │  ├─ tool.fetch                      url.domain, content.chars (403s show red)
   │  │  └─ llm.chat                        gen_ai.request.model, gen_ai.usage.*,
   │  │     └─ POST api.groq.com            router.role, router.fallback_used
   │  ├─ guardrail.finish_without_evidence  (A) research.output.action = refuse
   │  ├─ agent.critique_decision            (C) score, stop_reason
   │  └─ agent.synthesize                   sections
   └─ guardrail.output                      citations_valid, citations_removed
```

Step inputs and outputs become `research.input.*` / `research.output.*`
attributes: numbers, booleans and label-like strings (`action`, `stop_reason`)
always; free text (queries, prompts, answers) only with `TRACE_CAPTURE_CONTENT=true`,
which also adds `gen_ai.prompt.preview` and `gen_ai.completion.preview`. Waits for
the tokens-per-minute limiter are `token_limiter.wait` events on the calling step,
which explains a gap before a model call. Failed steps record the exception and
an error status. `/research/{id}/trace` returns the `trace_id` and a Jaeger deep link.

### 9.2 Metrics

Prometheus metrics ([app/core/metrics.py](../app/core/metrics.py)) at `/metrics`
on the API and on the worker (`WORKER_METRICS_PORT`, 9464). Metrics use
`prometheus_client` directly rather than the OpenTelemetry metrics SDK, whose
Prometheus exporter is still pre-release; traces stay on OpenTelemetry. Queue depth
is read from the database at scrape time. Labels are low-cardinality: routes are
templates, never a run id or URL. The `monitoring` compose profile adds Prometheus
(scraping both, with the alert rules below) and Grafana with a provisioned
dashboard ([monitoring/](../monitoring/)).

| Metric | Type | Labels | Answers |
|--------|------|--------|---------|
| `http_server_request_duration_seconds` | histogram | route, method, status | Is the API fast and healthy? |
| `research_queue_depth` | gauge | job_type | Is work piling up? |
| `research_queue_wait_seconds` | histogram | job_type | How long do jobs wait to start? |
| `research_runs_total` | counter | architecture, status, error_code | What fraction of runs succeed? |
| `research_run_duration_seconds` | histogram | architecture | How long does each architecture take? |
| `llm_requests_total` | counter | provider, model, role, outcome | Which providers fail? |
| `llm_request_duration_seconds` | histogram | provider, role | Which provider is slow? |
| `llm_tokens_total` | counter | provider, role, direction | Where do tokens go? |
| `llm_cost_usd_total` | counter | provider, architecture | What does each architecture cost? |
| `llm_fallbacks_total` | counter | role, provider (the one that served) | How often do we fall back? |
| `llm_rate_limit_wait_seconds` | histogram | provider, model | How much do free-tier token limits slow us? |
| `circuit_breaker_state` | gauge | provider | Is a provider currently skipped? |
| `guardrail_actions_total` | counter | guardrail, stage, action | What is being blocked or flagged? |
| `search_requests_total` | counter | provider, outcome (ok, error, cache_hit, circuit_open) | Is search healthy? |
| `mcp_tool_calls_total` | counter | server, tool, outcome | Are external MCP tools healthy? |
| `mcp_server_requests_total` | counter | tool, outcome | Who uses the inbound MCP interface? (Phase 10, with the server) |

### 9.3 Logs

JSON lines with `timestamp`, `level`, `message`, `request_id`, `trace_id`,
`span_id`, `run_id`. Prompt and page text are never logged.

### 9.4 Health, SLOs and alerts

- `GET /health`: the process is alive. `GET /ready`: the database answers.
- Target SLOs for a local deployment (documented, not enforced):

| SLO | Target | Measured from |
|-----|--------|---------------|
| Submit latency | p95 under 200 ms | `http_server_request_duration_seconds{route="/research/query"}` |
| Run success rate | at least 95% of runs `done` over 1 hour | `research_runs_total` |
| Queue wait | p95 under 30 s | `research_queue_wait_seconds` |
| Run duration | p95 under the run deadline | `research_run_duration_seconds` |

- Alert rules ([monitoring/alerts.yml](../monitoring/alerts.yml), loaded by
  Prometheus in the monitoring profile): queue depth above 20 for 5 minutes; run
  failure rate above 10% over 15 minutes; any circuit breaker open for more than 2
  minutes; fallback rate above 30% over 15 minutes; guardrail blocks above 5 in 5
  minutes; submit p95 above the 200 ms SLO for 10 minutes. Alertmanager routing is
  out of scope; alerts show in Prometheus.

## 10. Data model overview

Models in [app/db/models.py](../app/db/models.py), migrations in `migrations/`.
Enums are strings with named CHECK constraints ([ADR 010](adr/010-string-enums-with-check-constraints.md)).
A step row is inserted as `running` when the step starts and completed when it
ends, so parents exist before their children and `/trace` shows work in progress.
The tables and what each one answers:

| Table | Answers |
|-------|---------|
| `research_queries` | What was asked? |
| `research_runs` | Which architecture, which status and phase, which budget, what usage, which trace, which error? |
| `research_plans` | What did the agent plan, and how did the plan change (versioned, with a reason)? |
| `research_steps` | What did the agent do, in what order, under which parent step, with what input, output, latency, tokens and model? |
| `sources` | What did it find (normalized URL, domain, excerpt) and which sources were cited? |
| `reports` | What did it conclude (structured JSON, rendered Markdown, citation stats)? |
| `guardrail_events` | Which guardrail flagged, redacted or blocked what, at which stage? |
| `comparisons` | Which runs were compared, and which won? |
| `evaluations` | How was each run scored, by which judge model and prompt version, and why? |
| `jobs` | What work is queued, running or failed, with attempts and heartbeat? |

## 11. API contract (draft)

All routes return JSON; errors use `application/problem+json`.

| Method | Route | Success | Errors |
|--------|-------|---------|--------|
| POST | `/research/query` | 202 `{run_id, status, links}` + `Location` | 401, 413, 422, 429 |
| GET | `/research/{id}/status` | 200 `{status, phase, progress, created_at, updated_at, error?}` | 404 |
| GET | `/research/{id}/result` | 200 when done; 202 while running | 404, 409 if failed or cancelled |
| GET | `/research/{id}/trace` | 200 `{trace_id, jaeger_url, plans[], steps[] (tree), guardrail_events[]}` | 404 |
| GET | `/research/architectures` | 200 `[{name, description, control_flow, model_roles, default_budget}]` | — |
| POST | `/research/compare` | 202 `{comparison_id, run_ids{architecture: id}}` | 401, 413, 422, 429 |
| GET | `/research/compare/{id}` | 200 `{status, runs[], evaluations[], winner?}` | 404 |
| POST | `/research/{id}/cancel` | 202 | 404, 409 if terminal |
| GET | `/health`, `/ready`, `/metrics` | 200 | 503 from `/ready` when the DB is down |
| POST/GET | `/mcp` | MCP streamable HTTP endpoint (§16) | 401, 429 via the gateway layer |

Example submit:

```http
POST /research/query
Content-Type: application/json
Idempotency-Key: 6b1f0c1e-demo

{
  "query": "What are the tradeoffs of solid-state batteries for electric vehicles?",
  "architecture": "plan_parallel",
  "budget": { "max_llm_calls": 30, "deadline_seconds": 240 }
}
```

```http
HTTP/1.1 202 Accepted
Location: /research/7c1e.../status
X-Request-ID: 0f3a...

{
  "run_id": "7c1e...",
  "status": "queued",
  "architecture": "plan_parallel",
  "links": {
    "status": "/research/7c1e.../status",
    "result": "/research/7c1e.../result",
    "trace": "/research/7c1e.../trace"
  }
}
```

## 12. Deployment view (local)

| Service | Image / command | Ports | Profile |
|---------|-----------------|-------|---------|
| `db` | `postgres:16` | 5432 | default |
| `jaeger` | `jaegertracing/all-in-one` | 16686 UI, 4318 OTLP/HTTP | default |
| `api` | `uvicorn app.main:create_app --factory` | 8000 (API and `/metrics`) | default |
| `worker` | `python -m app.worker.main` (scale with `--scale worker=N`) | 9464 (`/metrics`) | default |
| `prometheus` | `prom/prometheus` scraping `/metrics` | 9090 | `monitoring` |
| `grafana` | `grafana/grafana` with a provisioned dashboard | 3000 | `monitoring` |

## 13. Failure modes

| Failure | Detection | Behaviour |
|---------|-----------|-----------|
| LLM provider rate-limits or goes down | Retry policy, then circuit breaker | Fall back to the next provider; breaker skips it for 30 s |
| Every provider for a role fails | Fallback chain exhausted | Run fails with `provider_unavailable`; partial trace kept |
| Search provider fails | Same as above | DuckDuckGo fallback |
| A page is slow, huge or hostile | Fetch timeout, size cap, SSRF guard | Source skipped; step recorded as error |
| Worker crashes mid-run | Heartbeat goes stale | Reaper requeues the job; run returns to `queued`; after max attempts it fails with `worker_lost` |
| Deadline reached | `asyncio.timeout` | Run fails with `deadline_exceeded`; steps so far stay visible |
| Budget reached | Budget tracker | Early synthesis from gathered evidence; limitation noted in report |
| One worker in architecture B fails | Exception from `gather` | Other workers continue; the sub-question is listed as a limitation |
| LLM returns invalid JSON | Pydantic validation | One repair attempt, then the step fails |
| An external MCP server is slow or down | Per-call timeout, breaker per server | Tool call recorded as an error; the agent continues with other tools |
| Database unavailable | `/ready` returns 503 | API rejects writes; workers back off and retry claims |

## 14. Scaling path

| Pressure | First step | Later step |
|----------|------------|------------|
| More concurrent runs | Add worker replicas (`SKIP LOCKED` is safe across them) | Move the queue to Redis Streams or SQS behind the same interface |
| Provider rate limits | Spread roles across providers in the routing policy | Shared rate limiter in Redis across workers |
| Database connections | Size pools to worker concurrency | PgBouncer |
| Repeated queries | Search result cache in Postgres | Shared source and embedding cache |
| Gateway load | In-process middleware | Managed gateway (Kong, Envoy) in front |
| More tools | Register an allowlisted MCP server | Separate tool-execution service with its own quotas |

## 15. Security summary

- Secrets only in environment variables; `.env` is git-ignored; gitleaks runs before commits.
- Optional API-key authentication and per-client rate limits at the gateway layer.
- SSRF guard on every fetch; size and time caps on downloads.
- Web text treated as data (fenced), never as instructions.
- Secrets and prompt text kept out of logs and spans by default.
- Request bodies capped at 16 KB; the query capped at 2,000 characters.
- MCP: outbound connections only to allowlisted servers, their output treated as
  untrusted data; the inbound `/mcp` endpoint sits behind the same gateway layer
  as REST.

## 16. MCP integration

The Model Context Protocol is used in both directions
([ADR 008](adr/008-model-context-protocol.md)).

```mermaid
flowchart LR
    subgraph inbound [Inbound: platform as an MCP server]
        cd[Claude Desktop /<br/>another agent] -- "MCP<br/>/mcp or stdio" --> srv[FastMCP server]
        srv --> svc[Research services<br/>same as REST]
    end
    subgraph outbound [Outbound: agents as MCP clients]
        ag[Architecture strategy] --> reg[Tool registry<br/>allowlist enforced]
        reg --> nat[Native tools<br/>search · fetch]
        reg --> mp[MCP tool provider] -- "MCP client session" --> ext[(Allowlisted<br/>MCP servers)]
    end
```

**Outbound (Phase 6).** Tools are described in MCP's shape: name, description and
a JSON Schema for the input ([app/tools/base.py](../app/tools/base.py)). Native
providers are the default; an `McpToolProvider` uses `langchain-mcp-adapters`
(`MultiServerMCPClient`) to load the tools of servers listed in `MCP_SERVERS` and
registers them in the same registry. Agents see one list of tools and cannot tell where a tool runs. The
allowlist, fencing, budget and breaker rules apply equally to both kinds.

**Inbound (Phase 10).** A `FastMCP` server mounted at `/mcp` (streamable HTTP) and
runnable over stdio for desktop clients. It calls the same service layer as REST:

| MCP tool | REST equivalent |
|----------|-----------------|
| `start_research(query, architecture?)` | `POST /research/query` |
| `get_research_status(run_id)` | `GET /research/{id}/status` |
| `get_research_result(run_id)` | `GET /research/{id}/result` |
| `compare_architectures(query)` | `POST /research/compare` |
| `list_architectures()` | `GET /research/architectures` |

Resources: `research://runs/{run_id}/report` and `research://runs/{run_id}/trace`.

Because both front doors share services, there is one place for validation,
guardrails, persistence and tracing, and the MCP surface cannot drift from REST.
