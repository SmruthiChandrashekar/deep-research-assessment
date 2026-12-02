# deep-research-assessment

An API-only service that takes one research question, plans and runs a multi-step
web research process in the background with one of three agent architectures, and
returns a cited report. Every run, plan, step, source and report is stored in
PostgreSQL and traced with OpenTelemetry.

**Stack:** Python 3.12 · FastAPI · PostgreSQL 16 · SQLAlchemy 2.0 (async) ·
LangGraph · LangChain · OpenTelemetry · uv

> **Status:** All ten phases done. Three LangGraph architectures produce cited
> reports through an AI gateway with routing, fallback and circuit breakers; runs
> are queued in Postgres and traced end to end in Jaeger; `/compare` stores a
> bias-controlled judged evaluation; the platform is also an MCP server. 247
> tests (89% coverage), an end-to-end suite against the Docker stack, and a Postman collection.
> Measured results and their limits: [docs/EVALUATION.md](docs/EVALUATION.md).
> Start with [docs/PHASES.md](docs/PHASES.md) and [docs/WORKFLOW.md](docs/WORKFLOW.md);
> plan in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

## Design at a glance

- **Three agent architectures as LangGraph graphs** that differ in who decides the
  next step: a ReAct cycle, a planner with parallel workers (`Send` fan-out), and a
  draft-critique-revise loop.
- **Durable background execution:** a Postgres job queue and a separate worker; a
  run orchestrator owns the run lifecycle.
- **AI gateway:** a model router picks LangChain chat models by role, with fallback
  providers and circuit breakers.
- **Guardrails** at input, runtime and output.
- **API gateway layer:** request IDs, optional API keys, rate limits, idempotency,
  one error format.
- **Observability and monitoring:** one trace per run in Jaeger, plus metrics,
  correlated JSON logs and SLOs.
- **MCP:** an MCP-compatible tool registry (via `langchain-mcp-adapters`), and the
  platform exposed as an MCP server.
- **Evaluation:** deterministic metrics plus a bias-controlled pairwise LLM judge,
  stored per comparison.

## Quickstart

