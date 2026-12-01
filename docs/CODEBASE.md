# Every file, explained

A guided tour of the repository, folder by folder. Every file is listed. For how
the files work together on a real request, see [WORKFLOW.md](WORKFLOW.md).

```text
rvai/
├─ app/                  the service (API + worker share this package)
│  ├─ main.py            FastAPI app factory
│  ├─ runtime.py         per-process research runtime (models, tools)
│  ├─ api/               HTTP routes, error format, dependencies
│  ├─ gateway/           API gateway middleware (request ID, limits, auth)
│  ├─ schemas/           request/response models
│  ├─ services/          the layer routes call; owns transactions
│  ├─ core/              settings, logging, context, tracing, metrics
│  ├─ db/                SQLAlchemy models, session, repositories
│  ├─ domain/            pure domain types (states, enums, report, URLs)
│  ├─ guardrails/        input, runtime and output checks
│  ├─ orchestrator/      runs one research run start to finish
│  ├─ worker/            job queue, worker loop, reaper
│  ├─ agents/            the three LangGraph architectures + shared parts
│  ├─ llm/               AI gateway: routing, fallback, breakers, fake model
│  └─ tools/             search, fetch, evidence notes, MCP, tool registry
├─ migrations/           Alembic (database schema versions)
├─ tests/                unit/ (no database) and integration/ (Postgres)
├─ scripts/              seed, tool smoke test, Windows task runner
├─ postman/              Postman collection for every endpoint
├─ monitoring/           Prometheus config, alert rules, Grafana dashboard
├─ docs/                 requirements, design, ADRs, guides
└─ root files            Docker, compose, Make, pyproject, CI, config
```

**Dependency direction:** `api → services → db/repositories`;
`worker → orchestrator → agents → (llm, tools) → db/repositories`.
Agents never import FastAPI; routes never call a model.

---

## Root files

| File | What it is |
|------|------------|
| `README.md` | Front page: what the project is, quickstart, API table, configuration, models and tools, development tasks, links to every doc |
| `IMPLEMENTATION_PLAN.md` | The 10-phase plan with progress table, rubric mapping, and per-phase build notes and decisions |
| `pyproject.toml` | Project metadata, dependencies (FastAPI, SQLAlchemy, LangGraph, LangChain integrations, trafilatura, ddgs…), dev tools, and ruff / mypy / pytest configuration |
| `uv.lock` | Exact locked versions of every dependency, for reproducible installs |
| `.python-version` | Pins Python 3.12 for `uv` |
| `.env.example` | Every setting with a comment: database, providers and keys, model names, rate and token limits, retries, breakers, search and fetch limits, MCP, worker and research defaults. Copy to `.env` |
| `.gitignore` | Keeps `.env`, virtualenvs and caches out of git |
| `.dockerignore` | Keeps `.env`, `.git`, tests and docs out of the Docker build context |
| `Dockerfile` | One image for API, worker and migrations: Python 3.12 slim, `uv sync --frozen`, non-root user |
| `docker-compose.yml` | The local stack: `db` (Postgres, host port 5433), `migrate` (runs once), `api` (:8000), `worker` (metrics on :9464), `jaeger` (UI :16686, OTLP/HTTP :4318). `--profile monitoring` adds `prometheus` (:9090) and `grafana` (:3000). Defaults to fake providers when there is no `.env` |
| `Makefile` | Task shortcuts: `up`, `down`, `logs`, `api`, `worker`, `migrate`, `migration`, `seed`, `smoke`, `lint`, `format`, `typecheck`, `test`, `test-integration`, `check` |
| `alembic.ini` | Alembic configuration; the database URL comes from settings, never this file; ruff formats new migrations |
| `.pre-commit-config.yaml` | Hooks before each commit: whitespace fixes, YAML/TOML checks, private-key detection, ruff, gitleaks |
| `.github/workflows/ci.yml` | CI on every push: lint, format check, strict mypy, all tests against a Postgres service, gitleaks secret scan. No API keys needed |

---

## `app/` top level

