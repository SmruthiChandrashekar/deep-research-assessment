# Every file, explained

A guided tour of the repository, folder by folder. Every file is listed. For how
the files work together on a real request, see [WORKFLOW.md](WORKFLOW.md).

```text
rvai/
├─ app/                  the service (API + worker share this package)
│  ├─ main.py            FastAPI app factory
│  ├─ runtime.py         per-process research runtime (models, tools)
│  ├─ mcp_server.py      the platform as an MCP server (/mcp and stdio)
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
│  ├─ evaluation/        scoring comparisons: metrics, grounding, pairwise judge
│  ├─ llm/               AI gateway: routing, fallback, breakers, fake model
│  └─ tools/             search, fetch, evidence notes, MCP, tool registry
├─ migrations/           Alembic (database schema versions)
├─ tests/                unit/ (no database), integration/ (Postgres), e2e/ (running stack)
├─ scripts/              seed, tool smoke test, benchmark, end-to-end, Windows task runner
├─ postman/              Postman collection for every endpoint
├─ monitoring/           Prometheus config, alert rules, Grafana dashboard
├─ docs/                 requirements, design, ADRs, guides
└─ root files            Docker, compose, Make, pyproject, CI, config
```

**Dependency direction:** `api → services → db/repositories`;
`worker → orchestrator → agents → (llm, tools) → db/repositories`;
`worker → evaluation → (llm, db)`.
Agents never import FastAPI; routes never call a model.

---

## Root files

| File | What it is |
|------|------------|
| `README.md` | Front page: what the project is, 5-minute quickstart (`make e2e`), API table, Postman, MCP with a Claude Desktop config, configuration, models and tools, development tasks, future work, links to every doc |
| `IMPLEMENTATION_PLAN.md` | The 10-phase plan with progress table, rubric mapping, and per-phase build notes and decisions |
| `pyproject.toml` | Project metadata, dependencies (FastAPI, SQLAlchemy, LangGraph, LangChain integrations, trafilatura, ddgs…), dev tools, and ruff / mypy / pytest configuration (markers `integration` and `e2e`; e2e is excluded unless `-m e2e`) |
| `uv.lock` | Exact locked versions of every dependency, for reproducible installs |
| `.python-version` | Pins Python 3.12 for `uv` |
| `.env.example` | Every setting with a comment: database, providers and keys, model names, rate and token limits, retries, breakers, search and fetch limits, MCP, worker and research defaults. Copy to `.env` |
| `.gitignore` | Keeps `.env`, virtualenvs and caches out of git |
| `.dockerignore` | Keeps `.env`, `.git`, tests and docs out of the Docker build context |
| `Dockerfile` | One image for API, worker and migrations: Python 3.12 slim, `uv sync --frozen`, non-root user |
| `docker-compose.yml` | The local stack: `db` (Postgres, host port 5433), `migrate` (runs once), `api` (:8000), `worker` (metrics on :9464), `jaeger` (UI :16686, OTLP/HTTP :4318; traces kept on disk for 7 days in the `jaegerdata` volume, prepared by the one-shot `jaeger-init`). `--profile monitoring` adds `prometheus` (:9090) and `grafana` (:3000). Defaults to fake providers when there is no `.env` |
| `Makefile` | Task shortcuts: `up`, `down`, `logs`, `api`, `worker`, `migrate`, `migration`, `seed`, `smoke`, `lint`, `format`, `typecheck`, `test`, `test-integration`, `check`, `e2e` (curl script, then `pytest -m e2e`, against the running stack), `mcp-stdio` |
| `alembic.ini` | Alembic configuration; the database URL comes from settings, never this file; ruff formats new migrations |
| `.pre-commit-config.yaml` | Hooks before each commit: whitespace fixes, YAML/TOML checks, private-key detection, ruff, gitleaks |
| `.github/workflows/ci.yml` | CI on every push: lint, format check, strict mypy, all tests against a Postgres service, gitleaks secret scan, and an `e2e` job that boots the real compose stack with fake providers and runs `scripts/e2e.sh`, `pytest -m e2e` and the Postman collection through newman. No API keys needed |

---

## `app/` top level

