# Agentic Deep Research Platform: 10-Phase Implementation Plan

**Assessment:** RVAI Global, Backend / AI Engineering Intern (take-home)
**Stack:** Python 3.12 · FastAPI · PostgreSQL 16 · SQLAlchemy 2.0 (async) · Alembic · LangGraph · LangChain · OpenTelemetry
**Time box:** 5–7 days from receipt

---

## 0. How this plan maps to the grading rubric

The brief states what is graded: *"whether you can design, compare, and reason about agent architectures under real engineering constraints, and whether you ask the right clarifying questions."* Each phase below is aimed at one or more weighted criteria.

| Criterion | Weight | Phases that earn it | What gets you top marks |
|---|---|---|---|
| System design & API contract | 20% | 2, 3, 5 | Durable job queue (not just `BackgroundTasks`), clean layering, 202 + polling contract, RFC 7807 errors |
| Agent architecture design | 25% | 2, 7 | Three architectures with **different control flow**, not different prompts; shared tool layer; budgets |
| Research quality & evaluation | 20% | 6, 7, 9 | Evidence notes, citation validation, hybrid deterministic + LLM-judge scoring **stored in DB**, benchmark table |
| Observability | 15% | 3, 8 | One connected OTel trace per run (API → queue → worker → agent → LLM/search spans), viewable in Jaeger |
| Code quality & persistence | 10% | 3, 4, 10 | Deliberate schema, migrations, indexes, typed code, tests, CI |
| Documentation & judgment | 10% | 1, 2, 10 | Clarifying questions sent on Day 1, ASSUMPTIONS.md, ADRs, tradeoff tables backed by measured data |

### Timeline at a glance

| Day | Phases |
|---|---|
| Day 1 | 1 Discovery · 2 Architecture · 3 Foundation |
| Day 2 | 4 Data model · 5 API + execution engine |
| Day 3 | 6 Tool layer · start 7 (Architecture A) |
| Day 4 | 7 Architectures B and C |
| Day 5 | 8 Observability · 9 Evaluation |
| Day 6 | 9 Benchmark run · 10 Hardening, tests, docs, Postman |
| Day 7 | Buffer, polish, demo rehearsal, submit |

---

## Target architecture

```mermaid
flowchart LR
    C[curl / Postman] -->|POST /research/query| API[FastAPI API]
    API -->|insert run + job, traceparent| PG[(PostgreSQL)]
    API -->|202 + run_id| C
    W[Worker process] -->|SELECT ... FOR UPDATE SKIP LOCKED| PG
    W --> REG{Architecture registry}
    REG --> A[A: ReAct single agent]
    REG --> B[B: Planner + parallel workers]
    REG --> R[C: Draft-critique-revise]
    A & B & R --> T[Tool layer: LLM gateway, search, fetch]
    T --> LLM[(Groq / Gemini / OpenRouter)]
    T --> S[(Tavily / DDG search)]
    A & B & R -->|steps, sources, report| PG
    W -->|OTLP spans| J[Jaeger UI :16686]
    API -->|OTLP spans| J
    EV[Evaluator job] -->|scores + verdict| PG
```

Key design decisions (each gets a short ADR in `docs/adr/`):

1. **Postgres-backed job queue with a separate worker process** instead of FastAPI `BackgroundTasks`. `BackgroundTasks` runs inside the API process: a restart loses in-flight runs, CPU or blocking work slows the API, and you can't scale workers independently. A `jobs` table polled with `FOR UPDATE SKIP LOCKED` is durable and horizontally scalable, and it needs no infrastructure beyond the Postgres you already run. Celery or Redis would add a broker for no gain at this scale.
2. **One trace per run**: the API stores the W3C `traceparent` on the job row, and the worker continues that trace, so Jaeger shows a single tree from submit to final report.
3. **A common `ResearchArchitecture` interface** with a shared tool layer, so the three architectures differ only in control flow. That keeps the comparison fair.
4. **AI gateway with a model router**: callers name a role (planner, worker, notes, critic, synthesizer, judge) and the router picks the model, with retries, rate limiting, token and cost accounting, and a `fake` provider for tests and keyless demos.
5. **Fallback providers with circuit breakers**: each role has an ordered provider chain; a breaker per provider skips a failing one for 30 s.
6. **API gateway layer** as in-process middleware: request IDs, optional API-key auth, per-client rate limiting, body-size limit, idempotency keys, one error format.
7. **Layered guardrails** at input, runtime and output, each returning allow / flag / redact / block.
8. **Run orchestrator** that alone owns the run lifecycle and state transitions; architectures plug in as strategies.
9. **Monitoring beyond traces**: OpenTelemetry metrics at `/metrics`, logs correlated by `trace_id`, documented SLOs and alert rules.
10. **Model Context Protocol (MCP)** in both directions: an MCP-compatible tool registry so agents can use allowlisted MCP servers, and the platform exposed as an MCP server over the same services as REST.
11. **LangGraph and LangChain** (ADR 009): each architecture is a LangGraph `StateGraph` (cycle, `Send` fan-out, critic loop); LangChain provides chat models, tool calling, structured output and MCP adapters. Our router, breakers, budgets, guardrails and recorder wrap them.

