# Presentation and interview script

What to say, in what order, and what to show. Two versions: a **5-minute** pitch
and a **15–20 minute** walkthrough with a live demo. Then the stories that show
engineering judgment, honest status, and answers to likely questions.

Say things in your own words; these are talking points, not lines to recite.

---

## Before the call (10 minutes)

1. Start Docker Desktop, then:

   ```powershell
   docker compose up -d
   ```

   ```powershell
   docker compose ps
   ```

   `api` healthy, `db` healthy, `worker` up, `jaeger` up, `migrate` exited (0).
   For the dashboard too:

   ```powershell
   docker compose --profile monitoring up -d
   ```
2. Open http://localhost:8000/docs, Postman with the collection imported,
   Jaeger (http://localhost:16686), Grafana (http://localhost:3000), and Docker
   Desktop on **Containers**.
3. Run one research job in advance (Postman → Submit query → Poll status) so a
   finished run with a full trace is ready to show even if the network is slow.
4. Have open in your editor: `docs/PHASES.md`, `app/agents/plan_parallel.py`,
   `app/llm/gateway.py`, `app/orchestrator/orchestrator.py`.
5. Fallback if the internet or a provider fails: stop, set the providers to
   `fake` and restart (`docker compose up -d` with no `.env` uses fakes). Say so
   openly; the offline mode is a feature.

---

## The 5-minute version

**1. What it is (30 s).**
"It's a deep research service. You send one question; it returns immediately with
a run ID, researches in the background with one of three agent architectures,
and produces a cited report. Every plan, search, page read and model call is
stored, so you can see exactly how the report was built."

**2. How it's built (1 min).** Show the big-picture diagram in `docs/PHASES.md`.
"Two processes share Postgres. The API validates and enqueues in one
transaction and returns 202. A worker claims jobs with `SKIP LOCKED`, and an
orchestrator runs a LangGraph graph under a deadline. Models go through an AI
gateway with role-based routing, retries, fallback and circuit breakers. Tools
are search, safe page fetching and evidence notes with verified quotes."

**3. The three architectures (1.5 min).** Show the three graphs.
"They differ in who decides the next step. In A, a ReAct agent, the model decides
after every observation. In B, a planner splits the question and workers research
sub-questions in parallel with LangGraph's `Send`. In C, a critic scores a full
draft and drives targeted research and revisions. They share tools, budgets and
the synthesizer, so differences in quality come from the architecture."

**4. Quick demo (1.5 min).** Submit → status → trace → result (see the demo
section below).

**5. Close (30 s).**
"Phases 1 to 8 are built and tested, 214 tests including real Postgres and a real
MCP server. Each run is one trace in Jaeger across both processes, with metrics,
a dashboard and alerts. Next is the LLM-judge comparison, already designed."

---

## The 15–20 minute walkthrough

### 1. Opening (1 min)

- The brief: an API-only deep research service with 2–3 structurally different
  agent architectures, background execution, persistence, a real comparison
  method, and observability.
- What it grades: architecture design (25%), system design (20%), research
  quality and evaluation (20%), observability (15%), code quality (10%),
  documentation and judgment (10%).
- "I built it in ten phases, each with a written design first. Let me show the
  judgment calls first, then the system, then a live run."

### 2. Judgment before code (2 min) → `docs/REQUIREMENTS.md`, `docs/ASSUMPTIONS.md`

- "I turned the brief into requirements with IDs and acceptance criteria, so every
  requirement traces to code and a test."
- "I sorted ambiguities: cheap-to-reverse ones I decided and logged; consequential
  ones I asked about on day one while building on a default." Give two examples:
  - Durability: in-process `BackgroundTasks` would lose runs on restart, so I used
    a Postgres queue (ADR 001).
  - Keys: reviewers may have none, so everything runs offline with fake providers.
- "Every big decision has a one-page ADR. There are ten."

### 3. System design (3 min) → `docs/ARCHITECTURE.md`, `docs/WORKFLOW.md`

Walk the request flow (diagram in `docs/WORKFLOW.md`):

1. Gateway middleware: request ID, 16 KB body limit, optional API key, per-client
   rate limits; one error format (problem+json).
2. Route validates, runs input guardrails, writes query + run + job **in one
   transaction**, returns 202 in about 50 ms.
3. Worker claims with `FOR UPDATE SKIP LOCKED`; heartbeat every 10 s; a reaper
   requeues jobs from dead workers.
4. Orchestrator: the only code allowed to change a run's status, through a state
   machine; deadline via `asyncio.wait_for`; a watcher handles cancellation.
5. After the graph: report schema check, citation validation, save, mark cited
   sources, `done`.

Key point: "Every step is a database row and a span. The trace endpoint rebuilds
the whole tree from SQL, including parallel workers, and Jaeger shows the same
run as one trace from the API request through the queue to every model call."

### 4. The three architectures (4 min) → `docs/ARCHITECTURES.md`, `app/agents/`

- Open `app/agents/plan_parallel.py` and point at `wire()`: "The wiring is the
  architecture. These six lines are the whole control flow, and
  `/research/architectures` draws it from this code."
- Contrast the three `wire()` methods: a cycle (A), a `Send` fan-out (B), a
  critic-controlled loop (C).
- Shared parts in `app/agents/common.py`: same tools, same evidence format, same
  synthesizer. "If B wins, it's because of the fan-out, not a better prompt."
- Failure handling per architecture: A has a repeated-search guard and step cap;
  B tolerates failing workers; C records why it stopped revising.

### 5. Live demo (4 min)

| Step | Action | What to point out |
|------|--------|-------------------|
| 1 | `docker compose ps` / Docker Desktop | Five services, `migrate` ran once and exited |
| 2 | Postman → **List architectures** | Three graphs, generated Mermaid from code |
| 3 | Postman → **Submit query** (plan_parallel) | 202 in milliseconds, `run_id`, `Location` header, `X-Request-ID` |
| 4 | **Poll status** a few times | `queued → planning → running`, phase `researching → synthesizing`, progress counters |
| 5 | **Get trace** | Root `research.run`, `agent.plan`, several `agent.worker[i]` that ran at the same time, each with its searches, fetches and model calls; plan versions |
| 5b | Open the trace's `jaeger_url` in Jaeger | One trace, two services: the API request span, the `job.run_research` consumer span, overlapping worker spans, model calls down to the HTTP call to Groq |
| 6 | **Get result** | Report sections with `[n]` citations; `citation_stats.invalid = 0`; cited sources; token usage |
| 7 | **Error examples** | Unknown architecture 422, guardrail block 422 naming the guardrail, unknown run 404, all problem+json |
| 8 | (optional) **Start comparison** | Three runs created, one per architecture |
| 9 | (optional) Grafana → Deep Research Platform | Runs by architecture and status, run duration, model calls by provider, tokens and cost, fallbacks, breakers, guardrail actions |

If a run is still going, show the pre-run one from "Before the call".

### 6. Engineering stories (3 min, pick two or three)

Each one: what happened, how it was found, what changed.

1. **Silent missing foreign key.** Alembic's autogenerate put the circular
   comparison → run foreign key inside `CREATE TABLE`, where SQLAlchemy silently
   skips `use_alter` keys. Found by reviewing the migration and checking Postgres
   constraints; now created explicitly after both tables exist.
2. **Children before parents.** Steps finish before their parent step, so saving
   only at the end broke the parent foreign key. Steps are now inserted as
   `running` when they start and completed at the end, which also lets `/trace`
   show work in progress.
3. **The judge must not grade its own family.** Running with real keys showed that
   Groq failures fell back to Gemini, which is also the judge. Writers now never
   fall back to the judge's model family; the policy enforces it at startup.
4. **Free tiers in real life.** Real runs exposed Groq's tokens-per-minute limit,
   retired model names, `gpt-oss` ignoring forced tool calls, and Gemini 504s.
   Responses: a client-side token limiter, models as settings with the family
   inferred from the name, native JSON-schema output for Groq, and 404s treated as
   "move to the next provider".
5. **Budgets that block the wrong thing.** A test showed that running out of
   searches also blocked the final writing call. Limits are now checked by type,
   searches are reserved before they run (so parallel workers cannot overshoot),
   and the final synthesis runs under a grace period so every run ends with a report.
6. **A refactor caught by a test.** A bulk find-and-replace meant for one setting
   also lowered two others. The critique test failed; I added a recorded "stop
   reason" to each critique decision, which showed the real cause in one query.

### 7. Tradeoffs and what's next (1 min)

- **Postgres queue vs a broker:** simpler and transactional; the queue sits behind
  four functions, so moving to Redis or SQS is one module.
- **In-process gateway vs Kong/Envoy:** one less service for the review; same
  duties, movable later.
- **Per-process rate limits and breakers:** fine for one worker; Redis-backed at scale.
- **Traces in OpenTelemetry, metrics in `prometheus_client`:** the OTel metrics
  SDK's Prometheus exporter is still pre-release; traces stay standard OTLP.
- **Next:** Phase 9 adds the stored, bias-controlled LLM judge and a benchmark;
  Phase 10 hardening and submission.

### 8. Close (30 s)

"The design is documented before the code, every decision has a reason on paper,
and the system tells you exactly how each report was built. I'd be happy to go
deeper into any part."

---

## Numbers to remember

| | |
|---|---|
| Phases built | 1–8 of 10 |
| Tests | 214 (unit + integration on Postgres, incl. a real MCP server) |
| Architecture decision records | 10 |
| Database tables | 10 |
| API endpoints | 8 research + health and readiness |
| Submit latency | about 50 ms (202 Accepted) |
| Gateway defaults | 16 KB bodies, 30 req/min, 5 submits/min per client |
| Run budget defaults | 12 steps, 15 searches, 40 model calls, 200k tokens, 600 s |
| Worker | heartbeat 10 s, reaper after 60 s, 3 attempts with 10/20/40 s backoff |
| Observability | one trace per run (38 spans on a real ReAct run), metrics on :8000 and :9464, 6 alert rules, 19-panel dashboard |

---

## Be accurate about status

- Traces and metrics are live: a run is one Jaeger trace, and Prometheus and
  Grafana run in the optional `monitoring` profile. Prompts and answers are kept
  out of spans unless `TRACE_CAPTURE_CONTENT=true`.
- `/compare` runs all three architectures, but **scoring is Phase 9**; today it
  closes with a placeholder summary.
- All three architectures finished on real providers (Groq free tier, Tavily)
  with zero invalid citations: A in 131 s, B in 489 s, C in 124 s. Free-tier
  rate limits make real runs take minutes; offline mode is fast and always
  works.

---

## Questions and answers

**Why not FastAPI `BackgroundTasks` or Celery?**
Background tasks live in the API process: a restart loses runs, and workers can't
scale separately. Celery adds a broker. A Postgres table with `SKIP LOCKED` is
durable, transactional with the run, and safe across many workers.

**How do you know the three architectures are really different?**
The wiring differs: who decides the next step (model, plan, critic). Tests assert
each graph's edges, and the API draws each graph from code.

**How do you stop made-up citations?**
Notes must quote the page verbatim or they're dropped; after synthesis, any `[n]`
that isn't a source this run retrieved is removed and counted; the result shows
`invalid: 0`.

**What happens when a provider is down?**
Retries with backoff for transient errors, then the next provider, then the
circuit breaker skips it for 30 s. If none is left, the run fails with
`provider_unavailable` and keeps its trace. Client errors fail fast.

**What if a worker crashes mid-run?**
Its heartbeat stops; after 60 s the reaper requeues the job and the run; another
worker continues, step numbers continue, after the last attempt it fails with
`worker_lost`.

**How do you see what a run did?**
Three views of the same facts. `/trace` rebuilds the step tree from SQL. Jaeger
shows it as one OpenTelemetry trace: the API stores the `traceparent` on the job
and the worker continues it as a consumer span. Prometheus metrics with a Grafana
dashboard and alert rules cover health across runs (failure rate, queue backlog,
open breakers, fallback rate, submit latency).

**How do you control cost?**
Per-run budgets (calls, tokens, searches, time), cheaper models for high-volume
roles, economy mode near the end of a budget, search caching, and a token-per-minute
limiter for free tiers.

**How is the LLM judge going to avoid bias?** (Phase 9)
Different model family from the writers (enforced by the routing policy), both
orders with names hidden, inconsistent verdicts become ties, and it's combined
with deterministic metrics.

**What about prompt injection from web pages?**
Pages are fenced as data, fake delimiter tags are stripped, tools are allowlisted
per architecture, the SSRF guard blocks internal addresses, and the input
guardrail flags injection-looking queries.

**How would this scale to many concurrent runs?**
More workers (the queue is safe across them), shared rate limits and breakers in
Redis, PgBouncer, and a broker if Postgres becomes the bottleneck.

**Why LangGraph, and why not its prebuilt agent?**
The prebuilt agent would make all three the same loop. Custom graphs make the
structure explicit and testable. LangChain gives maintained model integrations;
routing, breakers and budgets stay ours because LangChain doesn't provide them.

**What does MCP do here?**
Allowlisted MCP servers can give agent A extra tools without code changes; their
output is fenced like web text. Exposing the platform itself as an MCP server is
planned for Phase 10.

**How did you use AI tools?**
The brief allows them. I used an AI coding assistant for implementation, and made
the design decisions, reviewed the output, and verified it with tests and real
runs. The stories above are things that review and testing caught.

**What would you do with another week?**
Finish the evaluation and benchmark, an end-to-end CI
test, live progress over server-sent events, and checkpoint-based resume so a
retried run continues from its last graph node.
