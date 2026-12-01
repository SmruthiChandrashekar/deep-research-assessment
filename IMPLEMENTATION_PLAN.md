# Agentic Deep Research Platform: 10-Phase Implementation Plan

**Assessment:** RVAI Global, Backend / AI Engineering Intern (take-home)
**Stack:** Python 3.12 · FastAPI · PostgreSQL 16 · SQLAlchemy 2.0 (async) · Alembic · LangGraph · LangChain · OpenTelemetry · uv
**Time box:** 5–7 days from receipt

## Progress

| Phase | Status | Notes |
|---|---|---|
| 1 Discovery and clarifying questions | Done | Email drafted in `docs/clarifications.md`; send it and log answers |
| 2 System architecture and design | Done | ADRs 001–009 (010 added in Phase 4); contracts with unit tests |
| 3 Project foundation | Done | Verified with `docker compose up`: all services healthy, `/ready` follows the DB, 57 tests pass |
| 4 Data model and persistence | Done | 10 tables, migration `0001` (round-trip and drift checked), repositories, recorder, seed; compose runs migrations before api/worker; 88 tests pass |
| 5 API, gateway layer, orchestrator, worker | Done | All 8 endpoints, gateway middleware, guardrails, orchestrator, queue worker with reaper; placeholder LangGraph graphs run end to end; 145 tests; verified with curl in Docker |
| 6 AI gateway and tool layer | Done | LangChain gateway (routing, retry, fallback, breakers, budgets, recording), search/fetch/verified notes, MCP tools, offline fake model; 184 tests; `make smoke` exercises the chain |
| 7 Agent architectures (LangGraph) | Done | Three real graphs (A cycle, B `Send` fan-out, C critic loop) with shared synthesizer and citation validation; 208 tests; all three verified on real Groq + Tavily with 0 invented citations |
| 8 Observability and monitoring | Done | One trace per run across API and worker in Jaeger (OTLP/HTTP), GenAI span attributes, Prometheus `/metrics` on both processes, monitoring profile with alerts and a Grafana dashboard; 214 tests; verified with a real run |
| 9 Evaluation and comparison | Done | Measured metrics + pairwise judge (both orders, blind, other family), stored per run with rationale and winner; sequential comparisons and per-model quota fallback found by real runs; 228 tests; one real comparison measured (critique 90.0 beat react 51.3, consistent in both orders); full 10-query benchmark pending quota |
| 10 Hardening, docs, Postman, MCP server, submission | Done | MCP server (HTTP + stdio), secret redaction, e2e suite + curl/PowerShell scripts + CI e2e job with newman, Postman with tests and examples; 247 tests, 89% coverage; fresh-copy check passes end to end |

---

## 0. How this plan maps to the grading rubric

The brief states what is graded: *"whether you can design, compare, and reason about agent architectures under real engineering constraints, and whether you ask the right clarifying questions."* Each phase below is aimed at one or more weighted criteria.

| Criterion | Weight | Phases that earn it | What gets you top marks |
|---|---|---|---|
| System design & API contract | 20% | 2, 3, 5 | Durable job queue (not just `BackgroundTasks`), API gateway layer, run orchestrator, 202 + polling contract, RFC 7807 errors |
| Agent architecture design | 25% | 2, 7 | Three LangGraph graphs with **different control flow**, not different prompts; shared tools, router and budgets |
| Research quality & evaluation | 20% | 6, 7, 9 | Evidence notes, citation validation, hybrid deterministic + LLM-judge scoring **stored in DB**, benchmark table |
| Observability | 15% | 3, 8 | One connected OTel trace per run (API → queue → worker → graph nodes → LLM/tool spans), metrics, SLOs |
| Code quality & persistence | 10% | 3, 4, 10 | Deliberate schema, migrations, indexes, strict typing, tests, CI |
| Documentation & judgment | 10% | 1, 2, 10 | Clarifying questions sent on Day 1, ASSUMPTIONS.md, ADRs, tradeoff tables backed by measured data |

### Timeline at a glance

| Day | Phases |
|---|---|
| Day 1 | 1 Discovery · 2 Architecture · 3 Foundation |
| Day 2 | 4 Data model · 5 API, gateway layer, orchestrator, worker |
| Day 3 | 6 AI gateway and tools · start 7 (Architecture A) |
| Day 4 | 7 Architectures B and C |
| Day 5 | 8 Observability · 9 Evaluation |
| Day 6 | 9 Benchmark run · 10 Hardening, tests, docs, Postman |
| Day 7 | Buffer, MCP server if time allows, demo rehearsal, submit |

---

## Target architecture

```mermaid
flowchart LR
    C[curl / Postman] --> GW
    MC[MCP client] --> GW
    subgraph API [API process]
        GW[API gateway layer<br/>request ID · auth · rate limit · idempotency] --> IG[Input guardrails]
        IG --> REST[REST routes] & MCPS[MCP server]
        REST & MCPS --> SVC[Research services]
    end
    SVC -->|insert run + job, traceparent| PG[(PostgreSQL)]
    W[Worker] -->|claim: FOR UPDATE SKIP LOCKED| PG
    W --> ORCH[Run orchestrator<br/>state machine · deadline · output guardrails]
    ORCH --> G{LangGraph graph}
    G --> A[A: ReAct cycle]
    G --> B[B: plan → Send fan-out]
    G --> R[C: critique loop]
    A & B & R --> AIGW[AI gateway<br/>model router · breakers · fallbacks]
    A & B & R --> TOOLS[Tool registry<br/>search · fetch · MCP tools]
    AIGW --> LLM[(LangChain chat models<br/>Groq · Gemini · OpenRouter · fake)]
    TOOLS --> S[(Tavily / DuckDuckGo)]
    TOOLS --> EXT[(Allowlisted MCP servers)]
    A & B & R -->|steps, sources, plans, report| PG
    W --> EV[Evaluator job] -->|scores + winner| PG
    API & W -->|OTLP spans, /metrics| OBS[Jaeger · Prometheus]
```

Key design decisions (each has an ADR in `docs/adr/`):

1. **Postgres-backed job queue with a separate worker process** instead of FastAPI `BackgroundTasks` (ADR 001). `BackgroundTasks` runs inside the API process: a restart loses in-flight runs, long work slows the API, and workers can't scale separately. A `jobs` table claimed with `FOR UPDATE SKIP LOCKED` is durable and horizontally scalable, and needs no infrastructure beyond Postgres.
2. **One trace per run** (ADR 002): the API stores the W3C `traceparent` on the job row and the worker continues it, so Jaeger shows a single tree from submit to final report.
3. **LangGraph for the architectures, LangChain for integrations** (ADR 009): each architecture is its own `StateGraph` (a cycle, a `Send` fan-out, a critic loop), so the structural difference is visible in the graph. LangChain supplies chat models, tool calling, structured output and MCP adapters.
4. **A common `ResearchArchitecture` interface** with shared tools, router, budgets and synthesizer, so the three differ only in control flow. That keeps the comparison fair.
5. **AI gateway with a model router** (ADR 003): callers name a role (planner, worker, notes, critic, synthesizer, judge); the router picks the models, with economy mode near the end of a budget and a judge from a different model family.
6. **Fallback providers with circuit breakers**: each role has an ordered provider chain built with `with_fallbacks`; a breaker per provider skips a failing one for 30 s.
7. **API gateway layer** as in-process middleware (ADR 007): request IDs, optional API-key auth, per-client rate limiting, body-size limit, idempotency keys, one error format.
8. **Layered guardrails** (ADR 006) at input, runtime and output, each returning allow / flag / redact / block.
9. **Run orchestrator** that alone owns the run lifecycle and validated state transitions; architectures plug in as strategies.
10. **Monitoring beyond traces**: Prometheus metrics at `/metrics`, JSON logs correlated by `trace_id` and `run_id`, documented SLOs and alert rules.
11. **Model Context Protocol** (ADR 008) in both directions: an MCP-compatible tool registry (via `langchain-mcp-adapters`) and the platform exposed as an MCP server over the same services as REST.