### AI system design building blocks

| Building block | What it does here | Designed in | Built in |
|---|---|---|---|
| API gateway | Request ID, auth, rate limit, size limit, idempotency, RFC 7807 errors | `docs/ARCHITECTURE.md` §4, ADR 007 | Phase 5 |
| Guardrails | Input hygiene and injection flagging; budgets, tool allowlist, SSRF, source fencing; report schema and citation checks | §8, ADR 006 | Phases 5–7 (contract in Phase 2) |
| Run orchestrator | Validated state machine, deadline, cancellation, output guardrails, persistence, evaluation trigger | §6 | Phase 5 (state machine in Phase 2) |
| Agent orchestration | Architecture B's planner-plus-workers pattern; A and C as alternatives | `docs/ARCHITECTURES.md` | Phase 7 |
| Model router | Role-based model choice, economy mode near budget end, judge-independence check | §7.1, ADR 003 | Phase 6 (policy in Phase 2) |
| Fallback providers | Ordered chains per role, circuit breakers, search fallback, fake providers | §7.2, ADR 003/004 | Phase 6 (breaker in Phase 2) |
| Observability and monitoring | One trace per run; metrics catalogue; correlated logs; SLOs; alerts; optional Prometheus + Grafana | §9, ADR 002 | Phase 8 |
| MCP (outbound) | Tool registry in MCP's shape; native and MCP providers; server allowlist; MCP output fenced | §16, ADR 008 | Phase 6 (registry in Phase 2) |
| MCP (inbound) | `FastMCP` server at `/mcp` and over stdio: start, status, result, compare, list; report and trace resources | §16, ADR 008 | Phase 10 (after graded work) |
| Agent orchestration framework | LangGraph `StateGraph` per architecture; graph diagrams generated from code; `recursion_limit` as a hard stop | `docs/ARCHITECTURES.md` §6, ADR 009 | Phase 7 |
| Model and tool integrations | LangChain chat models (Groq, Gemini, OpenRouter, fake), `with_structured_output`, `with_retry`, `with_fallbacks`, `InMemoryRateLimiter`, `langchain-mcp-adapters`, a callback handler for steps and spans | §7, ADR 009 | Phase 6 |

---

## Phase 1: Discovery, clarifying questions and assumptions

**Goal:** Show judgment before writing code. The rubric explicitly grades "the clarifying questions asked before/while building".

**Tasks**
- Break the brief into a requirements matrix (`docs/REQUIREMENTS.md`): every "must" from §2–§8 gets an ID (R1…Rn), and later phases reference those IDs.
- **Email the recruiter on Day 1** with 5–7 focused questions, and say you're proceeding on documented assumptions in the meantime (the brief says not to wait). Suggested questions:
  1. Will reviewers run the project with their own API keys, or should it run without keys? *(Assumption: support both, with a `fake` provider and recorded fixtures for keyless runs.)*
  2. Is durability across server restarts expected for in-flight runs, or is in-process `BackgroundTasks` acceptable? *(Assumption: durable queue.)*
  3. Is there a target latency or cost budget per research run? *(Assumption: about 2–4 min and fewer than 50 LLM calls per run, configurable.)*
  4. Should `/compare` run architectures concurrently or sequentially, given free-tier rate limits? *(Assumption: concurrent with a per-provider rate limiter; configurable.)*
  5. Is polling enough, or is push notification (webhook or SSE) wanted? *(Assumption: polling, with an optional `callback_url` as a stretch goal.)*
  6. Should the report be Markdown, structured JSON, or both? *(Assumption: both. Structured JSON is the source of truth, and Markdown is rendered from it.)*
  7. Is authentication or multi-tenancy in scope? *(Assumption: optional API-key check at the gateway layer, off by default.)*
  8. Are there content rules for queries? *(Assumption: guardrails for hygiene, prompt injection and citation validity; no topic-based refusals.)*
- Create `docs/ASSUMPTIONS.md` with a table: *Ambiguity → Assumption → Why → Impact if wrong*. Update it as you build.

**Deliverables:** `REQUIREMENTS.md`, `ASSUMPTIONS.md`, the sent email (keep a copy in `docs/clarifications.md` along with any replies).
**Exit criteria:** Every requirement has an ID and an owner phase, and every ambiguity has a written assumption.
**Interview talking point:** "I separated reversible decisions, which I made and documented, from consequential ones, which I flagged in writing on day one."

---

## Phase 2: System architecture and design documents

**Goal:** Lock the design before building, so the code follows a plan the reviewer can read.

**Tasks**
- Write `docs/ARCHITECTURE.md` with the component diagram (API gateway layer, run orchestrator, AI gateway with model router and fallback, guardrails, observability), the request lifecycle sequence diagram (submit → enqueue → claim → plan → gather → synthesize → persist → evaluate), and the run state machine. Statuses use the brief's exact names, with a separate `phase` field while running:
  ```
  queued → planning → running → done
     ↘︎         ↘︎         ↘︎
            failed / cancelled          (worker lost: planning/running → queued)
  phase while running: researching | replanning | critiquing | synthesizing
  ```