| File | What it does |
|------|--------------|
| `app/__init__.py` | Marks the package |
| `app/main.py` | `create_app(settings)`: builds the FastAPI app, opens the database engine in the lifespan, sets up tracing (`setup_telemetry`), installs error handlers and gateway middleware, mounts the health, metrics and research routers, and instruments FastAPI last so the server span wraps everything. Run with `uvicorn app.main:create_app --factory` |
| `app/runtime.py` | `ResearchRuntime`: what a worker process shares between runs (AI gateway, HTTP client, search service, fetcher, MCP providers). `build()` from settings, `start()` connects MCP servers, `for_run()` returns a run's own model gateway and tools |

---

## `app/api/`: HTTP routes

| File | What it does |
|------|--------------|
| `api/__init__.py` | Marks the package |
| `api/health.py` | `GET /health` (process alive, never touches the database) and `GET /ready` (database answers `SELECT 1`, else 503) |
| `api/metrics.py` | `GET /metrics`: the API's Prometheus metrics; queue depth per job type is read from the database at scrape time |
| `api/research.py` | All research routes: submit, status, result, trace, cancel, architectures, compare, get comparison. Runs input guardrails, resolves the architecture, handles idempotency races, maps errors to problem responses |
| `api/errors.py` | One error format for the whole API (RFC 7807 `application/problem+json`): `ProblemError`, and handlers for validation errors (422 with field list), HTTP errors and unexpected errors |
| `api/deps.py` | FastAPI dependencies: a database session per request, the app settings, and `current_trace()` (traceparent and trace id handed to the worker; both empty when `OTEL_ENABLED=false`) |

## `app/gateway/`: API gateway middleware

| File | What it does |
|------|--------------|
| `gateway/__init__.py` | `install_gateway()`: adds the middleware in order (request metrics → request ID → body limit → auth → rate limit); lists paths that skip auth and rate limits (`/health`, `/ready`, `/docs`…) |
| `gateway/request_id.py` | Assigns or validates `X-Request-ID`, writes one access-log line per request, turns unhandled errors into a 500 problem that still carries the request ID |
| `gateway/body_limit.py` | Rejects bodies over `MAX_BODY_BYTES` with 413, including chunked bodies (buffered and replayed, because FastAPI would turn a mid-read error into 400) |
| `gateway/auth.py` | Optional API-key check (`X-API-Key`, constant-time comparison); off when `API_KEYS` is empty |
| `gateway/rate_limit.py` | Token-bucket rate limiting per client (API key, else IP); a stricter bucket for submit routes; 429 with `Retry-After`; memory bounded by LRU |
| `gateway/metrics.py` | `RequestMetricsMiddleware` (outermost, so rejected requests are measured too): `http_server_request_duration_seconds` labelled by route template, never the raw path |
| `gateway/_asgi.py` | Helpers shared by the middleware: read a header, send a problem response |

## `app/schemas/`: request and response models

| File | What it does |
|------|--------------|
| `schemas/__init__.py` | Marks the package |
| `schemas/research.py` | Pydantic models for the API: `QueryIn`, `BudgetIn` (with limits), `CompareIn`, `RunAccepted`, `RunStatusOut`, `RunResultOut`, `TraceOut`, `ArchitectureOut`, `CompareAccepted`, `ComparisonOut` and their parts. These shape the OpenAPI docs |

## `app/services/`: the layer routes call