### AI system design building blocks

| Building block | What it does here | Designed in | Built in |
|---|---|---|---|
| API gateway | Request ID, auth, rate limit, size limit, idempotency, RFC 7807 errors | `docs/ARCHITECTURE.md` §4, ADR 007 | Phase 5 |
| Guardrails | Input hygiene and injection flagging; budgets, tool allowlist, SSRF, source fencing; report schema and citation checks | §8, ADR 006 | Phases 5–7 (pipeline in Phase 2) |
| Run orchestrator | Validated state machine, deadline, cancellation, output guardrails, persistence, evaluation trigger | §6 | Phase 5 (state machine in Phase 2) |
| Agent orchestration | LangGraph `StateGraph` per architecture; diagrams generated from code; `recursion_limit` as a hard stop | `docs/ARCHITECTURES.md` §6, ADR 009 | Phase 7 |
| Model router | Role-based model choice, economy mode near budget end, judge-independence check | §7.1, ADR 003 | Phase 6 (policy in Phase 2) |
| Fallback providers | LangChain `with_retry` + `with_fallbacks` over routed targets, circuit breakers, search fallback, fake providers | §7.2, ADR 003/004/009 | Phase 6 (breaker in Phase 2) |
| Model and tool integrations | LangChain chat models (Groq, Gemini, OpenRouter, fake), `with_structured_output`, `InMemoryRateLimiter`, tools as `StructuredTool`s, a callback handler for steps and spans | §7, ADR 009 | Phase 6 |
| Observability and monitoring | One trace per run; metrics catalogue; correlated logs; SLOs; alerts; optional Prometheus + Grafana | §9, ADR 002 | Phase 8 (JSON logs in Phase 3) |
| MCP (outbound) | Tool registry in MCP's shape; native and MCP providers; server allowlist; MCP output fenced | §16, ADR 008 | Phase 6 (registry in Phase 2) |
| MCP (inbound) | `FastMCP` server at `/mcp` and over stdio: start, status, result, compare, list; report and trace resources | §16, ADR 008 | Phase 10 (after graded work) |

---

## Phase 1: Discovery, clarifying questions and assumptions ✅

**Goal:** Show judgment before writing code. The rubric explicitly grades "the clarifying questions asked before/while building".

**Tasks**
- Break the brief into a requirements matrix (`docs/REQUIREMENTS.md`): every "must" gets an ID (R, D, C), and our own non-functional requirements get N IDs. Later phases reference those IDs.
- **Email the recruiter on Day 1** with 8 focused questions, saying you're proceeding on documented assumptions meanwhile (the brief says not to wait):
  1. Will reviewers run the project with their own API keys? *(Assumption: support both, with offline `fake` providers.)*
  2. Must in-flight runs survive a restart, or is in-process `BackgroundTasks` acceptable? *(Assumption: durable queue.)*
  3. Target time or cost per run? *(Assumption: 2–5 minutes, at most 40 LLM calls, configurable.)*
  4. Should `/compare` run architectures in parallel or sequentially? *(Assumption: parallel, with per-provider rate limiting.)*
  5. Is polling enough, or is push (webhook/SSE) wanted? *(Assumption: polling.)*
  6. Markdown, JSON or both for the report? *(Assumption: structured JSON, Markdown rendered from it.)*
  7. Is authentication in scope? *(Assumption: optional API-key check at the gateway layer, off by default.)*
  8. Are there content rules for queries? *(Assumption: guardrails for hygiene, prompt injection and citation validity; no topic-based refusals.)*
- Create `docs/ASSUMPTIONS.md` with a table: *Ambiguity → Assumption → Why → Impact if wrong*, and keep it current.

**Deliverables:** `REQUIREMENTS.md`, `ASSUMPTIONS.md`, `clarifications.md` (email and answers log).
**Exit criteria:** Every requirement has an ID and an owner phase, and every ambiguity has a written assumption.
**Interview talking point:** "I separated reversible decisions, which I made and documented, from consequential ones, which I flagged in writing on day one."

---

## Phase 2: System architecture and design documents ✅

**Goal:** Lock the design before building, so the code follows a plan the reviewer can read.

**Tasks**
- `docs/ARCHITECTURE.md`: component diagram (API gateway layer, run orchestrator, AI gateway with router and fallback, guardrails, observability, MCP), request lifecycle, and the run state machine. Statuses use the brief's exact names, with a separate `phase` field while running:
  ```
  queued → planning → running → done
     ↘︎         ↘︎         ↘︎
            failed / cancelled          (worker lost: planning/running → queued)
  phase while running: researching | replanning | critiquing | synthesizing
  ```
- ADRs 001–009: job queue, OpenTelemetry observability, AI gateway with router and fallback, search provider, evaluation method, layered guardrails, in-process API gateway, MCP, LangGraph and LangChain.
- `docs/ARCHITECTURES.md`: the **three architectures**, whose control flow differs structurally:

| | A. ReAct single agent | B. Planner + parallel workers | C. Draft-critique-revise |
|---|---|---|---|
| Who decides the next step | The LLM, every turn (tool calling) | A plan fixed up front | A critic judging a whole draft |
| LangGraph shape | `agent ⇄ tools` cycle | `plan` → `Send` × N → `worker` → `gap_check` | `draft → critique` loop through `research → revise` |
| Parallelism | None | `Send` branches run in parallel, capped by `WORKER_FANOUT` | Follow-up searches per critique round |
| Stops when | The agent calls `finish` or the budget is spent | All workers return | Critic score reaches the threshold or max rounds |
| Expected profile | Cheapest, adaptive, can loop | Fastest, broadest, most tokens | Slowest, best grounded, most LLM calls |

- Shared contracts in code: `ResearchArchitecture` (`name`, `description`, `control_flow`, `model_roles`, `allowed_tools`, `build_graph(ctx)`, `run(ctx)`), `RunContext`, `Budget`/`BudgetTracker`, `ModelGateway.chat_model(role)`.
- Pure-logic modules with unit tests: run state machine, budget tracker, routing policy, circuit breaker, guardrail pipeline, tool registry, report model.

**Deliverables:** `ARCHITECTURE.md`, `ARCHITECTURES.md`, nine ADRs, contract modules with tests.
**Exit criteria:** You can explain the whole system on one diagram in 2 minutes.
**Interview talking point:** "The three architectures share tools, router and budgets and differ only in their graph, so the comparison isolates the architecture rather than the tooling."

---

## Phase 3: Project foundation and developer experience ✅

**Goal:** A production-shaped skeleton where one command starts everything.

**Repository layout** (✅ exists now, ◻ arrives in a later phase)
```
app/
  main.py               ✅ app factory, lifespan (middleware added in Phase 5)
  api/                  ✅ health.py · ◻ research.py, compare.py, errors.py (5)
  core/                 ✅ config.py, logging.py, context.py · ◻ telemetry.py (8)
  db/                   ✅ session.py, models.py, repositories/
  domain/               ✅ run_state.py, report.py, enums.py, urls.py
  agents/               ✅ base.py, recorder.py · ◻ registry.py, react.py, plan_parallel.py, critique.py, prompts/ (7)
  llm/                  ✅ routing.py, circuit_breaker.py · ◻ gateway.py, providers.py, callbacks.py (6)
  guardrails/           ✅ base.py · ◻ input.py (5), runtime.py (6), output.py (7)
  tools/                ✅ base.py · ◻ search.py, fetch.py, notes.py, mcp.py (6)
  gateway/              ◻ request ID, auth, rate limit, idempotency middleware (5)
  orchestrator/         ◻ run orchestrator (5)
  services/             ◻ research and comparison services (5)
  evaluation/           ◻ metrics.py, judge.py, comparator.py (9)
  mcp_server/           ◻ FastMCP server (10)
  worker/               ✅ main.py skeleton · ◻ queue.py, reaper.py, handlers.py (5)
migrations/             ✅ Alembic (async env, 0001 initial schema)
tests/                  ✅ unit/, integration/ · ◻ e2e/ (10)
scripts/                ✅ dev.ps1, seed.py · ◻ e2e.sh, benchmark.py
postman/                ◻ collection + environment (10)
docs/                   ✅ ARCHITECTURE, ARCHITECTURES, REQUIREMENTS, ASSUMPTIONS, clarifications, adr/ · ◻ EVALUATION, AI_USAGE
.github/workflows/      ✅ ci.yml
Dockerfile · docker-compose.yml · Makefile · pyproject.toml · uv.lock · alembic.ini · .env.example · .pre-commit-config.yaml   ✅
```