- Write the ADRs (one page each): `001-postgres-job-queue.md`, `002-opentelemetry-observability.md`, `003-ai-gateway-router-fallback.md`, `004-search-provider.md`, `005-evaluation-method.md`, `006-layered-guardrails.md`, `007-in-process-api-gateway.md`.
- Pin down the **three architectures** in `docs/ARCHITECTURES.md`. The control flow must differ structurally:

| | A. ReAct single agent | B. Planner + parallel workers | C. Draft-critique-revise |
|---|---|---|---|
| Who decides the next step | The LLM, every turn (tool calling) | A static DAG from an upfront plan | A critic model's gap analysis |
| Shape | Sequential loop | Fan-out / fan-in (map-reduce) | Iterative refinement loop |
| Planning | Implicit, step by step | Explicit decomposition into N sub-questions | Initial outline, then re-planned from critique |
| Parallelism | None | `asyncio.gather` with a semaphore | Targeted searches per gap |
| Stops when | The agent calls `finish` or the budget is exhausted | All workers return | The critic score passes the threshold or max iterations is reached |
| Expected profile | Cheapest, adaptive, can get stuck in loops | Fastest wall clock, broadest coverage, highest token cost | Slowest, best grounding, most LLM calls |

- Define the shared contracts: a `ResearchArchitecture` protocol (`name`, `description`, `control_flow`, `model_roles`, `allowed_tools`, `async run(ctx) -> ResearchReport`), a `RunContext` (query, budget tracker, AI gateway, tools, recorder, guardrails, phase callback), and a `Budget` (max_steps, max_searches, max_llm_calls, max_tokens, deadline).
- Write the pure-logic contracts with unit tests: run state machine, budget tracker, routing policy, circuit breaker, guardrail pipeline, report model.

**Deliverables:** `ARCHITECTURE.md`, `ARCHITECTURES.md` (draft), seven ADRs, contract modules with tests.
**Exit criteria:** You can explain the whole system on one diagram in 2 minutes.
**Interview talking point:** "The three architectures share tools and budgets and differ only in control flow, so the comparison isolates architecture rather than tooling."

---

## Phase 3: Project foundation and developer experience

**Goal:** Get to a production-shaped skeleton where one command starts everything.

**Tasks**
- Repository layout:
  ```
  app/
    main.py                 # app factory, lifespan, middleware
    api/                    # routers: research.py, compare.py, health.py; deps.py; errors.py
    core/                   # config.py (pydantic-settings), logging.py, telemetry.py
    db/                     # session.py, models.py, repositories/
    schemas/                # Pydantic request/response models
    agents/                 # base.py, registry.py, react.py, plan_parallel.py, critique.py, prompts/
    tools/                  # llm.py (gateway), search.py, fetch.py, ratelimit.py
    evaluation/             # metrics.py, judge.py, comparator.py
    worker/                 # main.py (worker loop), queue.py, reaper.py
  migrations/               # Alembic
  tests/                    # unit/, integration/, e2e/
  postman/                  # collection + environment
  scripts/                  # e2e.sh, benchmark.py, seed.py
  docs/                     # ARCHITECTURE, ARCHITECTURES, EVALUATION, ASSUMPTIONS, adr/
  docker-compose.yml        # postgres, jaeger, api, worker
  Dockerfile  Makefile  pyproject.toml  .env.example  README.md
  ```
- Tooling: `uv` for dependencies, `ruff` (lint and format), `mypy --strict` on `app/`, `pytest` with `pytest-asyncio`, and `pre-commit` with `gitleaks` so secrets can't be committed.
- `docker-compose.yml` with `postgres:16`, `jaegertracing/all-in-one` (OTLP on 4317/4318, UI on 16686), `api`, and `worker`, plus healthchecks and `depends_on: condition: service_healthy`.
- `Makefile` targets: `install`, `up`, `down`, `logs`, `ps`, `api`, `worker`, `lint`, `format`, `typecheck`, `test`, `test-integration`, `check` (later phases add `migrate`, `e2e`, `benchmark`), mirrored by `scripts/dev.ps1` for Windows.
- Typed settings from the environment with `pydantic-settings`, and `.env.example` documenting every variable. The worker fails fast if a selected provider's key is missing (blank counts as missing); the API needs only the database. Without a `.env`, compose runs the fake providers so the stack starts with no keys.
- Dependencies locked in `uv.lock`, including LangGraph and LangChain integrations (ADR 009).
- Structured JSON logging that includes `trace_id`, `span_id` and `run_id` on every line.
- A GitHub Actions workflow that runs lint, type checks and tests against a Postgres service container.
- Commit in small, meaningful steps per phase. Reviewers read the git history.

**Deliverables:** A running skeleton with `GET /health` (liveness) and `GET /ready` (checks the DB).
**Exit criteria:** `docker compose up` brings up all four services and CI passes.

---

## Phase 4: Data model and persistence