| File | What it does |
|------|--------------|
| `services/__init__.py` | Marks the package |
| `services/research.py` | `submit()` (query + run + guardrail flags + job in the caller's transaction, idempotency), `progress()` (counts for `/status`), `result()`, `trace()` (step tree), `cancel()` |
| `services/comparisons.py` | `create()` (one run and job per architecture), `get()`, `start_evaluation_if_ready()` (row-locked so only the last finishing run queues the evaluation), `evaluate_placeholder()` (closes the comparison until Phase 9) |

## `app/core/`: settings, logging, tracing and metrics

| File | What it does |
|------|--------------|
| `core/__init__.py` | Marks the package |
| `core/config.py` | `Settings` (pydantic-settings): every environment variable with types and limits; blank keys count as missing; `missing_provider_keys()` for the worker's startup check; `get_settings()` cached |
| `core/context.py` | Context variables for `request_id` and `run_id`, so they reach every log line without being passed around |
| `core/logging.py` | `JsonFormatter`: one JSON object per log line with timestamp, level, message, request and run IDs, trace and span IDs, and any extra fields; `configure_logging()` |
| `core/telemetry.py` | OpenTelemetry setup: one `TracerProvider` per process (`deep-research-api` or `deep-research-worker`), OTLP/HTTP exporter (Jaeger in compose), httpx client spans, FastAPI server spans except probes and `/metrics`; `span_attributes()` turns step input and output into attributes, with prompts and answers only when `TRACE_CAPTURE_CONTENT=true` |
| `core/metrics.py` | The Prometheus catalogue in one place: request latency, queue depth and wait, runs by architecture, status and error code, run duration, model calls, latency, tokens, cost, fallbacks, rate-limit waits, breaker state, searches, MCP calls, guardrail actions. Labels are low-cardinality |

## `app/db/`: database

| File | What it does |
|------|--------------|
| `db/__init__.py` | Marks the package |
| `db/session.py` | `create_engine()` (async engine, pool sizes, JSON serializer that tolerates UUIDs and dates), `create_sessionmaker()`, `ping()` for readiness |
| `db/models.py` | The 10 tables as SQLAlchemy 2.0 models: queries, runs, plans, steps, sources, reports, guardrail events, comparisons, evaluations, jobs. Naming convention for constraints, enums as strings with CHECK constraints, cascades, `eager_defaults` |
| `db/repositories/__init__.py` | Exposes the repository modules as `repo.runs`, `repo.steps`, … |
| `db/repositories/runs.py` | Create query and run, get by ID or idempotency key, `transition()` (the only way to change a run's status: row lock + state machine + timestamps + attempt counter), `set_phase()`, `update_usage()`, `list_runs()` |
| `db/repositories/plans.py` | `add_version()` (locks the run so concurrent re-plans get consecutive numbers), `list_for_run()` |
| `db/repositories/steps.py` | `add()`, `max_seq()` (for retry-safe numbering), `list_for_run()`, `build_tree()` (nests steps under their parents for `/trace`) |
| `db/repositories/sources.py` | `upsert()` (one row per normalized URL per run; fills missing fields), `list_for_run()`, `mark_cited()` |
| `db/repositories/reports.py` | `save()` (one report per run; a retry replaces it), `get_for_run()` |
| `db/repositories/guardrail_events.py` | `record()` (stores flags, redactions and blocks, skips plain allows, counts each in `guardrail_actions_total`), `list_for_run()` |
| `db/repositories/comparisons.py` | `create()`, `get()` (with runs and evaluations, optional row lock), `all_runs_terminal()` |
| `db/repositories/jobs.py` | `enqueue()`: adds a job to the queue |

## `app/domain/`: pure domain types

| File | What it does |
|------|--------------|
| `domain/__init__.py` | Marks the package |
| `domain/run_state.py` | `RunStatus` (queued, planning, running, done, failed, cancelled), `RunPhase`, `FailureCode`, the legal transitions, `ensure_transition()` |
| `domain/enums.py` | Stored enums: `StepType`, `StepStatus` (running/ok/error), `JobType`, `JobStatus`, `ComparisonStatus` |
| `domain/report.py` | `ResearchReport` (title, summary, ≥ 2 sections, findings, limitations, open questions, citations), `Citation`, `ReportSection`, `to_markdown()` |
| `domain/urls.py` | `normalize_url()` (drops tracking parameters, fragments, default ports) and `domain_of()`; used to deduplicate sources |

## `app/guardrails/`: safety checks

| File | What it does |
|------|--------------|
| `guardrails/__init__.py` | Marks the package |
| `guardrails/base.py` | The guardrail contract (`Stage`, `Action`: allow/flag/redact/block, `GuardrailResult`) and `GuardrailPipeline` (runs a stage in order, applies redactions, stops at a block) |
| `guardrails/input.py` | `QueryHygiene` (blocks empty, too long, control characters, no words) and `PromptInjectionHeuristic` (flags "ignore previous instructions", role changes, delimiter tags, secret requests, encoded blobs) |
| `guardrails/runtime.py` | `fence_source()` wraps web and MCP text in `<source>` tags after stripping fake tags; `SOURCE_RULE` tells models that fenced text is data |
| `guardrails/output.py` | `ReportSchema` (the report must parse and have non-empty sections); runs on every report before saving |

## `app/orchestrator/`: runs one research run

| File | What it does |
|------|--------------|
| `orchestrator/__init__.py` | Marks the package |
| `orchestrator/orchestrator.py` | `RunOrchestrator.execute()`: start the run (or recover it), build the run context, run the graph under the deadline with a cancel watcher, map failures to codes (`deadline_exceeded`, `provider_unavailable`, `all_workers_failed`, `guardrail_blocked`, `internal_error`), run output guardrails and citation validation, save the report, mark cited sources, set `done`, trigger comparison evaluation. The output checks are a `guardrail.output` step next to `research.run`; the outcome goes to `research_runs_total` and `research_run_duration_seconds`, and `research.status` / `research.error_code` go on the job span |
| `orchestrator/collaborators.py` | Stand-ins used when no runtime is configured (unit tests): a model gateway and tools that fail loudly if called |

## `app/worker/`: the background worker

| File | What it does |
|------|--------------|
| `worker/__init__.py` | Marks the package |
| `worker/main.py` | Entrypoint (`python -m app.worker.main`): check keys, wait for the database, set up tracing, serve `/metrics` on `WORKER_METRICS_PORT` (9464), build the runtime (exit code 4 if the routing policy is invalid), run until SIGTERM, flush spans on exit |
| `worker/queue.py` | The Postgres queue in SQL: `claim()` (`FOR UPDATE SKIP LOCKED`), `heartbeat()`, `complete()`, `retry_or_fail()` (exponential backoff), `reap_stale()`; a claimed job carries how long it waited |
| `worker/worker.py` | `Worker`: `run_once()`/`drain()` for tests, `process()` (opens a `job.<type>` CONSUMER span from the job's `traceparent`, records queue wait, heartbeat, handler, complete or retry), handlers for research and evaluation jobs, `reap_once()` (requeue or fail runs of dead workers), `run_forever()` with bounded concurrency and graceful shutdown |

## `app/agents/`: the three architectures

| File | What it does |
|------|--------------|
| `agents/__init__.py` | Marks the package |
| `agents/base.py` | Shared contracts: `Budget`, `Usage`, `BudgetTracker` (limits by type, reserved searches, grace for the final synthesis), `BudgetExceeded`, `ArchitectureOptions` (tuning knobs from settings, e.g. `sources_per_question`, B's fan-out, C's threshold, and A's `max_nudges`, `min_sources_before_finish`, `react_prompt_tokens`), `AllWorkersFailed`, `RunContext`, and the protocols `ModelGateway`, `ResearchTools`, `StepRecorder`, `ResearchArchitecture` |
| `agents/registry.py` | `ARCHITECTURES` (react, plan_parallel, critique), `get_architecture()`, `names()` |
| `agents/common.py` | Everything the architectures share: `ResearchState` (graph state with reducers), `GraphArchitecture` base (build graph, draw Mermaid from the wiring, run with recursion and concurrency limits), `within_budget()`, `evidence_block()`, `gather_for()` (search, then read until enough sources gave evidence), `ReportDraft` and `synthesize()` |
| `agents/react.py` | Architecture A: `agent` node (worker model with tools bound), `tools` node (runs web_search, read_source, finish or MCP tools; repeat-search guard; allowlist; `finish_without_evidence` refuses `finish` until enough sources gave evidence), `synthesize`. `compact_history()` keeps the prompt under `react_prompt_tokens` by shortening the oldest tool results (search results keep their numbered titles); search snippets are capped at `SNIPPET_CHARS` (200). A text reply with at least 2 sources of evidence counts as an implicit finish (`agent.text_as_finish`); otherwise the agent is nudged, and the nudge names sources it has not read yet. Routing functions `route_after_agent()` and `route_after_tools()` (an accepted `finish` goes tools → synthesize) |
| `agents/plan_parallel.py` | Architecture B: `plan` (structured `Plan`), `worker` per sub-question via `Send` (gather evidence, `SubFinding`), `gap_check` (structured `Coverage`, one extra round), `synthesize`; routing functions |
| `agents/critique.py` | Architecture C: `outline`, `research`, `draft`, `critique` (structured `Critique`, records why it stops), `revise`, `finalize`; routing functions |
| `agents/prompts.py` | Every system prompt, with a version tag (`PROMPT_VERSION`, now `agents-v2`: the ReAct prompt asks the agent to read 1–2 results after each search) so evaluations can tell prompt versions apart |
| `agents/citations.py` | `validate_citations()`: removes `[n]` markers that point to sources the run never retrieved, rebuilds the citation list, counts valid, invalid and uncited paragraphs |
| `agents/recorder.py` | `RunRecorder`: records each step as a database row and an OpenTelemetry span; `step()` context manager, `begin()`/`end()` for callbacks, parent tracking via a context variable, retry-safe numbering, truncation, `save_plan()`. Step input and output also become `research.input.*` / `research.output.*` span attributes, and runtime guardrail steps are counted |

## `app/llm/`: the AI gateway

| File | What it does |
|------|--------------|
| `llm/__init__.py` | Marks the package |
| `llm/routing.py` | `ModelRole` (planner, worker, notes, critic, synthesizer, judge), `ModelTarget`, `RoutingPolicy` (ordered targets per role, economy routes, refuses a judge sharing the writers' family), `default_policy()` |
| `llm/models.py` | `policy_from_settings()` (primary provider, keyed fallbacks never in the judge's family, judge chain), `model_family()` (family from the model name), `ModelFactory` (builds ChatGroq / ChatGoogleGenerativeAI / ChatOpenAI-for-OpenRouter / fake, with request rate limiters, SDK retries off) |
| `llm/gateway.py` | `AIGateway` (process-wide: policy, factory, breakers, token limiters, structured-output method per provider) and `RunModelGateway` (per run: `chat_model()`, `chat()`, `structured()` with one repair retry); builds the retry → fallback chain. Breaker changes are logged and published as `circuit_breaker_state`; token-limiter waits become `token_limiter.wait` span events and `llm_rate_limit_wait_seconds` |
| `llm/callbacks.py` | `RecordingCallbackHandler`: enforces the budget before each call, records every model and tool call as a step with model, tokens and cost (`gen_ai.*` attributes, previews only with content capture on), updates model and MCP metrics, feeds the circuit breakers |
| `llm/errors.py` | `is_retryable()` (429, timeouts, 5xx, `tool_use_failed`), `is_provider_unusable()` (401/403/404, and 413 when a request is larger than the provider accepts at all; these skip to the next provider instead of retrying), `ProviderUnavailable`, `TransientProviderError` |
| `llm/circuit_breaker.py` | `CircuitBreaker` (closed → open after N failures → half-open probe) and `BreakerRegistry` (one per provider) |
| `llm/token_limiter.py` | `TokenRateLimiter`: waits to stay under a model's tokens-per-minute limit (Groq free tier, kept per model); `estimate_tokens()` counts what is actually sent (message text and tool calls, not metadata) plus an output allowance |
| `llm/schemas.py` | `StrictModel`: base for model-filled schemas; unknown fields are errors, so an echoed schema triggers a repair instead of parsing as empty |
| `llm/fake.py` | `FakeChatModel`: deterministic offline model with tool calling, schema-valid structured answers quoting the prompt's sources, and switches to simulate failures |
| `llm/schema_example.py` | `example_for()`: builds a value satisfying any JSON Schema (used by the fake model) |

## `app/tools/`: what agents can do

| File | What it does |
|------|--------------|
| `tools/__init__.py` | Marks the package |
| `tools/base.py` | MCP-shaped tool contract (`ToolSpec`, `ToolResult`, `ToolProvider`) and `ToolRegistry` (merges providers, enforces per-architecture allowlists, exposes LangChain tools) |
| `tools/research_tools.py` | `RunTools`, one per run: `search()` (reserve budget, search, store and number sources), `read()` (fetch, skip thin pages, extract verified notes), `notes_for()`, `sources()`, `langchain_tools()` (web_search, read_source, finish, plus MCP tools when allowed) |
| `tools/search.py` | `TavilySearch`, `DuckDuckGoSearch`, `FakeSearch`, and `SearchService` (fallback chain, breakers, cache; outcomes counted in `search_requests_total`); `build_search_service()` |
| `tools/fetch.py` | `assert_public_url()` (SSRF guard), `Fetcher` (manual redirects, size and time caps, content-type check, trafilatura extraction), `FakeFetcher` |
| `tools/notes.py` | `EvidenceNote(s)`, `extract_notes()` (fenced prompt to the notes model), `quote_in_text()` (verbatim-quote check) |
| `tools/mcp.py` | Known MCP servers, `server_configs()` (allowlist only), `McpToolProvider` (loads tools via `langchain-mcp-adapters`, fences their output) |
| `tools/fake_web.py` | A deterministic fake web on example.org: search results and page text for any query, for offline runs |

---

## `migrations/`

| File | What it does |
|------|--------------|
| `migrations/env.py` | Alembic environment: async engine, URL from settings (or set by tests), compares types |
| `migrations/script.py.mako` | Template for new migration files |
| `migrations/versions/0001_initial_schema.py` | The initial schema: all tables, indexes (including partial indexes for the queue), named CHECK constraints, and the circular foreign key added after both tables exist |

## `scripts/`

| File | What it does |
|------|--------------|
| `scripts/dev.ps1` | Windows twin of the Makefile: `./scripts/dev.ps1 up`, `check`, `smoke "question"`… |
| `scripts/seed.py` | Inserts one finished demo run (plan, steps, sources, report) marked "[demo]", through the real repositories and recorder |
| `scripts/tool_smoke.py` | Runs the real tool chain once with your providers: search, read two sources, verified notes, one structured model call; prints everything |

## `postman/`

| File | What it does |
|------|--------------|
| `postman/deep-research.postman_collection.json` | Every endpoint, grouped: health, research run (submit stores `run_id`; poll repeats until done), compare, and error examples. Variables: `base_url`, `query`, `architecture` |

---

## `tests/`

Unit tests need no database; integration tests use a separate `research_test`
database that is created and migrated automatically and truncated before each test.

| File | What it tests |
|------|---------------|
| `tests/conftest.py` | Autouse fixture: fake providers and fresh settings for every test |
| `tests/fakes.py` | `MemoryRecorder`: in-memory recorder with the same API as `RunRecorder` |
| `tests/fixtures/mcp_echo_server.py` | A tiny real MCP server (stdio) whose output contains a fake `</source>` tag |
| `tests/unit/test_ai_gateway.py` | Routing, retries, fallback, breakers, fail-fast client errors, 404 fallback, structured repair, economy mode, budget stops, token limiter, policy from settings, model families |
| `tests/unit/test_budget.py` | Budget limits, limit types, reserved searches, grace for synthesis |
| `tests/unit/test_circuit_breaker.py` | Breaker states and the registry |
| `tests/unit/test_config.py` | Settings validation, blank keys, secret hiding, JSON list parsing |
| `tests/unit/test_gateway.py` | Request IDs, body limits (including chunked), auth, rate limits, 500 problems |
| `tests/unit/test_graphs_and_citations.py` | Citation validation, each graph's documented shape, routing functions |
| `tests/unit/test_guardrails.py` | Guardrail pipeline: redaction, blocking, stages |
| `tests/unit/test_health.py` | `/health` and `/ready` without a database |
| `tests/unit/test_input_guardrails.py` | Query hygiene and injection flagging |
| `tests/unit/test_logging.py` | JSON log fields and context |
| `tests/unit/test_report.py` | Report model and Markdown rendering |
| `tests/unit/test_routing.py` | Routing policy rules |
| `tests/unit/test_run_state.py` | Legal and illegal status transitions |
| `tests/unit/test_search_fetch_notes.py` | Tavily mapping, search fallback and cache, SSRF blocking, redirects, extraction, truncation, fencing, quote checks, schema examples |
| `tests/unit/test_telemetry.py` | Span attributes keep numbers and labels but not content; breaker changes reach the gauge; request metrics use the route template |
| `tests/unit/test_tool_registry.py` | Tool registry, allowlist, duplicates |
| `tests/unit/test_urls.py` | URL normalization |
| `tests/integration/conftest.py` | Test database setup, app settings, HTTP client over ASGI, offline runtime, worker |
| `tests/integration/test_api.py` | Every endpoint's success and error responses |
| `tests/integration/test_architectures.py` | Each architecture's control flow on the offline providers; budget-limited runs |
| `tests/integration/test_end_to_end.py` | Submit → worker → result → trace for all three; compare; cancel; deadline; graph errors |
| `tests/integration/test_mcp.py` | MCP tools against a real stdio server: discovery, calls, fencing, allowlist |
| `tests/integration/test_observability.py` | One run is one connected trace from the API span to the worker's spans; a failed run marks its job span as an error; `/metrics` exposes the catalogue |
| `tests/integration/test_migrations.py` | Upgrade/downgrade round trip and no model drift |
| `tests/integration/test_ready_with_database.py` | `/ready` returns 200 with a real database |
| `tests/integration/test_recorder.py` | Step nesting in parallel branches, errors, running state, retries, truncation |
| `tests/integration/test_repositories.py` | Every repository against Postgres: transitions, constraints, cascades, concurrency |
| `tests/integration/test_seed.py` | The seed script creates a complete demo run |
| `tests/integration/test_tools.py` | Run tools on the database: search dedup, reads, failed fetches, LangChain tools, provider outage mapping |
| `tests/integration/test_worker.py` | Queue claims, retries, heartbeats, reaper |

---

## `monitoring/`

Used by `docker compose --profile monitoring up -d`.

| File | What it does |
|------|--------------|
| `monitoring/prometheus.yml` | Scrapes the API (`api:8000/metrics`) and the worker (`worker:9464/metrics`) every 15 s; loads the alert rules |
| `monitoring/alerts.yml` | 6 alert rules: `QueueBacklog`, `RunFailureRateHigh`, `CircuitBreakerOpen`, `FallbackRateHigh`, `GuardrailBlocksSpike`, `SubmitLatencySLO` (submit p95 over 200 ms) |
| `monitoring/grafana/provisioning/datasources/prometheus.yml` | Adds Prometheus as Grafana's data source |
| `monitoring/grafana/provisioning/dashboards/dashboards.yml` | Tells Grafana to load dashboards from the mounted folder |
| `monitoring/grafana/dashboards/deep-research.json` | The 19-panel dashboard: runs and success rate, queue depth and wait, run duration, failures by code, model calls, latency, tokens, cost, fallbacks, breakers, guardrails, searches, API latency, MCP calls, rate-limit waits |

---

## `docs/`

| File | What it is |
|------|------------|
| `docs/REQUIREMENTS.md` | Requirements with IDs, acceptance criteria, owning phase and status |
| `docs/ASSUMPTIONS.md` | Ambiguities and the assumption made for each |
| `docs/clarifications.md` | Questions sent to the hiring team and their answers |
| `docs/ARCHITECTURE.md` | System design: components, lifecycle, gateways, router, guardrails, observability, data model, API contract, failure modes, scaling, MCP |
| `docs/ARCHITECTURES.md` | The three agent architectures, their graphs and expected tradeoffs |
| `docs/PHASES.md` | Every phase explained, with diagrams |
| `docs/WORKFLOW.md` | One request end to end, file by file |
| `docs/CODEBASE.md` | This file |
| `docs/INTERVIEW_SCRIPT.md` | How to present the project and answer questions |
| `docs/Deep_Research_Platform_Guide.pdf` | PHASES, WORKFLOW, CODEBASE and INTERVIEW_SCRIPT combined into one printable PDF, with the diagrams drawn |
| `docs/adr/README.md` | Index of decision records |
| `docs/adr/000-template.md` | Template for new decision records |
| `docs/adr/001-postgres-job-queue.md` | Why a Postgres queue with `SKIP LOCKED` instead of background tasks or Celery |
| `docs/adr/002-opentelemetry-observability.md` | Why OpenTelemetry and Jaeger; one trace per run across processes |
| `docs/adr/003-ai-gateway-router-fallback.md` | Why role-based routing, fallback chains and circuit breakers |
| `docs/adr/004-search-provider.md` | Why Tavily with DuckDuckGo fallback |
| `docs/adr/005-evaluation-method.md` | Why hybrid deterministic metrics plus a bias-controlled pairwise judge |
| `docs/adr/006-layered-guardrails.md` | Why guardrails at input, runtime and output |
| `docs/adr/007-in-process-api-gateway.md` | Why gateway duties are middleware instead of a separate service |
| `docs/adr/008-model-context-protocol.md` | MCP for agent tools and as a second interface |
| `docs/adr/009-langgraph-langchain.md` | LangGraph for the architectures, LangChain for integrations |
| `docs/adr/010-string-enums-with-check-constraints.md` | Why enums are strings with CHECK constraints |