**What was built**
- `uv` with `pyproject.toml` and a committed `uv.lock` (LangGraph, LangChain integrations included); Python 3.12.
- `ruff` (lint and format), `mypy --strict` on `app/`, `pytest` with `pytest-asyncio`, `pre-commit` with ruff and gitleaks.
- `docker-compose.yml`: `postgres:16` (host port **5433**, overridable with `POSTGRES_HOST_PORT`, to avoid a locally installed PostgreSQL), `jaegertracing/all-in-one`, `api`, `worker`, with health checks. Without a `.env`, compose runs the fake providers, so the stack starts with no keys.
- Typed settings (`pydantic-settings`) with secrets as `SecretStr`. The API needs only the database; the worker refuses to start if a selected provider's key is missing (blank counts as missing).
- JSON logging with `request_id`, `run_id`, `trace_id` and `span_id` on every line.
- `GET /health` (liveness) and `GET /ready` (database check, 503 when down).
- Worker skeleton: key check, wait for database, clean shutdown on SIGTERM.
- `Makefile` targets (`install`, `up`, `down`, `logs`, `ps`, `api`, `worker`, `lint`, `format`, `typecheck`, `test`, `test-integration`, `check`) mirrored by `scripts/dev.ps1` for Windows. Later phases add `migrate`, `e2e`, `benchmark`.
- GitHub Actions: lint, strict types, all tests against a Postgres service, gitleaks.

**Deliverables:** A running skeleton with `/health` and `/ready`.
**Exit criteria (met):** `docker compose up` brings up all four services healthy; `/ready` returns 503 when the DB is stopped and 200 when it returns; 57 tests pass including the DB integration test; lint, types and pre-commit are clean.

---

## Phase 4: Data model and persistence ✅

**Goal:** The deliberate schema the brief asks for in §3.1: every plan, step, source and report is queryable afterwards.

**What was built:** `app/db/models.py` (10 tables, naming convention for every constraint and index), `migrations/versions/0001_initial_schema.py` (autogenerated, then hand-reviewed), `app/db/repositories/` (runs, plans, steps, sources, reports, guardrail events, comparisons, jobs), `app/agents/recorder.py`, `app/domain/enums.py`, `app/domain/urls.py`, `scripts/seed.py`, and a one-shot `migrate` compose service. Decisions found during the build:
- **Enums as strings with named CHECK constraints** instead of native PostgreSQL enums, so adding a value is an ordinary migration (ADR 010).
- **The circular FK** between `comparisons.winner_run_id` and `research_runs.comparison_id`: autogenerate put it inside `CREATE TABLE`, where `use_alter` FKs are silently skipped. It is now an explicit `create_foreign_key` after both tables exist.
- **Steps are written twice**: inserted as `running` at the start, completed at the end. Children finish before their parent, so the parent row must exist first for the foreign key; `/trace` can also show work in progress.
- **Retry-safe step numbering**: `RunRecorder.open` continues `seq` after the highest stored number and records the `attempt`, so earlier attempts are kept.
- **Integration tests use their own `<db>_test` database**, created and migrated automatically, truncated before each test.

**Schema (SQLAlchemy 2.0 typed models + Alembic migrations)**

| Table | Key columns | Notes |
|---|---|---|
| `research_queries` | id (UUID), text, created_at | One user query, reused by single runs and comparisons |
| `research_runs` | id, query_id FK, architecture, status (enum: queued, planning, running, done, failed, cancelled), phase (enum, nullable), budget JSONB, usage JSONB (tokens, llm_calls, searches, est_cost), error JSONB (code + message), trace_id, idempotency_key UNIQUE, comparison_id FK NULL, attempt, created_at, updated_at, started_at, finished_at | Indexes on `(status, created_at)`, `query_id`, `comparison_id`. Heartbeats live on `jobs` |
| `research_plans` | id, run_id FK, version INT, content JSONB, reason, created_at | **Versioned**, so re-planning (B and C) is visible over time |
| `research_steps` | id, run_id FK, parent_step_id FK NULL, attempt, seq, step_type (enum: node, plan, worker, search, fetch, llm_call, tool_call, critique, revise, synthesize, guardrail), name, node (LangGraph node name), input JSONB, output JSONB, status (running, ok, error), error, model, latency_ms, tokens_in, tokens_out, span_id, started_at, finished_at | Self-referencing tree: B's workers nest their calls. Unique `(run_id, seq)` |
| `sources` | id, run_id FK, url, normalized_url, domain, title, snippet, content_excerpt, content_hash, retrieved_at, cited BOOL, citation_number | Unique `(run_id, normalized_url)` for dedup |
| `reports` | id, run_id FK UNIQUE, title, structured JSONB (the `ResearchReport` model), markdown, citation_stats JSONB, created_at | JSON is canonical; Markdown is rendered from it |
| `guardrail_events` | id, run_id FK NULL, request_id, stage, guardrail, action, reason, created_at | Input events may come before a run exists |
| `comparisons` | id, query_id FK, status, winner_run_id FK NULL, summary, created_at, finished_at | |
| `evaluations` | id, comparison_id FK, run_id FK, metrics JSONB, judge_scores JSONB, judge_model, judge_prompt_version, rationale, overall_score, rank | The stored judgment the brief requires |
| `jobs` | id, type (run_research, evaluate_comparison), payload JSONB, status, attempts, max_attempts, run_after, locked_by, locked_at, heartbeat_at, traceparent, last_error, created_at, updated_at | The queue; partial indexes for the claim query (`status = 'queued'`) and the reaper (`status = 'running'`) |

**Tasks**
- Enums for statuses, phases and step types reuse `app/domain/`; stored as strings with named CHECK constraints (ADR 010); `ON DELETE CASCADE` from queries and runs to their children.
- Alembic with an async `env.py`; `migrations/` and `alembic.ini` in the Docker image; a one-shot `migrate` compose service runs `alembic upgrade head` before api and worker start; `make migrate` / `migration` / `seed` (and the same in `dev.ps1`).
- Repositories (module functions taking an `AsyncSession`, caller controls the transaction) so agents and routes never build queries. Run status changes only through `runs.transition`, which locks the row and enforces the state machine.
- `RunRecorder` (`app/agents/recorder.py`): one call records a step row **and** opens a span. The parent step comes from a `ContextVar`, so steps inside parallel LangGraph branches get the right parent. Each write uses its own short session. Recording failures are logged, never fatal; long strings are truncated.
- Hand-review the autogenerated migration (enums, indexes, ON DELETE, circular FK). Seed script for demo data.

**Deliverables:** Models, migration `0001`, repositories, recorder, seed script, integration tests against a dedicated test database.
**Exit criteria (met):** upgrade and downgrade round-trip and `alembic check` reports no drift; 26 integration tests pass (repositories, constraints, cascades, concurrent re-plans, parallel step nesting, retries, seed); `docker compose up` migrates before the api and worker start.
**Interview talking point:** "Steps form a tree, not a flat log, so the parallel workers' sub-traces are reconstructable from SQL alone, even without the tracing backend."