Requirements: [uv](https://docs.astral.sh/uv/) and Docker. On Windows without
`make`, use `./scripts/dev.ps1 <target>` with the same target names.

```bash
make install        # uv sync + pre-commit hooks
make up             # db, migrations, jaeger, api, worker (builds the image)
make e2e            # curl walkthrough + end-to-end tests against the stack
```

`make e2e` submits a run, polls it, reads the report and trace, runs a comparison,
and checks metrics and MCP, printing each step (about a minute with fake
providers). The same walkthrough is in Postman: import
[postman/deep-research.postman_collection.json](postman/deep-research.postman_collection.json)
and run its folders in order.

With no `.env` file the stack uses offline fake providers, so it runs with no API
keys: reports are built from a small offline corpus, which exercises every code
path but isn't real research. To use real providers, copy `.env.example` to `.env`
and fill in the keys (free tiers of Groq, Gemini and Tavily are enough).

| URL | What |
|-----|------|
| http://localhost:8000/docs | OpenAPI docs |
| http://localhost:8000/health | Liveness (process is up) |
| http://localhost:8000/ready | Readiness (database answers), 503 otherwise |
| http://localhost:16686 | Jaeger trace UI: one trace per run |
| http://localhost:8000/metrics | API metrics (Prometheus format) |
| http://localhost:9464/metrics | Worker metrics (runs, models, tokens, guardrails) |
| http://localhost:9090 | Prometheus with alert rules (`--profile monitoring`) |
| http://localhost:3000 | Grafana dashboard (`--profile monitoring`) |

### Running without Docker

```bash
uv sync
docker compose up -d db                 # or any local Postgres 16
make api                                # uvicorn with reload on :8000
make worker                             # in a second terminal
```

## Using the API

```bash
# Submit (returns 202 at once)
curl -s -X POST localhost:8000/research/query -H 'Content-Type: application/json'   -d '{"query": "What are the tradeoffs of solid-state batteries for EVs?", "architecture": "plan_parallel"}'

# Poll until status is done, then read the report and the trace
curl -s localhost:8000/research/<run_id>/status
curl -s localhost:8000/research/<run_id>/result
curl -s localhost:8000/research/<run_id>/trace

# Run one query on every architecture
curl -s -X POST localhost:8000/research/compare -H 'Content-Type: application/json'   -d '{"query": "Is nuclear power cheaper than solar over 30 years?"}'
```

| Method | Route | Returns |
|--------|-------|---------|
| POST | `/research/query` | 202 with `run_id` and links; `Idempotency-Key` header supported |
| GET | `/research/{id}/status` | Status (`queued`, `planning`, `running`, `done`, `failed`, `cancelled`), phase, progress, error |
| GET | `/research/{id}/result` | 200 report, sources and architecture; 202 while running; 409 if failed or cancelled |
| GET | `/research/{id}/trace` | Step tree, plan versions, guardrail events, trace id |
| POST | `/research/{id}/cancel` | 202; a running run stops within seconds |
| GET | `/research/architectures` | The three architectures with their graph as Mermaid |
| POST | `/research/compare` | 202 with one run per architecture |
| GET | `/research/compare/{id}` | Run statuses, then evaluations and winner |

Errors use `application/problem+json`; every response has `X-Request-ID`. Full
interactive docs: http://localhost:8000/docs.

## Postman

[postman/deep-research.postman_collection.json](postman/deep-research.postman_collection.json)
has six folders: health and metrics; a **full end-to-end run** (submit stores
`run_id`, the poll request repeats itself with `postman.setNextRequest` until the
run is final, then result and trace); **compare all architectures** (polls until
the evaluation is stored); cancel; MCP; and error examples. Every request has
tests and a saved example response. Variables: `base_url`, `api_key` (when API keys
are on), `query`, `architecture`. CI runs it with `newman`.

## MCP server

The platform is also an MCP server, so Claude Desktop, an IDE or another agent can
use it as a tool. Seven tools (`start_research`, `get_research_status`,
`get_research_result`, `cancel_research`, `compare_architectures`, `get_comparison`,
`list_architectures`) and two resources (`research://runs/{id}/report`,
`research://runs/{id}/trace`). They call the REST API in-process, so validation,
guardrails, idempotency and errors are identical.

- **Streamable HTTP** at `http://localhost:8000/mcp`, behind the gateway layer (API
  key, rate limits) with DNS-rebinding protection (`MCP_ALLOWED_HOSTS`).
- **stdio** for clients that launch a process: `make mcp-stdio`. Claude Desktop
  (`claude_desktop_config.json`), with the stack's database and worker running:

```json
{
  "mcpServers": {
    "deep-research": {
      "command": "uv",
      "args": ["--directory", "C:/path/to/deep-research-assessment", "run", "python", "-m", "app.mcp_server"],
      "env": { "DATABASE_URL": "postgresql+asyncpg://research:research@localhost:5433/research" }
    }
  }
}
```

The platform is also an MCP *client*: allowlisted MCP servers' tools can be offered
to the ReAct agent (`MCP_SERVERS`, see "Models and tools").

## Viewing traces and metrics

Every run is **one trace** across the API and the worker: the API's request span
hands its trace context to the worker through the job row, and the worker
continues it.

1. Submit a run and wait for `done` (see above).
2. `curl -s localhost:8000/research/<run_id>/trace` returns `trace_id` and
   `jaeger_url`; open the link. Or open http://localhost:16686, pick service
   `deep-research-worker`, and search by tag `research.run_id=<run_id>`.
3. The tree reads top-down:

```text
POST /research/query                      api: the submit request
└─ job.run_research                        worker: queue wait, attempt, final status
   ├─ research.run                         the LangGraph run
   │  ├─ agent.plan / agent.worker[i] / agent.decide / agent.critique …
   │  │  ├─ tool.web_search                provider, query, result count
   │  │  │  └─ POST                        the real HTTP call (Tavily, …)
   │  │  ├─ tool.fetch                     domain, characters (failed pages in red)
   │  │  └─ llm.chat                       model, role, tokens, fallback used
   │  │     └─ POST                        the real HTTP call (Groq, Gemini, …)
   │  └─ agent.synthesize
   └─ guardrail.output                     citations kept and removed
```

Jaeger keeps traces on disk (the `jaegerdata` volume) for 7 days, so they survive
restarts; `docker compose down -v` deletes them along with the database.

Guardrail decisions (`guardrail.repeat_action`, `guardrail.finish_without_evidence`,
`guardrail.quote_check`) are spans too, and a `token_limiter.wait` event marks
time spent waiting for a free tier's tokens-per-minute budget. Prompts and
answers stay out of spans unless `TRACE_CAPTURE_CONTENT=true`.

**Metrics:** `curl localhost:8000/metrics` (API latency, queue depth) and
`curl localhost:9464/metrics` (runs by architecture and status, model calls,
latency, tokens and cost by role, fallbacks, breaker state, guardrail actions,
searches, limiter waits). For dashboards and alerts:

```bash
docker compose --profile monitoring up -d   # Prometheus :9090, Grafana :3000
```

Grafana opens on the provisioned *Deep Research Platform* dashboard; alert rules
(queue backlog, failure rate, open breaker, fallback rate, guardrail blocks,
submit latency SLO) are under Prometheus → Alerts. Metric names and SLOs:
[docs/ARCHITECTURE.md §9](docs/ARCHITECTURE.md#9-observability-and-monitoring).

## Database

`docker compose up` runs a one-shot `migrate` service (`alembic upgrade head`)
before the API and worker start. The schema is described in
[docs/ARCHITECTURE.md §10](docs/ARCHITECTURE.md#10-data-model-overview).

| Task | Command |
|------|---------|
| Apply migrations to `DATABASE_URL` | `make migrate` |
| Create a migration after changing models (then review it) | `make migration m="add x"` |
| Insert a finished demo run to explore | `make seed` |
| Open a SQL shell | `docker compose exec db psql -U research` |

Integration tests create and migrate their own `research_test` database, so they
never touch your data.

## Configuration

All settings come from environment variables (or `.env`), validated at startup by
[app/core/config.py](app/core/config.py). Every variable is listed with comments in
[.env.example](.env.example). The most important:

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | compose Postgres on `localhost:5433` | Must use `postgresql+asyncpg://` |
| `POSTGRES_HOST_PORT` | `5433` | Host port for the compose database; 5433 avoids a locally installed PostgreSQL on 5432 |
| `LLM_PROVIDER` | `groq` (`fake` in compose without `.env`) | `groq`, `openrouter`, `gemini` or `fake` |
| `JUDGE_PROVIDER` | `gemini` | Evaluation judge; use a different model family |
| `SEARCH_PROVIDER` | `tavily` | `tavily`, `duckduckgo` or `fake` |
| `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `TAVILY_API_KEY` | unset | Required only for the providers selected |
| `API_KEYS` | unset (auth off) | JSON list of accepted `X-API-Key` values (REST and `/mcp`) |
| `DEFAULT_ARCHITECTURE` | `plan_parallel` | Used when a request names none |
| `COMPARISON_SEQUENTIAL` | `true` | `/compare` runs architectures one at a time (fair latency under rate limits) |
| `GROQ_TOKENS_PER_MINUTE` | `7500` | Client-side token limiter per model; match your Groq tier |
| `OTEL_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT` | `true`, `http://localhost:4318` | Trace export (compose points at Jaeger) |
| `TRACE_CAPTURE_CONTENT` | `false` | Prompt and answer previews on spans; keep off with real data |
| `WORKER_METRICS_PORT` | `9464` | Worker `/metrics` |
| `MCP_ALLOWED_HOSTS` | localhost variants | Host headers accepted at `/mcp` |
| `LOG_JSON` | `true` | `false` for human-readable local logs |

The API needs only a database. The worker checks the provider keys at startup and
exits with a clear message naming any missing key. It also refuses to start if the
judge model would come from the same model family as the writing models.

## Models and tools

Agents never name a model. They ask the AI gateway ([app/llm/](app/llm/)) for a
**role**, and the routing policy built from your settings picks the models:

| Role | Used for | Tier |
|------|----------|------|
| `planner`, `critic`, `synthesizer` | Planning, critiquing, writing the report | Strong model of `LLM_PROVIDER` |
| `worker`, `notes` | Agent decisions, evidence notes | Fast model of `LLM_PROVIDER` |
| `judge` | Comparing architectures (Phase 9) | `JUDGE_PROVIDER`, a different model family |

Every other provider with a key becomes a fallback. Each provider gets a few
retries on transient errors only (rate limits, timeouts, 5xx); client errors fail
fast. A provider that keeps failing is skipped for `BREAKER_RESET_SECONDS`. Close to
the end of a run's budget, `worker` and `notes` switch to the fast model. Every
model call is recorded as a step with model, tokens and estimated cost.

Tools ([app/tools/](app/tools/)):

- **Search:** Tavily, falling back to DuckDuckGo; results cached per query.
- **Fetch:** only public http(s) addresses (redirects re-checked), size and time
  limits, main text extracted with trafilatura.
- **Evidence notes:** each page becomes a few claims with a quote; notes whose
  quote is not found in the page are dropped.
- **MCP:** servers named in `MCP_SERVERS` (for example `fetch`) add their tools to
  agents through `langchain-mcp-adapters`; their output is fenced as untrusted data.

Offline mode (`LLM_PROVIDER=fake JUDGE_PROVIDER=fake SEARCH_PROVIDER=fake`, the
compose default without `.env`) uses a deterministic fake model and a fake web
on `example.org`, through exactly the same code paths. To try the tool chain on its
own:

```bash
make smoke q="How do heat pumps perform in cold climates?"
```

## Development

| Task | Command |
|------|---------|
| Lint and format check | `make lint` |
| Apply formatting | `make format` |
| Strict type check | `make typecheck` |
| Unit tests | `make test` |
| Integration tests (needs Postgres) | `make test-integration` |
| Everything CI runs | `make check` |

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs lint, type checks,
all tests against a Postgres service, and a gitleaks secret scan. It needs no API
keys. Pre-commit runs ruff and gitleaks before every commit.

## Future work

What I'd do next, roughly in order of value:

- **Run the full benchmark** across days of free-tier quota (`scripts/benchmark.py
  --only N --append`) and add a second judge family to reduce single-judge bias.
- **Progress streaming** with server-sent events instead of polling.
- **Queue at scale:** the Postgres queue (`FOR UPDATE SKIP LOCKED`) is right for this
  size; past a few hundred jobs a minute, Redis Streams or SQS with the same job
  contract.
- **Auth and tenancy:** per-user API keys or OAuth, runs scoped to an owner, and
  per-tenant budgets and rate limits (the rate limiter is per process today).
- **Resume from checkpoints:** LangGraph checkpointing in Postgres, so a run retried
  after a crash continues from its last node instead of starting over.
- **Read PDFs:** the fetcher reads web pages and plain text only, so PDF links (often
  academic papers) are skipped and show as error spans ([ASSUMPTIONS.md A19](docs/ASSUMPTIONS.md)).
  Add PDF text extraction (for example `pypdf`, in a thread) behind the same
  size cap and quote check.
- **A shared source cache** across runs (fetched pages and extracted notes keyed by
  URL and content hash), which cuts tokens for related questions.
- **Human feedback** on reports, stored next to the judge's scores, to calibrate it.

## Documentation

| Document | Contents |
|----------|----------|
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | Every requirement from the brief, plus our own non-functional ones, with IDs and acceptance criteria |
| [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md) | Ambiguities in the brief and the assumption made for each |
| [docs/clarifications.md](docs/clarifications.md) | Questions sent to the hiring team and their answers |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | System design: components, lifecycle, gateways, router, guardrails, observability, MCP |
| [docs/ARCHITECTURES.md](docs/ARCHITECTURES.md) | The three agent architectures, their LangGraph graphs and measured tradeoffs |
| [docs/AI_USAGE.md](docs/AI_USAGE.md) | Where AI assistants helped, and what was reviewed, rejected or corrected |
| [docs/EVALUATION.md](docs/EVALUATION.md) | How comparisons are scored (measured metrics + bias-controlled pairwise judge) and the benchmark results |
| [docs/adr/](docs/adr/README.md) | Architecture decision records 001–010 |
| [docs/PHASES.md](docs/PHASES.md) | Every phase (1–10) explained with diagrams |
| [docs/WORKFLOW.md](docs/WORKFLOW.md) | One request end to end, file by file, with an example |
| [docs/CODEBASE.md](docs/CODEBASE.md) | Every file in the repository and what it does |
| [docs/INTERVIEW_SCRIPT.md](docs/INTERVIEW_SCRIPT.md) | How to present the project, demo steps, and likely questions |