**Goal:** Build the deliberate schema the brief asks for in §3.1: every plan, step, source and report is queryable afterwards.

**Schema (SQLAlchemy 2.0 typed models + Alembic migrations)**

| Table | Key columns | Notes |
|---|---|---|
| `research_queries` | id (UUID), text, created_at | One user query, reused by single runs and comparisons |
| `research_runs` | id, query_id FK, architecture, status (enum), budget JSONB, usage JSONB (tokens, llm_calls, searches, est_cost), error JSONB, trace_id, comparison_id FK NULL, created_at, started_at, finished_at, heartbeat_at | Indexes on `(status, created_at)` and `comparison_id` |
| `research_plans` | id, run_id FK, version INT, content JSONB, reason, created_at | **Versioned**, so re-planning (B and C) is visible over time |
| `research_steps` | id, run_id FK, parent_step_id FK NULL, seq, step_type (enum: plan, search, fetch, llm_call, reflect, critique, synthesize), name, input JSONB, output JSONB, status, error, latency_ms, tokens_in, tokens_out, span_id, started_at, finished_at | Self-referencing tree: parallel workers in B nest under their sub-question. Unique `(run_id, seq)` |
| `sources` | id, run_id FK, url, normalized_url, domain, title, snippet, content_excerpt, content_hash, retrieved_at, cited BOOL, citation_index | Unique `(run_id, normalized_url)` for dedup |
| `reports` | id, run_id FK UNIQUE, title, summary, structured JSONB, markdown, citation_stats JSONB, created_at | Structured JSON is canonical; Markdown is rendered from it |
| `comparisons` | id, query_id FK, status, winner_run_id FK NULL, summary, created_at, finished_at | |
| `evaluations` | id, comparison_id FK, run_id FK, metrics JSONB, judge_scores JSONB, judge_model, judge_prompt_version, rationale, overall_score, rank | The stored judgment the brief requires |
| `jobs` | id, type (run_research, evaluate_comparison), payload JSONB, status, attempts, max_attempts, run_after, locked_by, locked_at, traceparent, last_error | The queue; partial index on `status = 'queued'` |

**Tasks**
- Use Postgres enums (or check constraints) for statuses and step types, plus `ON DELETE CASCADE` from runs to their children.
- Add a repository layer (`RunRepository`, `StepRepository`, …) so agents never touch ORM sessions directly, and a `RunRecorder` facade that agents call (`recorder.step(...)`). It writes a step row **and** opens a span in one place.
- Create sessions per unit of work. Never share one `AsyncSession` across `asyncio.gather` tasks; this is a classic bug.
- Write the initial Alembic migration by hand-reviewing the autogenerate output. Add a seed script for demo data.

**Deliverables:** Models, migration `0001_initial`, repositories, and repository integration tests (testcontainers or the compose Postgres).
**Exit criteria:** `alembic upgrade head` and `downgrade base` both succeed, and the repository tests pass.
**Interview talking point:** "Steps form a tree, not a flat log, so the parallel workers' sub-traces are reconstructable from SQL alone, even without the tracing backend."

---

## Phase 5: API layer and asynchronous execution engine