---

## Phase 5: API, gateway layer, orchestrator and worker ✅

**What was built:** `app/gateway/` (request ID, body limit, API-key auth, token-bucket rate limits), `app/api/errors.py` (RFC 7807 everywhere), `app/api/research.py` (all 8 routes), `app/schemas/research.py`, `app/services/` (research, comparisons), `app/guardrails/input.py` and `output.py`, `app/orchestrator/` (run orchestrator), `app/worker/` (queue, worker, reaper, entrypoint), and `app/agents/registry.py` with **placeholder LangGraph graphs** (`app/agents/placeholders.py`) that already have each architecture's real shape (A's cycle, B's `Send` fan-out, C's critique loop) but stub node bodies that make no model or search calls and say so in the report. Phase 7 replaces the node bodies; nothing that reads the registry changes. Decisions found during the build:
- **Cancellation without a new column:** the API moves the run to `cancelled`; the orchestrator's watcher polls status every `CANCEL_POLL_SECONDS` and cancels the graph task. Any later status write from the graph fails the state machine check, so cancellation always wins.
- **Deadline with `asyncio.wait_for`,** which cancels the graph task itself. `asyncio.timeout` around an `await` of a separate task would leave the graph running.
- **Errors inside the graph fail the run without retrying** (deterministic failures should not burn attempts); infrastructure errors propagate and the job retries with backoff (10 s, 20 s, 40 s).
- **Body limit buffers small bodies** instead of raising mid-stream, because FastAPI turns errors raised while reading a body into a 400.
- **`eager_defaults` on all models:** server-set columns like `updated_at` are fetched with `RETURNING`; otherwise reading them after a write triggers a lazy load, which async SQLAlchemy forbids.
- **Idempotency** uses the unique `idempotency_key` on runs; a race between two identical keys is resolved by reading the winner (`Idempotent-Replay: true` header).
- **Evaluation is a placeholder** that closes the comparison with a clear summary until Phase 9.