| File | What it does |
|------|--------------|
| `app/__init__.py` | Marks the package |
| `app/main.py` | `create_app(settings)`: builds the FastAPI app, opens the database engine in the lifespan, sets up tracing (`setup_telemetry`), installs error handlers and gateway middleware, mounts the health, metrics and research routers and the MCP server at `/mcp` (its session manager runs in the lifespan), and instruments FastAPI last so the server span wraps everything. Run with `uvicorn app.main:create_app --factory` |
| `app/mcp_server.py` | The platform as an MCP server (FastMCP): 7 tools (`list_architectures`, `start_research`, `get_research_status`, `get_research_result`, `cancel_research`, `compare_architectures`, `get_comparison`) and 2 resources (`research://runs/{run_id}/report` and `/trace`). `mount_mcp()` serves streamable HTTP at `/mcp` behind the gateway, with DNS-rebinding protection (`MCP_ALLOWED_HOSTS`); `python -m app.mcp_server` serves stdio with logs on stderr. Tools call the REST API in-process through an httpx ASGI client, so REST errors become MCP tool errors; calls are counted in `mcp_server_requests_total` |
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
| `services/comparisons.py` | `create()` (one run per architecture; with `COMPARISON_SEQUENTIAL=true`, the default, only the first gets a job), `get()`, `advance()` (called whenever a run ends, under a row lock: queues the next waiting run, or the `evaluate_comparison` job once every run has ended, continuing the comparison's trace) |

## `app/core/`: settings, logging, tracing and metrics

| File | What it does |
|------|--------------|
| `core/__init__.py` | Marks the package |
| `core/config.py` | `Settings` (pydantic-settings): every environment variable with types and limits; blank keys count as missing; `missing_provider_keys()` for the worker's startup check; `LOG_STREAM` (stderr for the stdio MCP server) and `MCP_ALLOWED_HOSTS`; `get_settings()` cached |
| `core/context.py` | Context variables for `request_id` and `run_id`, so they reach every log line without being passed around |
| `core/logging.py` | `JsonFormatter`: one JSON object per log line with timestamp, level, message, request and run IDs, trace and span IDs, and any extra fields, with secrets masked in messages, fields and tracebacks; `configure_logging()` |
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
| `guardrails/output.py` | `ReportSchema` (the report must parse and have non-empty sections) and `SecretRedaction` (`secret_redaction`: masks credential-shaped strings in the report); runs on every report before saving |
| `guardrails/secrets.py` | `SECRET_PATTERNS` (Groq, OpenAI/OpenRouter/Anthropic, Gemini, Tavily, GitHub, AWS, Slack, bearer tokens, private keys), `redact_text()` and `redact()` (walks nested values); used by the output guardrail and the log formatter |

## `app/orchestrator/`: runs one research run

| File | What it does |
|------|--------------|
| `orchestrator/__init__.py` | Marks the package |
| `orchestrator/orchestrator.py` | `RunOrchestrator.execute()`: start the run (or recover it), build the run context, run the graph under the deadline with a cancel watcher, map failures to codes (`deadline_exceeded`, `provider_unavailable`, `all_workers_failed`, `guardrail_blocked`, `internal_error`), run output guardrails and citation validation, save the report, mark cited sources, set `done`, and advance the run's comparison (next run or evaluation). The output checks are a `guardrail.output` step next to `research.run`; the outcome goes to `research_runs_total` and `research_run_duration_seconds`, and `research.status` / `research.error_code` go on the job span |
| `orchestrator/collaborators.py` | Stand-ins used when no runtime is configured (unit tests): a model gateway and tools that fail loudly if called |

## `app/worker/`: the background worker

| File | What it does |
|------|--------------|
| `worker/__init__.py` | Marks the package |
| `worker/main.py` | Entrypoint (`python -m app.worker.main`): check keys, wait for the database, set up tracing, serve `/metrics` on `WORKER_METRICS_PORT` (9464), build the runtime (exit code 4 if the routing policy is invalid), run until SIGTERM, flush spans on exit |
| `worker/queue.py` | The Postgres queue in SQL: `claim()` (`FOR UPDATE SKIP LOCKED`), `heartbeat()`, `complete()`, `retry_or_fail()` (exponential backoff), `reap_stale()`; a claimed job carries how long it waited |
| `worker/worker.py` | `Worker`: `run_once()`/`drain()` for tests, `process()` (opens a `job.<type>` CONSUMER span from the job's `traceparent`, records queue wait, heartbeat, handler, complete or retry), handlers for research jobs and `evaluate_comparison` jobs (`app/evaluation/evaluator.py`), `reap_once()` (requeue or fail runs of dead workers), `run_forever()` with bounded concurrency and graceful shutdown |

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
| `agents/architectures.ipynb` | Notebook that draws the three architectures' LangGraph graphs from their real wiring (empty nodes, so no models, keys or database). Run with the project's `.venv` kernel; images come from mermaid.ink, with the Mermaid source as an offline fallback. Kept out of the Docker image |

## `app/evaluation/`: scoring a comparison

| File | What it does |
|------|--------------|
| `evaluation/__init__.py` | Package overview: two layers (measured metrics and a pairwise judge), combined by `scoring.py`, run by `evaluator.py` |
| `evaluation/metrics.py` | `RunEvidence` and `SourceEvidence` (what a run stored), `claims()` and `sample_claims()` (up to 8 cited sentences, seeded by the run id), `measured()` (citation validity and density, source coverage with full credit at `COVERAGE_TARGET` = 5, distinct domains, efficiency), `quality_score()` (mean of validity, density, coverage, grounding; grounding left out if unchecked) |
| `evaluation/judge.py` | `check_grounding()` (one judge call per run labels each sampled claim supported, partial or unsupported against the cited sources' stored text) and `judge_pair()` (rubric and preference, both orders, blind A/B; disagreeing orders become a tie flagged as position bias) |
| `evaluation/scoring.py` | `judge_component()` (0.5 × rubric scaled to 0–1 + 0.5 × win rate), `score_runs()` (overall = 100 × (0.6 × judge + 0.4 × quality), or 100 × quality without a judge; failed runs 0 and last; ties go to fewer tokens), `summarize()` (plain-language summary) |
| `evaluation/evaluator.py` | `evaluate_comparison()`: load the runs (short transaction), evaluate with no transaction open while models are called, store one `evaluations` row per run plus winner and summary under a row lock (a retry replaces earlier rows). `SpanRecorder` makes judge calls spans in the comparison's trace; a judge outage still completes on measured metrics |
| `evaluation/prompts.py` | The rubric, the pairwise and grounding prompts, and `JUDGE_PROMPT_VERSION` (`judge-v1`, stored with each evaluation) |
| `evaluation/schemas.py` | Strict judge output schemas: `DimensionScores`, `PairVerdict`, `ClaimLabel`, `GroundingVerdict` |

## `app/llm/`: the AI gateway

| File | What it does |
|------|--------------|
| `llm/__init__.py` | Marks the package |
| `llm/routing.py` | `ModelRole` (planner, worker, notes, critic, synthesizer, judge), `ModelTarget`, `ModelTarget.key` (`provider:model`, the circuit-breaker key), `RoutingPolicy` (ordered targets per role; skips open breakers by provider or by model; economy routes move planner and critic to the fast chain and keep every fallback; refuses a judge sharing the writers' family), `default_policy()` |
| `llm/models.py` | `policy_from_settings()` (primary provider, then that provider's other model (20b ↔ 120b), then keyed fallbacks never in the judge's family; judge chain), `model_family()` (family from the model name), `ModelFactory` (builds ChatGroq / ChatGoogleGenerativeAI / ChatOpenAI-for-OpenRouter / fake, with request rate limiters, SDK retries off) |
| `llm/gateway.py` | `AIGateway` (process-wide: policy, factory, breakers, token limiters, structured-output method per provider) and `RunModelGateway` (per run: `chat_model()`, `chat()`, `structured()` with one repair retry); builds the retry → fallback chain. Breaker changes are logged and published as `circuit_breaker_state`; token-limiter waits become `token_limiter.wait` span events and `llm_rate_limit_wait_seconds` |
| `llm/callbacks.py` | `RecordingCallbackHandler`: enforces the budget before each call, records every model and tool call as a step with model, tokens and cost (`gen_ai.*` attributes, previews only with content capture on), updates model and MCP metrics, feeds the circuit breakers |
| `llm/errors.py` | `is_retryable()` (429, timeouts, 5xx, and bad generations), `is_bad_generation()` (Groq's `tool_use_failed` / `json_validate_failed`: retried and fallen back on, but never counted toward the circuit breaker), `is_provider_unusable()` (401/403/404, 413 when a request is larger than the provider accepts at all, and daily-quota 429s via `is_daily_quota()`; these skip to the next target instead of retrying), `ProviderUnavailable`, `TransientProviderError` |
| `llm/circuit_breaker.py` | `CircuitBreaker` (closed → open after N failures → half-open probe) and `BreakerRegistry` (one per key: `provider:model` for models, `search:<provider>` for search) |
| `llm/token_limiter.py` | `TokenRateLimiter`: waits to stay under a model's tokens-per-minute limit (Groq free tier, kept per model); `estimate_tokens()` counts what is actually sent (message text and tool calls, not metadata) plus an output allowance |
| `llm/schemas.py` | `StrictModel`: base for model-filled schemas; unknown fields are errors, so an echoed schema triggers a repair instead of parsing as empty |
| `llm/fake.py` | `FakeChatModel`: deterministic offline model with tool calling, schema-valid structured answers quoting the prompt's sources, and switches to simulate failures |
| `llm/schema_example.py` | `example_for()`: builds a value satisfying any JSON Schema (used by the fake model) |

## `app/tools/`: what agents can do

| File | What it does |
|------|--------------|
| `tools/__init__.py` | Marks the package |
| `tools/base.py` | MCP-shaped tool contract (`ToolSpec`, `ToolResult`, `ToolProvider`) and `ToolRegistry` (merges providers, enforces per-architecture allowlists, exposes LangChain tools) |
| `tools/research_tools.py` | `RunTools`, one per run: `search()` (reserve budget, search, store and number sources), `read()` (fetch, skip thin pages, extract verified notes; stores the same `NOTES_MAX_CHARS_PER_SOURCE` characters the notes model read, for the grounding check), `notes_for()`, `sources()`, `langchain_tools()` (web_search, read_source, finish, plus MCP tools when allowed) |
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
| `scripts/dev.ps1` | Windows twin of the Makefile: `./scripts/dev.ps1 up`, `check`, `e2e`, `mcp-stdio`, `smoke "question"`… |
| `scripts/e2e.sh` | End-to-end check of a running stack with curl: health, guardrail 422, submit, poll, report, trace, compare, metrics, MCP; waits for `Retry-After` on 429. `BASE_URL` and `API_KEY` optional |
| `scripts/e2e.ps1` | The same walkthrough in PowerShell (works on Windows PowerShell 5.1) |
| `scripts/benchmark.py` | Runs 10 queries (2 per category) through `/research/compare`, waits for each evaluation, writes per-architecture medians into `docs/EVALUATION.md` and raw results to `docs/benchmark_results.json`; `--limit`, `--only`, `--append`, `--dry-run` |
| `scripts/seed.py` | Inserts one finished demo run (plan, steps, sources, report) marked "[demo]", through the real repositories and recorder |
| `scripts/tool_smoke.py` | Runs the real tool chain once with your providers: search, read two sources, verified notes, one structured model call; prints everything |

## `postman/`

| File | What it does |
|------|--------------|
| `postman/deep-research.postman_collection.json` | 6 folders (health and metrics, full end-to-end run, compare, cancel, MCP, errors), 17 requests each with tests, 16 saved example responses, polls that repeat until done, an `X-Request-ID` check on every response. Variables: `base_url`, `api_key` (collection auth), `query`, `architecture`, `run_id`, `comparison_id`, `cancel_run_id` |

---

## `tests/`

Unit tests need no database; integration tests use a separate `research_test`
database that is created and migrated automatically and truncated before each test.
End-to-end tests (`tests/e2e/`) need a running stack and run only with `-m e2e`.

| File | What it tests |
|------|---------------|
| `tests/conftest.py` | Autouse fixture: fake providers and fresh settings for every test |
| `tests/fakes.py` | `MemoryRecorder`: in-memory recorder with the same API as `RunRecorder` |
| `tests/fixtures/mcp_echo_server.py` | A tiny real MCP server (stdio) whose output contains a fake `</source>` tag |
| `tests/unit/test_ai_gateway.py` | Routing, retries, fallback, breakers, fail-fast client errors, 404 fallback, structured repair, economy mode, budget stops, token limiter, policy from settings, model families |
| `tests/unit/test_budget.py` | Budget limits, limit types, reserved searches, grace for synthesis |
| `tests/unit/test_circuit_breaker.py` | Breaker states and the registry |
| `tests/unit/test_config.py` | Settings validation, blank keys, secret hiding, JSON list parsing |
| `tests/unit/test_evaluation.py` | Claim extraction and seeded sampling, measured metrics, quality without grounding, inconsistent verdicts as ties, ranking (failed runs last), judge-less scoring and summary |
| `tests/unit/test_gateway.py` | Request IDs, body limits (including chunked), auth, rate limits, 500 problems |
| `tests/unit/test_graphs_and_citations.py` | Citation validation, each graph's documented shape, routing functions |
| `tests/unit/test_guardrails.py` | Guardrail pipeline: redaction, blocking, stages |
| `tests/unit/test_health.py` | `/health` and `/ready` without a database |
| `tests/unit/test_input_guardrails.py` | Query hygiene and injection flagging |
| `tests/unit/test_logging.py` | JSON log fields and context |
| `tests/unit/test_report.py` | Report model and Markdown rendering |
| `tests/unit/test_routing.py` | Routing policy rules: fallback order, open breakers per provider or per model, economy routes, judge independence |
| `tests/unit/test_run_state.py` | Legal and illegal status transitions |
| `tests/unit/test_search_fetch_notes.py` | Tavily mapping, search fallback and cache, SSRF blocking, redirects, extraction, truncation, fencing, quote checks, schema examples |
| `tests/unit/test_telemetry.py` | Span attributes keep numbers and labels but not content; breaker changes reach the gauge; request metrics use the route template |
| `tests/unit/test_secret_redaction.py` | Known key formats masked, ordinary text untouched, nested values, a key copied into a report, the output pipeline, log lines |
| `tests/unit/test_tool_registry.py` | Tool registry, allowlist, duplicates |
| `tests/unit/test_urls.py` | URL normalization |
| `tests/unit/test_worker_main.py` | Worker entrypoint: exit 2 without keys, 3 without a database, 4 on an invalid routing policy, clean start and stop with metrics, Ctrl+C exits 0 |
| `tests/e2e/test_live_stack.py` | Against a running stack (`E2E_BASE_URL`): submit, poll, result and trace; a judged comparison; problem+json errors; metrics and MCP |
| `tests/integration/conftest.py` | Test database setup, app settings, HTTP client over ASGI (the app lifespan runs in its own task, as under a server, which the MCP task group needs), offline runtime, worker |
| `tests/integration/test_api.py` | Every endpoint's success and error responses |
| `tests/integration/test_architectures.py` | Each architecture's control flow on the offline providers; budget-limited runs |
| `tests/integration/test_comparison_evaluation.py` | A consistent judge decides the winner (judge calls traced); position bias cancelled by swapping orders; an unavailable judge still completes on measured metrics; sequential runs skip cancelled ones |
| `tests/integration/test_end_to_end.py` | Submit → worker → result → trace for all three; compare; cancel; deadline; graph errors |
| `tests/integration/test_mcp.py` | MCP tools against a real stdio server: discovery, calls, fencing, allowlist |
| `tests/integration/test_observability.py` | One run is one connected trace from the API span to the worker's spans; a failed run marks its job span as an error; `/metrics` exposes the catalogue |
| `tests/integration/test_mcp_server.py` | The inbound MCP server over real JSON-RPC: tools listed with descriptions, a research run through MCP, REST errors as tool errors, the gateway's API key, untrusted Host headers rejected |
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
| `docs/AI_USAGE.md` | Where AI assistants were used, how their output was reviewed and verified, and what was corrected |
| `docs/clarifications.md` | Questions sent to the hiring team and their answers |
| `docs/ARCHITECTURE.md` | System design: components, lifecycle, gateways, router, guardrails, observability, data model, API contract, failure modes, scaling, MCP |
| `docs/EVALUATION.md` | How comparisons are scored (measured metrics, grounding, pairwise judge, score formula, limits), the benchmark table written by `scripts/benchmark.py`, and what the measured comparison shows |
| `docs/benchmark_results.json` | Raw benchmark results (every comparison, run and evaluation), written by `scripts/benchmark.py` |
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