**Goal:** Submission returns in milliseconds and research runs durably in the background (the brief's §2 and §3.3).

**API contract**

| Method | Route | Behaviour |
|---|---|---|
| POST | `/research/query` | Body: `{ "query": str (5–2000 chars), "architecture": "react" \| "plan_parallel" \| "critique" (optional, defaults from config), "budget": {...} (optional) }`. Validates, persists the query, run and job **in one transaction**, and returns **202 Accepted** with `{run_id, status, links}` and a `Location` header. Supports an `Idempotency-Key` header. |
| GET | `/research/{id}/status` | `{status, phase, progress: {steps_completed, searches, llm_calls}, started_at, updated_at, error?}` |
| GET | `/research/{id}/result` | **200** with the report, sources and architecture when done; **202** with status while running; **409** with problem details if it failed |
| GET | `/research/{id}/trace` | The step tree from the DB, plus `trace_id` and a deep link to Jaeger (`http://localhost:16686/trace/{trace_id}`) |
| GET | `/research/architectures` | Name, description, control-flow summary, default budget and expected cost/latency profile for each, from the registry |
| POST | `/research/compare` | Creates one comparison and N runs (one per architecture), enqueues them, and returns 202 with `comparison_id` and `run_ids` |
| GET | `/research/compare/{id}` | Per-run status, then the evaluation table and winner once scored |
| POST | `/research/{id}/cancel` | Stretch: cooperative cancellation through a flag checked between steps |
| GET | `/research` | Stretch: paginated list of runs, filterable by status and architecture |

**Tasks**
- **API gateway layer** (`app/gateway/`), as middleware in this order: request ID, 16 KB body limit, optional `X-API-Key` auth (`API_KEYS`), per-client token-bucket rate limiting (stricter on `POST`), idempotency keys, error mapping.
- **Input guardrails** (`query_hygiene` blocks, `prompt_injection_heuristic` flags) run after schema validation and before any write.
- **Run orchestrator** (`app/orchestrator/`): the only code that changes run status, always through `ensure_transition`; builds the `RunContext`, enforces deadline and cancellation, runs output guardrails, saves the report.
- Errors use RFC 7807 `application/problem+json` through a global exception handler. Unknown architecture → 422; unknown id → 404.
- Worker loop (`app/worker/main.py`):
  - Claims a job atomically: `UPDATE jobs SET status='running', locked_by=:w, locked_at=now() WHERE id = (SELECT id FROM jobs WHERE status='queued' AND run_after<=now() ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *`.
  - Runs up to `WORKER_CONCURRENCY` jobs concurrently on one event loop, writes a heartbeat every 10 s, and retries with exponential backoff up to `max_attempts`.
  - A **reaper** requeues or fails jobs whose heartbeat is stale (for example, after a worker crash).
  - Handles SIGTERM gracefully: stop claiming, finish or release in-flight jobs.
  - Uses `LISTEN/NOTIFY` (optional) to wake idle workers immediately instead of waiting for the next poll.
- Every agent and tool call is truly async (`httpx.AsyncClient`, async LLM SDKs). No blocking calls on the event loop; wrap any unavoidable sync library in `asyncio.to_thread`.
- Enforce the overall run deadline with `asyncio.timeout(...)`, which yields status `failed` with error code `deadline_exceeded` and keeps the partial trace.
- When the last run of a comparison finishes, lock the comparison row, check that all its runs are terminal, and enqueue `evaluate_comparison`. This avoids a race between workers.

**Deliverables:** All endpoints, the worker, the reaper, and OpenAPI docs at `/docs` with examples.
**Exit criteria:** POST returns in under 100 ms. Killing the worker mid-run, then restarting it, resumes or fails the run cleanly with no orphaned "running" rows.
**Interview talking point:** "I chose `SKIP LOCKED` over `BackgroundTasks` for durability and independent scaling. Moving to a broker later only changes `queue.py`."

---

## Phase 6: Tool layer (LLM gateway, web search, page fetch)

**Goal:** Build reliable, rate-limit-aware and cost-accounted tools that every architecture shares.

**LLM gateway (`app/llm/`, built on LangChain)**
- `ModelGateway.chat_model(role)` returns a LangChain chat model: `ChatGroq` (fast agent loops), `ChatGoogleGenerativeAI` (judge, a different model family), `ChatOpenAI` pointed at OpenRouter (fallback), and a fake chat model (deterministic, for tests and keyless demos), each with an `InMemoryRateLimiter`, combined as `primary.with_retry(...).with_fallbacks([...])`. Check each provider's current free-tier models and limits before you pick defaults.
- Structured output: `with_structured_output(PydanticModel)`, with one repair retry on validation failure.
- A LangChain async callback handler records every model and tool call as a step row and an `llm.chat` / `tool.*` span, updates the run's token and cost usage, and reports success or failure to the provider's circuit breaker.
- `tenacity` retries with exponential backoff and jitter on 429 and 5xx, honouring `Retry-After`. Use a per-provider token-bucket rate limiter, per-call timeouts and a fallback provider chain.
- **Model router** (`app/llm/routing.py`, policy written in Phase 2): every call names a role; the router returns ordered targets, switches `worker`/`notes` to economy models when under 20% of budget remains, and skips providers whose breaker is open. Record `router.role`, `router.fallback_used` and `router.economy` on the span.
- **Circuit breakers** (`app/llm/circuit_breaker.py`, written in Phase 2): one per provider, opening after 5 consecutive failures for 30 s. Client errors (4xx except 429) fail fast and never trigger a fallback.
- **Runtime guardrails:** `tool_allowlist`, `ssrf_guard`, `source_fencing`, `repeat_action`, and budget checks before every LLM call and search.
- **MCP tool providers:** register native search and fetch in the `ToolRegistry` (written in Phase 2), and add an `McpToolProvider` using the official `mcp` Python SDK client for servers listed in `MCP_SERVERS`. Each call is a `tool.mcp.call` span; output is fenced like web text; one breaker per server.
- Record tokens in/out, latency and model for every call, both as a step row and as span attributes.
- Keep prompts as versioned files (`agents/prompts/*.md` with a `PROMPT_VERSION`) so evaluations reference the exact prompt used.

**Search and fetch (`tools/search.py`, `tools/fetch.py`)**
- A `SearchProvider` interface. Use Tavily (free tier, built for LLM agents) as the primary and DuckDuckGo (`ddgs`) as the keyless fallback. Normalize results into `{url, title, snippet, published_at?}`.
- Fetch pages with `httpx` and extract the main content with `trafilatura`. Cap size and time, and handle non-HTML content.
- **SSRF protection:** allow only http(s), resolve DNS and block private, loopback and link-local IPs, and limit redirects.
- **Prompt-injection hygiene:** wrap fetched content in clearly delimited `<source id=…>` blocks and tell the model that source text is data, never instructions.
- Normalize URLs (strip `utm_*` and fragments, lowercase the host), dedupe by content hash, and cache search results per query string (a DB table or in-memory TTL) to save free-tier quota and make re-runs reproducible.
- **Evidence notes:** instead of feeding raw pages into the context window, extract short, query-relevant notes tagged with `source_id`. All three architectures synthesize from notes, which keeps context small and citations traceable.

**Deliverables:** Tools with unit tests (`respx` to mock HTTP) and a CLI smoke script: `python -m scripts.tool_smoke "query"`.
**Exit criteria:** The tools survive simulated 429s and timeouts in tests, and the fake provider runs the whole pipeline offline.

---

## Phase 7: The three agent architectures

**Goal:** Build three structurally distinct, defensible implementations behind one interface and registry. This is the 25% criterion, so it gets the most care.

**LangGraph:** each architecture's `build_graph(ctx)` returns a compiled `StateGraph` (A: `agent ⇄ tools` cycle; B: `plan` → `Send` per sub-question → `worker` → `gap_check` → `synthesize`; C: `outline → research → draft → critique` with a conditional loop through `research → revise`). Budget checks open every node, `recursion_limit` is derived from the step budget, and a test renders each graph with `draw_mermaid()` and asserts its node set. Decide on `langgraph-checkpoint-postgres` (resume a retried run from its last node) after measuring retries.

**Shared pieces:** `ResearchArchitecture` protocol, `ArchitectureRegistry` (which powers `/architectures`), `RunContext`, `Budget` enforcement (raise `BudgetExceeded`, which degrades to "synthesize with what we have" rather than failing), and a shared final `Synthesizer` that emits the structured report:
```json
{ "title": "", "executive_summary": "", "sections": [{"heading": "", "content": "… [1][3]"}],
  "key_findings": [], "limitations": [], "open_questions": [], "citations": [{"id": 1, "source_id": "…"}] }
```
**Post-synthesis citation validator:** every `[n]` must map to a source this run actually retrieved. Strip or flag invalid citations and record `citation_stats` (valid, invalid, uncited paragraphs). This catches hallucinated citations deterministically.

### A. ReAct single agent (`agents/react.py`)
- A single LLM with native tool calling: `web_search(query)`, `read_page(source_id)`, `take_note(text, source_ids)`, `finish()`.
- Loop: think → act → observe → append to scratchpad, until `finish` or the budget runs out. Planning is implicit: the first action plan is recorded as plan v1.
- Guardrails: detect repeated identical searches (loop breaker), compress the scratchpad when it nears the context limit, and use a max-step cap.
- **Tradeoff:** lowest overhead and adapts mid-course, but it's sequential (slow on wide topics) and quality depends on the model's tool-use discipline.

### B. Planner + parallel workers (`agents/plan_parallel.py`)
- The **planner** decomposes the query into 3–6 sub-questions, each with a rationale and search intents (stored as plan v1).
- **Workers** run concurrently via `asyncio.gather` with a semaphore. Each is a mini pipeline: search → pick the top-k → fetch → extract notes → a sub-answer with citations. Each worker is its own span and a step subtree.
- An optional **gap check** after fan-in: if coverage is weak, the planner adds sub-questions (plan v2, one extra round at most).
- **Synthesizer** merges the sub-answers into the report.
- A worker that fails doesn't fail the run. The run completes with a "partial coverage" note.
- **Tradeoff:** fastest wall clock and broadest coverage, but the most tokens, can't adapt in the middle of a worker, and quality depends on the initial decomposition.

### C. Draft-critique-revise (`agents/critique.py`)
- Initial outline, a light search round, then a **draft report**.
- A **critic** (ideally a different model or temperature) returns structured JSON: unsupported claims, missing angles, weak sources, contradictions, and a score from 0 to 10.
- **Targeted research**: one search per critique item, and new notes are appended (plan vN+1 records why).
- **Revise** the draft. Loop until score ≥ threshold, there's no new critique, or max iterations (3) is reached.
- **Tradeoff:** best factual grounding and self-correction, but the slowest and the most LLM calls, and risks over-hedged prose.

**Tasks**
- Each architecture gets unit tests with the Fake LLM and Fake search that assert *control flow* (for example, B issues N concurrent worker spans; C stops when the critic score passes the threshold).
- Record every plan version, step and source through the `RunRecorder`.
- Document the real measured cost and latency in `ARCHITECTURES.md` after the Phase 9 benchmark.

**Deliverables:** Three architectures, the registry, the synthesizer and the citation validator.
**Exit criteria:** The same query runs end to end on each architecture and returns a cited, structured report.
**Interview talking point:** "The diagrams look different because the control flow is different: LLM-driven, DAG-driven and critic-driven."

---

## Phase 8: Observability (OpenTelemetry → Jaeger)

**Goal:** Traces show planning, search and synthesis as connected spans, not just logs (the 15% criterion).

**Tasks**
- `core/telemetry.py`: a `TracerProvider` with a `Resource(service.name=deep-research-api | deep-research-worker)` and an OTLP exporter to Jaeger. Use `opentelemetry-instrumentation-fastapi`, `-httpx`, `-sqlalchemy` and `-asyncpg` for automatic spans.
- **Cross-process propagation:** on submit, inject the current context into `jobs.traceparent`. The worker extracts it and starts `research.run` as a child, so one trace covers API → queue → worker. Store `trace_id` on `research_runs`.
- Manual spans with a stable naming scheme:
  ```
  research.run (architecture, run_id, query)
  ├─ agent.plan            (plan.version, subquestion.count)
  ├─ agent.worker[i]       (B only: subquestion)
  │  ├─ tool.web_search    (search.query, search.provider, result.count)
  │  ├─ tool.fetch         (http.url, content.chars)
  │  └─ llm.chat           (gen_ai.request.model, gen_ai.usage.input_tokens, gen_ai.usage.output_tokens)
  ├─ agent.critique        (C only: critique.score, issues.count)
  ├─ agent.synthesize      (sections.count, citations.valid, citations.invalid)
  └─ eval.judge            (comparisons only)
  ```
- Follow the OpenTelemetry **GenAI semantic conventions** (`gen_ai.*`) for LLM spans. Attach truncated prompt and response previews as span events, controlled by a `TRACE_CAPTURE_CONTENT` flag (off by default; mention PII considerations).
- On failure, call `span.record_exception` and set error status, so failed runs light up red in Jaeger.
- `asyncio.gather` keeps context through `contextvars`; verify that the parallel worker spans nest correctly.
- Optional extra: a second OTLP exporter to Arize Phoenix or Langfuse for an LLM-specific UI. This is a config change only, which is a nice demonstration of vendor neutrality.
- **Monitoring:** OpenTelemetry metrics exposed at `/metrics` (catalogue in `docs/ARCHITECTURE.md` §9.2): request latency, queue depth and wait, runs by status and error code, run duration, LLM calls, latency, tokens and cost by provider and role, fallbacks, breaker state, guardrail actions.
- JSON logs carrying `request_id`, `trace_id`, `span_id` and `run_id`.
- An optional `monitoring` compose profile with Prometheus, a provisioned Grafana dashboard, and `monitoring/alerts.yml` (queue backlog, failure rate, open breaker, fallback rate, guardrail blocks). Document the SLOs from §9.4 in the README.

**Deliverables:** Instrumented code and a README section with screenshots: "Open http://localhost:16686 → service `deep-research-worker` → find the trace by `run_id`".
**Exit criteria:** One run renders as one connected trace tree in Jaeger. `/research/{id}/trace` returns the `trace_id` and a deep link.

---

## Phase 9: Evaluation and comparison framework

**Goal:** Build a concrete, stored and reproducible way to judge which architecture did better (the 20% criterion). The judgment lives in the database, not in the README.

**Two-layer scoring**

1. **Deterministic metrics** (cheap, objective, from DB data):
   - Source coverage: unique sources and unique domains cited
   - Citation validity: share of `[n]` markers that map to retrieved sources
   - Citation density: share of paragraphs with at least one citation
   - Grounding rate: sample K claims, ask an LLM whether the cited source excerpt supports each claim (supported / partial / unsupported), and score the fraction supported
   - Efficiency: wall-clock latency, LLM calls, tokens, estimated cost
2. **LLM-as-judge** with a rubric scored 1–10 per dimension, with written justification: *comprehensiveness, depth/insight, factual grounding, relevance to the query, structure/clarity*.
   - **Bias controls:** the judge model comes from a different family than the generators, temperature is 0, output is strict JSON, and judgments are **pairwise with position swapping** (A vs B and B vs A; inconsistent verdicts count as a tie). Anonymize architecture names in the judge prompt.
   - Store `judge_model` and `judge_prompt_version` with every evaluation, for reproducibility.

**Aggregation:** `overall = 0.6 × judge (normalized) + 0.4 × deterministic quality`. Efficiency is reported separately, so you can say "C is 8% better but costs 2.7× more". Rank the runs, set `winner_run_id`, and write a plain-language summary.

**Benchmark harness (`scripts/benchmark.py`)**
- Ten varied queries: factual, comparative, recent-events, technical deep-dive and contested topics.
- Run `/compare` for each, then export a results table (mean score per dimension, p50 latency, tokens, cost, win rate) to `docs/EVALUATION.md`.
- **Report only real measured numbers.** Discuss where each architecture wins, and why.

**Deliverables:** `evaluation/` module, `evaluate_comparison` job, `GET /research/compare/{id}` with scores, and `EVALUATION.md` with the benchmark table.
**Exit criteria:** `/compare` produces stored evaluations with per-metric scores, rationale and a winner. The benchmark table is in the docs.
**Interview talking point:** "I don't trust a single LLM judge, so I paired it with deterministic citation checks and swapped positions to cancel position bias."

---

## Phase 10: Hardening, testing, documentation and submission

**Goal:** Make the submission feel production-ready and easy for a reviewer to run in 5 minutes.

**Testing**
- Unit tests: tools, citation validator, metrics, budget enforcement, and each architecture's control flow (Fake LLM).
- Integration tests: repositories and worker claim/retry/reaper behaviour against real Postgres.
- E2E: start the API and worker with the Fake provider, then POST → poll → result → trace → compare. This runs in CI with no API keys.
- Targets: about 80% coverage on `agents/`, `evaluation/` and `worker/`. Ruff and mypy must be clean.

**Hardening checklist**
- [ ] No secrets in the repo (`gitleaks` pre-commit, `.env` in `.gitignore`, `.env.example` complete)
- [ ] Input validation and size limits; RFC 7807 errors everywhere
- [ ] Timeouts on every external call; retries only on idempotent or retryable failures
- [ ] Stale-job reaper tested; graceful shutdown tested
- [ ] DB connection pool sized to match worker concurrency
- [ ] SSRF guard and prompt-injection delimiting in fetch
- [ ] Optional API rate limiting (`slowapi`) on POST endpoints

**Documentation**
- `README.md`: a 5-minute quickstart (`cp .env.example .env` → `make up` → `make migrate` → `make e2e`), environment variable table, how to run without keys (`LLM_PROVIDER=fake`), how to view traces, API overview, and links to the docs below.
- `docs/ARCHITECTURES.md`: design, diagram and rationale for each architecture, plus a **measured** cost/latency/quality tradeoff table.
- `docs/EVALUATION.md`: the method, bias controls, benchmark results and their limitations.
- `docs/ASSUMPTIONS.md` and `docs/clarifications.md`: the questions asked, answers received and assumptions made.
- `docs/AI_USAGE.md` (short): where you used AI assistants and, more importantly, what you **reviewed, rejected or corrected**. The brief says this judgment is what gets evaluated.
- **MCP server (only after every graded item is done):** a `FastMCP` server at `/mcp` and over stdio with `start_research`, `get_research_status`, `get_research_result`, `compare_architectures` and `list_architectures`, plus report and trace resources, calling the same services as REST. Add a README section with a Claude Desktop config snippet.
- "Future work": a Redis or Arq queue at scale, SSE streaming of progress, auth and tenancy, a vector cache of sources, and human-feedback evaluation.

**Postman and curl**
- A collection with environment variables (`base_url`, `run_id`, `comparison_id`). Test scripts automatically capture `run_id` from the POST response, and a polling request uses `postman.setNextRequest` until the run is done.
- One folder per endpoint, plus a "Full end-to-end run" folder and a "Compare all architectures" folder. Include saved example responses.
- `scripts/e2e.sh` as the curl equivalent; optionally run the collection with `newman` in CI.

**Submission**
- A private repo with access granted to RVAI Global (or a zip), the Postman collection, and a clean, readable commit history.
- Final check: a fresh clone on a clean machine → follow the README exactly → everything works.

---

## Interview preparation (for the review call)

**5-minute live demo script**
1. `make up`, then show `docker compose ps` with all services healthy.
2. `POST /research/query` (architecture `plan_parallel`) returns 202 immediately. Point out the latency.
3. Poll `/status` to show the phases moving: planning → researching → synthesizing.
4. Open the Jaeger link from `/trace`: one trace, with parallel worker spans fanning out and the LLM token attributes.
5. `GET /result`: the structured report with validated citations.
6. `POST /research/compare`, then show the stored evaluation table and the winner with the judge rationale.
7. Close on the measured tradeoff table in `ARCHITECTURES.md`.

**Questions to rehearse**

| Likely question | Crisp answer to prepare |
|---|---|
| Why not `BackgroundTasks` or Celery? | Durability and independent scaling with no new infrastructure; the queue interface makes a broker swap a one-file change. |
| How would this scale to 1,000 concurrent runs? | Scale workers horizontally (`SKIP LOCKED` is safe across them), add a shared rate limiter (Redis), connection pooling (PgBouncer), and move to a broker if Postgres becomes the bottleneck. |
| How do you stop hallucinated citations? | Evidence notes tagged with source IDs, a deterministic citation validator, and claim-level grounding checks in evaluation. |
| How is your LLM judge not biased? | A different model family, pairwise position swapping, anonymized labels, a rubric with justification, combined with deterministic metrics. |
| What happens if the worker crashes mid-run? | The heartbeat goes stale, the reaper requeues the job up to `max_attempts`, and partial steps stay visible in the trace. |
| How do you control cost? | Per-run budgets (steps, tokens, searches), search caching, cheap models for workers and a strong model only for synthesis and judging. |
| Malicious web page content? | SSRF guard, size and time limits, and delimited source blocks with a system instruction to treat them as data. |
| Which architecture won, and why? | Answer from your benchmark data. Know the numbers. |
| What would you do with another week? | SSE progress streaming, a shared vector source cache, a human-labelled eval set, and auth/tenancy. |

**Pitfalls that cost marks**
- Architectures that are really the same loop with different prompts
- Sharing one DB session across `asyncio.gather` tasks, or making blocking HTTP calls inside async code
- Logging to stdout and calling it "observability"
- A comparison that is an opinion in the README instead of stored scores
- Committed API keys, or a README that doesn't work on a fresh clone
- Never mentioning the clarifying questions or assumptions