**Goal:** Submission returns in milliseconds and research runs durably in the background (the brief's §2 and §3.3).

**API contract**

| Method | Route | Behaviour |
|---|---|---|
| POST | `/research/query` | Body: `{ "query": str (5–2000 chars), "architecture": "react" \| "plan_parallel" \| "critique" (optional), "budget": {...} (optional) }`. Validates, runs input guardrails, persists query, run and job **in one transaction**, returns **202** with `{run_id, status, links}` and a `Location` header. Supports `Idempotency-Key`. |
| GET | `/research/{id}/status` | `{status, phase, progress: {steps_completed, searches, llm_calls}, created_at, updated_at, error?}` |
| GET | `/research/{id}/result` | **200** with report, sources and architecture when `done`; **202** while running; **409** with problem details if `failed` or `cancelled` |
| GET | `/research/{id}/trace` | Step tree from the DB, plan versions, guardrail events, `trace_id` and a Jaeger deep link |
| GET | `/research/architectures` | Name, description, control flow, model roles, default budget, and the graph's Mermaid diagram from `draw_mermaid()` |
| POST | `/research/compare` | One comparison and one run per architecture, enqueued; returns 202 with `comparison_id` and `run_ids` |
| GET | `/research/compare/{id}` | Per-run status, then evaluations and the winner once scored |
| POST | `/research/{id}/cancel` | Cooperative cancellation, checked at the start of every graph node |

**Tasks**
- **API gateway layer** (`app/gateway/`), middleware in this order: request ID, 16 KB body limit, optional `X-API-Key` (`API_KEYS`), per-client token-bucket rate limiting (stricter on `POST`), idempotency keys, RFC 7807 error mapping. Unknown architecture → 422; unknown id → 404.
- **Input guardrails:** `query_hygiene` (block) and `prompt_injection_heuristic` (flag) after schema validation and before any write; events saved to `guardrail_events`.
- **Research services** (`app/services/`): the only place routes (and later the MCP server) touch the database.
- **Run orchestrator** (`app/orchestrator/`): the only code that changes run status, always through `ensure_transition`. Builds the `RunContext`, compiles the architecture's graph, invokes it with `ainvoke(..., config={"callbacks": [...], "recursion_limit": ...})` inside `asyncio.timeout(deadline)`, runs output guardrails, saves the report. A timeout becomes `failed` with `deadline_exceeded`; partial steps stay.
- **Worker** (`app/worker/`): claim with `UPDATE jobs ... WHERE id = (SELECT id FROM jobs WHERE status='queued' AND run_after<=now() ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *`; up to `WORKER_CONCURRENCY` jobs at once; heartbeat every 10 s; retry with exponential backoff up to `max_attempts`; a **reaper** requeues jobs whose heartbeat is older than 60 s; SIGTERM stops claiming and lets in-flight jobs finish. Optional `LISTEN/NOTIFY` to cut pickup delay.
- Everything async end to end: LangChain `ainvoke`/`astream`, `httpx.AsyncClient`; sync libraries wrapped in `asyncio.to_thread`.
- When the last run of a comparison finishes, lock the comparison row, confirm all runs are terminal, and enqueue `evaluate_comparison`.

**Deliverables:** All endpoints, gateway middleware, services, orchestrator, worker, reaper, OpenAPI docs at `/docs` with examples.
**Exit criteria:** POST returns in under 100 ms; killing the worker mid-run and restarting it requeues or fails the run cleanly with no orphaned `running` rows; rate limit returns 429 with `Retry-After`.
**Interview talking point:** "I chose `SKIP LOCKED` over `BackgroundTasks` for durability and independent scaling. Moving to a broker later only changes `queue.py`."

---

## Phase 6: AI gateway and tool layer ✅

**What was built:** `app/llm/` (`models.py` policy from settings and model factory, `gateway.py` routed chain, `callbacks.py` recording handler, `errors.py` retry classification, `fake.py` offline model, `schema_example.py`), `app/tools/` (`search.py`, `fetch.py`, `notes.py`, `research_tools.py`, `mcp.py`, `fake_web.py`), `app/guardrails/runtime.py` (source fencing), `app/runtime.py` (per-process runtime, per-run view), and `scripts/tool_smoke.py`. The worker builds the runtime at startup and every run gets a real gateway and tools. Decisions found during the build:
- **Retries and fallback stay LangChain primitives, with our classification.** `with_retry` takes a predicate (`is_retryable`), but `with_fallbacks` only takes exception types, so a small wrapper turns an exhausted target into `ProviderUnavailable`, and the chain falls back only on that. Client errors (400, auth) therefore fail fast instead of being repeated on another provider.
- **The fake model goes through the real paths.** It implements `bind_tools`, and answers the forced tool call that `with_structured_output` makes with values built from the JSON Schema, quoting sentences from the fenced source text, so offline evidence notes pass the verbatim-quote check.
- **Budget enforcement in the callback** (`on_chat_model_start`, `raise_error=True`), so even raw `chat_model(role)` use from graph nodes cannot overspend.
- **Notes are verified, not trusted:** a note whose quote is not in the page is dropped and the drop is recorded as a `guardrail.quote_check` step.
- **Recorder gained `begin`/`end`** alongside `step()`, because callbacks receive separate start and end events.
- **Fallback chain composition:** the primary `LLM_PROVIDER`, then every other provider with a key; the fake provider is never a silent fallback for a real one. The worker exits with code 4 if the judge would share the writers' model family.
- **MCP test uses a real stdio server** (`tests/fixtures/mcp_echo_server.py`) whose output contains a fake `</source>` tag, proving the fencing; it is in the integration group because each call starts the server process.

**Goal:** Reliable, rate-limit-aware, cost-accounted models and tools that every architecture shares.

**AI gateway (`app/llm/`, built on LangChain)**
- `ModelGateway.chat_model(role)`: the router (`routing.py`, from Phase 2) returns ordered targets, skipping providers whose breaker is open and switching `worker`/`notes` to economy models below 20% budget. Each target becomes a LangChain model: `ChatGroq`, `ChatGoogleGenerativeAI`, `ChatOpenAI` pointed at OpenRouter, or a fake chat model (deterministic, for tests and keyless demos), each with an `InMemoryRateLimiter`. The chain is `primary.with_retry(...).with_fallbacks([fallback.with_retry(...)])`. Check each provider's current free-tier models and limits before choosing defaults.
- Retries only for retryable errors (429, timeouts, connection errors, 5xx); client errors (4xx except 429) fail fast and never trigger a fallback.
- Structured output with `with_structured_output(PydanticModel)` and one repair retry on validation failure.
- **Callback handler** (`callbacks.py`, a LangChain `AsyncCallbackHandler`): every model and tool call becomes a step row and an `llm.chat` / `tool.*` span with `gen_ai.*` attributes and `router.role`, `router.fallback_used`, `router.economy`; it updates token and cost usage and reports success or failure to the provider's circuit breaker.
- Prompts as versioned files (`app/agents/prompts/*.md` with a `PROMPT_VERSION`) so evaluations reference the exact prompt.

**Tools (`app/tools/`)**
- Native tools registered in the `ToolRegistry` (from Phase 2) and exposed to graphs as LangChain `StructuredTool`s: `web_search`, `read_source`, `finish`.
- Search: Tavily primary, DuckDuckGo (`ddgs`, via `asyncio.to_thread`) fallback, fake for tests; results normalized to `{url, title, snippet}`, cached per query string.
- Fetch: `httpx` plus `trafilatura`, size and time caps, non-HTML handling.
- **Runtime guardrails:** `tool_allowlist`, `ssrf_guard` (http(s) only, public IPs only, redirects re-checked), `source_fencing` (`<source id=…>` delimiters; text is data, never instructions), `repeat_action`, and budget checks before every model call and search.
- URL normalization (strip `utm_*` and fragments, lowercase host) and content-hash dedup.
- **Evidence notes:** pages become short, query-relevant notes with a verbatim quote and `source_id`; all architectures synthesize from notes.
- **MCP tools:** `McpToolProvider` uses `langchain-mcp-adapters` (`MultiServerMCPClient`) for servers in `MCP_SERVERS`, registered in the same registry and allowlist. A good first server is the official fetch server (`mcp-server-fetch`); its output goes through the same SSRF policy and fencing. Each call is a `tool.mcp.call` span; one breaker per server.

**Deliverables:** Gateway, providers, callback handler, tools, MCP provider, unit tests (`respx` for HTTP, fake chat models), and `python -m scripts.tool_smoke "query"`.
**Exit criteria:** Simulated 429s and outages fall back without failing the run; an open breaker skips its provider; the fake providers run the whole pipeline offline; every model and tool call produces a step row.

---

## Phase 7: The three agent architectures (LangGraph) ✅

**Goal:** Three structurally distinct, defensible graphs behind one interface and registry. This is the 25% criterion, so it gets the most care.

**What was built:** `app/agents/react.py`, `plan_parallel.py`, `critique.py` (one `StateGraph` each), `common.py` (graph base class, shared state, gathering, the shared synthesizer), `citations.py` (citation validation), `prompts.py` (versioned), the registry swap (placeholders deleted), and orchestrator changes: citation validation and cited-source marking at the output stage, `all_workers_failed` mapping, options from settings. Graph shapes are asserted by tests and served by `/research/architectures` as Mermaid generated from code. The final shapes and shared behaviour are documented in `docs/ARCHITECTURES.md` §6.

**Verified on real providers** (Groq `openai/gpt-oss-120b` and `-20b`, Tavily; query "How do heat pumps perform in cold climates?"). A's final run used `gpt-oss-120b` for every role because the day's 200,000-token cap for `-20b` had been spent on earlier runs; Groq counts that cap per model.

| Architecture | Result | Time | Citations (valid / invalid) | Distinct sources cited | LLM calls | Searches |
|---|---|---|---|---|---|---|
| B · plan_parallel | done | 489 s | 38 / 0 | 16 | 26 | 10 |
| C · critique | done (critic scored the first draft 8/10) | 124 s | 16 / 0 | 4 | 7 | 3 |
| A · react | done (finish refused once at 1 source; ended on 2) | 131 s | 5 / 0 | 2 | 10 | 2 |

**Found by running against real providers, and fixed:**
- **Default model names were retired.** Groq's Llama defaults and `gemini-2.0-flash`/`2.5-flash` returned 404 for the account; defaults are now `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `gemini-3.5-flash`, and model families are inferred from the model id (gpt-oss is not Llama), which the judge-independence check depends on.
- **gpt-oss ignored forced tool calls** (`400 tool_use_failed`), which LangChain's default structured output relies on. Groq now uses native JSON-schema output (`GROQ_STRUCTURED_METHOD`), and `tool_use_failed` is retryable.
- **A model echoed the JSON Schema back,** which parsed silently as "no notes". Model-facing schemas now reject unknown fields (`StrictModel`), so the repair retry kicks in.
- **Free-tier throughput:** Groq limits tokens per minute *per model* (~8,000). Token limits are now kept per model, gpt-oss reasoning is set to low (it spent 1,000–1,900 hidden tokens on simple extraction), page excerpts for notes are 6,000 characters, and the default deadline is 600 s.
- **A broken fallback killed good runs:** a retired Gemini model (404) behind a briefly rate-limited Groq failed the run. Providers that cannot serve the model (401/403/404) are now skipped without retries.
- **The judge could grade its own family:** writers could fall back to Gemini, the judge. Writer fallbacks now exclude the judge's model family.
- **Budget limits blocked the wrong work:** a spent search budget blocked model calls, and parallel workers could all pass the search check at once. Checks are now per limit type, searches reserve their slot, and a budget-limited B ends with a report instead of `all_workers_failed`.
- **Failed pages cost questions their evidence:** gathering now reads on past 404s and login walls (pages under 300 characters skip the notes call).
- **A finished without reading anything** (3 searches, then `finish`, so an uncited report). New guardrail `finish_without_evidence`: `finish` is refused, at most twice, until two sources have given evidence; `finish` now goes through the tools node (new `tools → synthesize` edge).
- **A's prompt outgrew the model:** ReAct's history grows every turn, and one request (8,944 tokens) passed Groq's 8,000 tokens-per-minute cap for `gpt-oss-20b`; the 413 then failed the run. A now compacts its history before each call (`compact_history`: oldest tool results are shortened, search results keep their numbered titles, every tool call keeps its reply, the newest two results stay whole; `react_prompt_tokens`), and a 413 counts as "this provider cannot serve this request", so the chain falls back instead of failing.
- **A was throttled into its deadline:** with ~4,400-token prompts only one call fit in Groq's per-minute window, so each turn waited ~58 s and a 10-turn run hit the 600 s deadline after 6 searches and 2 reads. A now sends 200-character snippets (the full page comes from `read_source`), compacts above 2,500 tokens, and its prompt (`agents-v2`) asks it to read the best one or two results after each search. The limiter's estimate also counted message metadata (usage, hidden reasoning), which over-throttled; it now counts only what is sent.
- **A ended by writing text instead of calling `finish`** (`<final>… no further research is needed</final>`), which used up its nudges and bypassed `finish_without_evidence`, giving a one-source report. Forcing a tool call (`tool_choice`) was tried and rejected: Groq answers a model that still wants to reply in text with `400 tool_use_failed`, which failed the run. Instead a text reply is treated as an implicit finish under the same evidence rule (`agent.text_as_finish` when at least two sources gave evidence), and otherwise the nudge names unread sources to read.
- **A critique loop stop reason is recorded** on every round (`agent.critique_decision`), which is how a typo in an edit that lowered `max_revisions` was caught.

**Shared pieces:** `ResearchArchitecture` protocol, `ArchitectureRegistry` (powers `/architectures`), `RunContext`, a shared typed state (`query`, `notes`, `sources`, `limitations` with `operator.add` reducers, `report`), budget checks at the start of every node (a spent budget routes to synthesis instead of failing), `recursion_limit` from the step budget, and one shared `synthesize` node that produces the `ResearchReport` model (`app/domain/report.py`): title, executive summary, ≥ 2 sections with `[n]` markers, key findings, limitations, open questions, citations (`number`, `source_id`, `url`, `title`).

**Citation validator** (output guardrail): every `[n]` must map to a source this run retrieved; invalid markers are removed and counted in `citation_stats` (valid, invalid, uncited paragraphs).

### A. ReAct single agent (`app/agents/react.py`)
- Graph: `START → agent ⇄ tools → synthesize → END`, with a conditional edge from `agent` (tool call → `tools`; `finish` or budget → `synthesize`).
- State adds `messages` with the `add_messages` reducer; the model is `chat_model("worker").bind_tools([web_search, read_source, finish])`.
- Planning is implicit: the first action is saved as plan v1.
- Guardrails: repeated-search detection, prompt compaction above `react_prompt_tokens` (built in Phase 7), step cap, `finish_without_evidence`.
- **Tradeoff:** lowest overhead, adapts mid-course, but sequential and dependent on the model's tool-use discipline.

### B. Planner + parallel workers (`app/agents/plan_parallel.py`)
- Graph: `START → plan → (Send per sub-question) worker → gap_check → synthesize → END`, with `gap_check → worker` allowed once.
- `plan` uses `chat_model("planner").with_structured_output(Plan)` for 2–6 sub-questions (plan v1). Each `worker` searches, reads the top sources, extracts notes and writes a sub-answer; findings fan in through an `operator.add` reducer. `WORKER_FANOUT` caps concurrency.
- A failed worker adds a limitation instead of failing the run; if every worker fails, the run fails with `all_workers_failed`.
- **Tradeoff:** fastest and broadest, but the most tokens, no change of course inside a worker, and dependent on the initial split.

### C. Draft-critique-revise (`app/agents/critique.py`)
- Graph: `START → outline → research → draft → critique`, then a conditional edge: score below threshold and rounds left → `research → revise → critique`; otherwise → `END`.
- `critique` uses `chat_model("critic").with_structured_output(Critique)` (score 0–10, unsupported claims, missing angles, follow-up queries) at temperature 0. Each round saves plan vN+1 with the reason ("critic score 6/10").
- **Tradeoff:** best grounding and self-correction, but the slowest and most LLM calls, and risks over-hedged prose.

**Tasks**
- Control-flow tests with fake models and fake search: A loops until `finish`; B starts N `worker` branches in parallel; C stops when the critic passes it or rounds run out.
- A test renders each graph with `get_graph().draw_mermaid()` and asserts its node and edge set, so the documented diagrams match the code.
- Record every plan version, step and source through the recorder and callback handler.
- Decide on `langgraph-checkpoint-postgres` (resume a retried run from its last node, `thread_id = run_id`) after measuring how often retries happen.
- Document measured cost and latency in `ARCHITECTURES.md` after the Phase 9 benchmark.

**Deliverables:** Three graphs, the registry, the synthesizer and the citation validator.
**Exit criteria:** The same query runs end to end on each architecture and returns a cited, structured report; each graph's diagram matches `ARCHITECTURES.md` §6.
**Interview talking point:** "The graphs look different because the control flow is different: model-driven, plan-driven and critic-driven. Everything else is shared on purpose."

---

## Phase 8: Observability and monitoring ✅

**Goal:** Traces show planning, search and synthesis as connected spans, not just logs (the 15% criterion), plus metrics and SLOs.

**Tasks**
- `app/core/telemetry.py`: `TracerProvider` with `service.name` (`deep-research-api` / `deep-research-worker`) and an OTLP exporter to Jaeger; automatic instrumentation for FastAPI, httpx and SQLAlchemy.
- **Cross-process propagation:** the API injects the current context into `jobs.traceparent`; the worker extracts it and starts `research.run` as a child. `trace_id` is stored on `research_runs`.
- Span tree (graph nodes via the recorder, model and tool calls via the LangChain callback handler):
  ```
  POST /research/query                 (api)
  └─ research.run                      (worker) run_id, architecture
     ├─ guardrail.input                events per guardrail result
     ├─ agent.plan                     plan.version, plan.subquestion_count
     ├─ agent.worker[i]                (B) subquestion
     │  ├─ tool.web_search             search.provider, search.query, result.count
     │  ├─ tool.fetch                  url.domain, content.chars
     │  ├─ tool.mcp.call               mcp.server, mcp.tool
     │  └─ llm.chat                    gen_ai.request.model, gen_ai.usage.*, router.role, router.fallback_used
     ├─ agent.critique                 (C) critique.score, critique.round
     ├─ agent.synthesize               sections.count
     ├─ guardrail.output               citations.valid, citations.removed
     └─ eval.judge                     (comparisons only)
  ```
- OpenTelemetry **GenAI semantic conventions** for model spans; prompt previews only when `TRACE_CAPTURE_CONTENT=true` (off by default).
- `span.record_exception` and error status on failure, so failed steps show red.
- Verify that parallel `Send` branches nest their spans under the right worker (context travels through `contextvars`).
- **Metrics** at `/metrics` (catalogue in `docs/ARCHITECTURE.md` §9.2): request latency, queue depth and wait, runs by status and error code, run duration, model calls, latency, tokens and cost by provider and role, fallbacks, breaker state, guardrail actions, MCP calls.
- Optional `monitoring` compose profile: Prometheus, a provisioned Grafana dashboard and `monitoring/alerts.yml` (queue backlog, failure rate, open breaker, fallback rate, guardrail blocks). Document the SLOs from §9.4.
- Optional: a second OTLP exporter (Langfuse or Arize Phoenix) for an LLM-specific UI, as a config change only.

**Deliverables:** Instrumented code and a README section with screenshots: "Open http://localhost:16686 → service `deep-research-worker` → find the trace by `run_id`".
**Exit criteria:** One run renders as one connected trace in Jaeger; `/research/{id}/trace` returns the `trace_id` and a deep link; `/metrics` exposes the catalogue.

**What was built:**
- **Tracing** (`app/core/telemetry.py`): one `TracerProvider` per process (`deep-research-api`, `deep-research-worker`), OTLP over HTTP to Jaeger (port 4318, no gRPC dependency), FastAPI server spans (probes, scrapes and per-message ASGI spans excluded) and httpx client spans for every provider, search and page call.
- **One trace per run:** the API's server span is injected into `jobs.traceparent`; the worker opens a `job.<type>` consumer span from it (job id, attempt, queue wait, final status, error code; error status on failure), and `research.run` nests under it. `guardrail.output` (citations kept and removed) is a new step after the graph.
- **Span content:** each step's numeric and label-like inputs and outputs become `research.input.*` / `research.output.*` attributes; free text only with `TRACE_CAPTURE_CONTENT=true`, which also adds `gen_ai.prompt.preview` / `gen_ai.completion.preview`. Model spans carry `gen_ai.operation.name`, `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.*`, `router.role` and `router.fallback_used`. Tokens-per-minute waits are `token_limiter.wait` span events.
- **Metrics** (`app/core/metrics.py`, `prometheus_client`): the §9.2 catalogue plus `llm_rate_limit_wait_seconds`, updated at the one place that knows each fact (callback handler, search service, recorder, guardrail repository, breaker hook, orchestrator, queue claim). API `/metrics` reads queue depth from the database at scrape time; the worker serves `/metrics` on `WORKER_METRICS_PORT` (9464). Breaker transitions are now logged too.
- **Monitoring profile:** `docker compose --profile monitoring up -d` adds Prometheus (both targets, `monitoring/alerts.yml`: queue backlog, failure rate, open breaker, fallback rate, guardrail blocks, submit-latency SLO) and Grafana with a provisioned 19-panel dashboard.
- **Not done, by choice:** SQLAlchemy auto-instrumentation (the worker's queue polling would produce a root trace every second; the recorder already records each step's DB work as part of its span); a second exporter for Langfuse or Phoenix (the same OTLP endpoint setting points at either).

**Verified:**
- Tests (in-memory span exporter): API span → `job.run_research` → `research.run` → nodes → model and tool spans share one trace; every `Send` branch's searches nest under its own `agent.worker` span; the stored `trace_id` and Jaeger link match; a failed run marks the job span as an error; `/metrics` exposes the catalogue with route templates, never run ids. 214 tests.
- Docker with real Groq and Tavily: a ReAct run rendered in Jaeger as one trace (38 spans across both services, a single root), with the real HTTP calls under each model and search span, the 403 page in red, and `token_limiter.wait` events explaining the 40 s gaps. Prometheus scraped both targets (all six alert rules loaded) and Grafana provisioned the dashboard; worker metrics matched the run (8 model calls by role, 2 Tavily searches, 46 s of limiter waits).

---

## Phase 9: Evaluation and comparison framework ✅

**Goal:** A concrete, stored and reproducible way to judge which architecture did better (the 20% criterion). The judgment lives in the database, not in the README.

**Two-layer scoring**

1. **Deterministic metrics** (cheap, objective, from DB data):
   - Source coverage: distinct sources and domains cited
   - Citation validity: share of `[n]` markers that map to retrieved sources
   - Citation density: share of paragraphs with at least one citation
   - Grounding rate: a seeded sample of up to 8 cited claims, each checked against its quoted source excerpt (supported / partial / unsupported)
   - Efficiency: wall-clock latency, LLM calls, tokens, estimated cost
2. **LLM-as-judge** (`chat_model("judge").with_structured_output(PairVerdict)`) with a rubric scored 1–10 per dimension with reasons: *comprehensiveness, depth, grounding, relevance, clarity*.
   - **Bias controls:** judge from a different model family than the synthesizer (enforced by the router), temperature 0, strict schema, **pairwise in both orders** (inconsistent verdicts count as a tie), architecture names hidden.
   - Store `judge_model` and `judge_prompt_version` with every evaluation.

**Aggregation:** `overall = 100 × (0.6 × judge + 0.4 × deterministic quality)`. Efficiency is reported separately, so you can say "C is 8% better but costs 2.7× more". Rank the runs, set `winner_run_id`, and write a plain-language summary.

**Benchmark harness (`scripts/benchmark.py`)**
- Ten varied queries: factual, comparative, recent events, technical deep dive and contested topics (two each).
- Run `/compare` for each and export a results table (median score per dimension, p50 latency, tokens, cost, win rate) to `docs/EVALUATION.md`.
- **Report only real measured numbers.** Discuss where each architecture wins, and why.

**Deliverables:** `app/evaluation/`, the `evaluate_comparison` job, `GET /research/compare/{id}` with scores, `EVALUATION.md` with the benchmark table.
**Exit criteria:** `/compare` produces stored evaluations with per-metric scores, rationale and a winner; the benchmark table is in the docs.
**Interview talking point:** "I don't trust a single LLM judge, so I paired it with deterministic citation checks and swapped positions to cancel position bias."

**What was built:**
- **`app/evaluation/`:** `metrics.py` (citation validity and density, source coverage, seeded claim sampling, efficiency), `judge.py` (grounding check per run, pairwise judge per pair in both orders, blind A/B labels), `scoring.py` (judge component = ½ rubric + ½ win rate; overall = 100 × (0.6 judge + 0.4 quality); ranks, rationale, summary), `evaluator.py` (load → evaluate with no transaction open → store under a row lock; re-running replaces rows), `prompts.py` (`judge-v1`), strict schemas.
- **Graceful degradation:** a failed grounding check leaves grounding out of quality; an unavailable judge falls back to measured metrics only, and the summary says so; failed runs score 0 and rank last.
- **Sequential comparisons** (`COMPARISON_SEQUENTIAL=true`, default): found on the first real comparison, where all three architectures ran at once against one 8,000 TPM model and every run hit the 600 s deadline. Only the first run is queued; `comparisons.advance()` (called when any run ends, is cancelled, or is given up by the reaper) queues the next waiting run, or the evaluation when all have ended. One at a time, each architecture gets the same rate budget, so latencies are comparable.
- **Per-model quotas:** the second real comparison lost two of three runs to Groq's *daily* token cap on one model while the other model still had quota. Daily-quota 429s are now "unusable" (no retries, move on), circuit breakers are per `provider:model`, and each tier's chain tries the same provider's other model before other providers.
- **Economy mode kept its fallbacks:** the third real comparison lost plan_parallel after 38 of 40 model calls: economy mode routed agent and notes calls to the fast model *only*, whose daily quota was gone. Economy routes now move planner and critic to the fast chain (fast first, strong as fallback) and never drop a fallback; the synthesizer stays strong.
- **Traces:** the evaluation job continues the comparison's trace (`eval.grounding`, `eval.judge` spans with the judge's `llm.chat` calls); new metrics `eval_pairwise_judgments_total{agreement}` (position-bias rate) and `comparisons_evaluated_total{winner_architecture}`.
- **API:** evaluations now include `architecture` and `judge_prompt_version`. Source excerpts store the text the notes model read (up to `NOTES_MAX_CHARS_PER_SOURCE`), so grounding checks the agent's actual evidence.
- **`scripts/benchmark.py`:** ten queries (two per category), `--limit/--only/--append` for free-tier pacing, writes medians to `docs/EVALUATION.md` and raw data to `docs/benchmark_results.json`.
- **Tests:** unit (claims, seeded sampling, metrics, quality, inconsistent verdicts as ties, ranking, judge-less fallback) and integration (consistent judge decides the winner with 6 judgments for 3 pairs; an always-"A" judge yields all ties; an unavailable judge still completes; runs go one at a time and a cancelled waiting run is skipped; the evaluation joins the comparison's trace). 228 tests.

**Verified on real providers:** one comparison end to end (Groq gpt-oss writers, Gemini judge): critique 90.0 beat react 51.3, preferred in both orders (rubric 9.4 vs 7.7); grounding checks labelled 14 sampled claims; plan_parallel failed from the economy-route bug, since fixed. Findings in `docs/EVALUATION.md`. The full ten-query benchmark (`scripts/benchmark.py`) needs roughly 75,000 tokens per query, more than one day of Groq's free tier; run it over several days with `--only N --append`.

---

## Phase 10: Hardening, testing, documentation and submission ✅

**Goal:** A submission that feels production-ready and that a reviewer can run in 5 minutes.

**Testing**
- Unit: tools, router and breakers, guardrails, citation validator, metrics, budgets, and each graph's control flow and shape (fake models).
- Integration: repositories, recorder, worker claim/retry/reaper against real Postgres.
- E2E (`tests/e2e/`): API and worker with fake providers, POST → poll → result → trace → compare. Runs in CI with no API keys.
- Targets: about 80% coverage on `agents/`, `llm/`, `evaluation/` and `worker/`; ruff, strict mypy and pre-commit clean.

**Hardening checklist**
- [ ] No secrets in the repo (gitleaks in pre-commit and CI, `.env` ignored, `.env.example` complete)
- [ ] Gateway layer: request IDs, size limits, rate limits, optional auth, RFC 7807 errors everywhere
- [ ] Timeouts on every external call; retries only on retryable failures
- [ ] Stale-job reaper and graceful shutdown tested
- [ ] DB pool sized to worker concurrency
- [ ] SSRF guard and source fencing for web and MCP content
- [ ] Every graph node and model/tool call produces a step and a span

**Documentation**
- `README.md`: 5-minute quickstart (`make up` → `make migrate` → `make e2e`, or `./scripts/dev.ps1` on Windows), env var table, running without keys, viewing traces and metrics, API overview, links to docs.
- `docs/ARCHITECTURES.md`: design, generated graph diagrams and rationale for each architecture, plus a **measured** cost/latency/quality table.
- `docs/EVALUATION.md`: method, bias controls, benchmark results and limitations.
- `docs/ASSUMPTIONS.md` and `docs/clarifications.md` updated with any answers received.
- `docs/AI_USAGE.md` (short): where AI assistants helped and what you **reviewed, rejected or corrected**.
- "Future work": Redis/SQS queue at scale, SSE progress streaming, auth and tenancy, a shared source cache, human-feedback evaluation, LangGraph checkpoint resume (if not adopted).

**Postman and curl**
- Collection with variables (`base_url`, `run_id`, `comparison_id`); the submit request's test script stores `run_id`, and a polling request repeats (`postman.setNextRequest`) until status is `done`, `failed` or `cancelled`.
- One folder per endpoint, plus "Full end-to-end run" and "Compare all architectures". Saved example responses.
- `scripts/e2e.sh` (and a PowerShell equivalent) as the curl version; optionally run the collection with `newman` in CI.

**MCP server (only after every graded item is done)**
- `FastMCP` server at `/mcp` (streamable HTTP, behind the gateway layer) and over stdio: `start_research`, `get_research_status`, `get_research_result`, `compare_architectures`, `list_architectures`, plus report and trace resources, all calling the same services as REST. README section with a Claude Desktop config snippet.

**Submission**
- Private repo shared with RVAI Global (or a zip), the Postman collection, and a clean, readable commit history.
- Final check: fresh clone on a clean machine → follow the README exactly → everything works.

---

**What was built:**
- **Inbound MCP server** (`app/mcp_server.py`): FastMCP with 7 tools and 2 resources, streamable HTTP at `/mcp` inside the API (behind the gateway: API key, rate limits; DNS-rebinding protection via `MCP_ALLOWED_HOSTS`) and stdio (`make mcp-stdio`, logs to stderr). The tools call the REST API in-process, so validation, guardrails, idempotency and problem+json errors are shared; REST errors become MCP tool errors. `mcp_server_requests_total{tool,outcome}`.
- **Secret redaction** (`app/guardrails/secrets.py`): output guardrail `secret_redaction` plus masking in every log message, field and traceback (provider SDK errors can echo headers).
- **End-to-end:** `scripts/e2e.sh` and `scripts/e2e.ps1` (curl / PowerShell walkthrough: health, guardrail 422, submit, poll, report, trace, compare, metrics, MCP; retry on 429 with `Retry-After`), `tests/e2e/` (pytest against a running stack, excluded unless `-m e2e`), `make e2e`, and a CI `e2e` job that boots the real compose stack with fake providers and runs both plus the Postman collection through newman.
- **Postman:** regenerated: 6 folders, 17 requests, every one with tests, 16 saved example responses captured from a live stack; self-repeating poll requests for runs and comparisons; MCP folder; collection-level `X-Request-ID` check; `api_key` variable via collection auth.
- **Tests added:** graceful shutdown (stop claiming, finish in-flight work), worker entrypoint exit codes (0% → 94%), MCP over real JSON-RPC (tools, run, resource, errors, API key, Host check), secret redaction. Integration fixture now runs the app lifespan in its own task, as a server does.
- **Docs:** README (5-minute quickstart with `make e2e`, Postman, MCP with a Claude Desktop config, more env vars, future work), `docs/AI_USAGE.md`, clarifications note.

**Verified:**
- 247 tests pass (+4 e2e), ruff and strict mypy clean; coverage 89% overall, agents 93%, llm 91%, evaluation 95%, worker 91% (after the entrypoint tests; it was 69%).
- **Fresh-copy check:** the working tree's committable files (no `.env`, no `.venv`) copied to a new folder: `uv sync --frozen`, lint, types and all tests pass; `docker compose up` from that folder builds the image, migrates an empty database and starts in 18 s; `scripts/e2e.sh` passes all 14 checks, `pytest -m e2e` passes 4/4, the worker logged no errors, and Jaeger holds the run's trace (25 spans across both services).
- Found while doing it: the e2e scripts hit the submit rate limit when run back to back (now retry after `Retry-After`); Windows PowerShell 5.1 wraps top-level JSON arrays (script unrolls them); the MCP metrics wrapper hid tool signatures from FastMCP (`functools.wraps`).

**Left for the author before submission:** a Jaeger screenshot in the README (R20); the "What I reviewed myself" section of `docs/AI_USAGE.md`; the full ten-query benchmark over several days of free-tier quota.

---

## Interview preparation (for the review call)

**5-minute live demo script**
1. `make up`, then `docker compose ps` with all services healthy.
2. `POST /research/query` with `plan_parallel` returns 202 immediately. Point out the latency.
3. Poll `/status`: `queued → planning → running` with `phase` moving from `researching` to `synthesizing`, then `done`.
4. `GET /research/architectures`: show the three generated graph diagrams side by side.
5. Open the Jaeger link from `/trace`: one trace, parallel worker branches, router and token attributes on model spans.
6. `GET /result`: the structured report with validated citations.
7. `POST /research/compare`, then the stored evaluation table and winner with the judge rationale.
8. Close on the measured tradeoff table in `ARCHITECTURES.md`.

**Questions to rehearse**

| Likely question | Answer to prepare |
|---|---|
| Why not `BackgroundTasks` or Celery? | Durability and independent scaling with no new infrastructure; the queue interface makes a broker swap a one-file change. |
| Why LangGraph, and why not the prebuilt agent? | Each architecture needs a different graph; the prebuilt agent would make all three the same loop. Graphs also make the structure inspectable and drawable from code. |
| LangChain has fallbacks; why your own router and breakers? | `with_fallbacks` tries providers in order but has no roles, no economy mode, no judge-independence rule and no memory of a failing provider. The router and breakers add those and still use `with_fallbacks` underneath. |
| What is MCP doing here? | Agents can use allowlisted MCP servers' tools with no code change, and other assistants can use the platform through its MCP server, both through the same services and guardrails. |
| How would this scale to 1,000 concurrent runs? | More workers (`SKIP LOCKED` is safe across them), a shared rate limiter and breaker state in Redis, PgBouncer, and a broker if Postgres becomes the bottleneck. |
| How do you stop hallucinated citations? | Evidence notes with source IDs and verbatim quotes, a deterministic citation validator, and claim-level grounding checks in evaluation. |
| How is your LLM judge not biased? | Different model family, both orders, hidden names, rubric with reasons, combined with deterministic metrics. |
| What happens if the worker crashes mid-run? | The heartbeat goes stale, the reaper requeues the job up to `max_attempts`, partial steps stay visible; checkpoint resume is the next step. |
| How do you control cost? | Per-run budgets, economy routing near the limit, search caching, cheap models for workers and notes, strong models only for planning, synthesis and judging. |
| Malicious web page or MCP content? | SSRF guard, size and time limits, fenced source blocks treated as data, tool allowlists, MCP server allowlist. |
| Which architecture won, and why? | Answer from your benchmark data. Know the numbers. |
| What would you do with another week? | SSE progress streaming, checkpoint resume, a human-labelled eval set, auth and tenancy. |

**Pitfalls that cost marks**
- Architectures that are really the same loop with different prompts
- Letting the framework hide the design: be able to explain each graph's nodes and edges without LangGraph
- Forgetting to pass callbacks on every invocation, so some model calls never reach the trace
- Sharing one DB session across concurrent tasks, or blocking calls inside async code
- Logging to stdout and calling it "observability"
- A comparison that is an opinion in the README instead of stored scores
- Committed API keys, or a README that doesn't work on a fresh clone
- Never mentioning the clarifying questions or assumptions
