# Requirements

This file turns the assessment brief into a checklist with IDs, so every requirement
can be traced to the phase, code and documentation that meets it.

- **R**: functional requirements stated in the brief
- **D**: deliverables stated in the brief
- **C**: constraints stated in the brief
- **N**: non-functional requirements we add ourselves, to meet an enterprise bar

The "§" column points to the section of the brief. "Phase" points to
[IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md). Status is updated as work lands.

## Functional requirements (from the brief)

| ID | Requirement | § | Acceptance criterion | Phase | Status |
|----|-------------|---|----------------------|-------|--------|
| R1 | FastAPI service with PostgreSQL for all persistence | 3.1 | No run data lives only in memory; restarting every process loses nothing | 3, 4 | done |
| R2 | No frontend; everything goes through documented API endpoints | 3.1 | OpenAPI docs at `/docs`; Postman collection covers every route | 5, 10 | done (Postman in Phase 10) |
| R3 | Deliberate schema: query, architecture, status, timestamps, plan, each step/tool call, sources, final output | 3.1 | Each item has a column or table (see [ARCHITECTURE.md §10](ARCHITECTURE.md#10-data-model-overview)) | 4 | done |
| R4 | One query in one request starts research; no clarification loop with the caller | 2, 3.2 | `POST /research/query` accepts only the query and optional settings; the agent plans alone | 5, 7 | done |
| R5 | The agent uses web search | 3.2 | Every architecture records at least one `search` step per run | 6, 7 | done |
| R6 | The agent reasons in steps: plan, gather, optional re-plan, synthesize, report | 3.2 | Plan versions and step types are visible in `/trace` | 7 | done |
| R7 | Final output is a structured report with citations, stored against the run | 3.2 | `reports` row with JSON sections; every `[n]` maps to a stored source | 7 | done |
| R8 | Submit returns quickly with a run ID; research runs in the background | 2, 3.3 | `POST` p95 under 200 ms locally, whatever the query | 5 | done |
| R9 | Poll progress: queued / planning / running / done / failed | 3.3, 4 | `/status` returns exactly these status values (plus `cancelled`, see A5) | 5 | done |
| R10 | Fetch the final report, sources and the architecture that produced it | 4 | `/result` returns all three once `done` | 5 | done |
| R11 | List the implemented architectures | 4 | `/research/architectures` returns 3 entries from the registry | 5 | done |
| R12 | Run one query across all architectures and return an evaluation | 4, 5 | `POST /research/compare` creates one run per architecture and a stored evaluation | 5, 9 | done |
| R13 | Return the recorded planning / search / synthesis trace for a run | 4 | `/trace` returns the step tree, plan versions and a tracing UI link | 5, 8 | done |
| R14 | 2–3 architectures that are structurally different, not prompt variants | 2, 5 | Each architecture has a different control-flow owner (see [ARCHITECTURES.md](ARCHITECTURES.md)) | 2, 7 | done |
| R15 | The caller can choose the architecture per request | 5 | `architecture` field on submit; unknown value returns 422 | 5 | done |
| R16 | A concrete comparison method whose judgment is stored | 5 | `evaluations` rows with per-metric scores, rationale, judge model and winner | 9 | done |
| R17 | Document design and cost / latency / quality tradeoffs per architecture | 5 | [ARCHITECTURES.md](ARCHITECTURES.md) holds measured numbers from the benchmark | 2, 7, 9 | in progress (measured comparison in ARCHITECTURES.md and EVALUATION.md; full ten-query benchmark pending free-tier quota) |
| R18 | Planning, search and synthesis instrumented as traced spans (OpenTelemetry, Langfuse or Logfire) | 6 | One OpenTelemetry trace per run, visible in Jaeger | 8 | done |
| R19 | A trace shows what was planned, which tools ran, what came back, and how the report was derived | 6 | Spans carry plan size, search queries, result counts, token usage and citation stats | 8 | done |
| R20 | README explains how to view traces locally | 6 | README section with steps and a screenshot | 10 | in progress (README section done; add a Jaeger screenshot before submission) |

## Deliverables (from the brief)

| ID | Deliverable | § | Acceptance criterion | Phase | Status |
|----|-------------|---|----------------------|-------|--------|
| D1 | Git repository with the service, migrations and architecture implementations | 8 | Fresh clone builds and runs | 3–10 | done (fresh copy of the working tree builds, migrates and passes the e2e suite with no .env) |
| D2 | README: setup, environment variables, running service and DB locally, viewing traces | 8 | A new reader runs the demo in five minutes by following it | 10 | done |
| D3 | Postman collection (or curl script) for every endpoint, including an end-to-end run | 8 | Collection plus `scripts/e2e.sh` | 10 | done (17-request collection with tests and saved examples; scripts/e2e.sh and e2e.ps1) |
| D4 | Written note on each architecture, its rationale, and the evaluation method | 8 | [ARCHITECTURES.md](ARCHITECTURES.md) and `EVALUATION.md` | 2, 9, 10 | done |

## Constraints (from the brief)

| ID | Constraint | § | How we meet it | Phase | Status |
|----|------------|---|----------------|-------|--------|
| C1 | Record assumptions for ambiguous points; flag consequential ones | 10 | [ASSUMPTIONS.md](ASSUMPTIONS.md) and [clarifications.md](clarifications.md) | 1 | done |
| C2 | Keep secrets out of the repo; document environment variables | 10 | `.env` ignored, gitleaks pre-commit hook, `.env.example` | 3 | done (.env ignored, gitleaks in pre-commit and CI, every variable in .env.example, secret_redaction on reports and logs) |
| C3 | Submit a repository link (or zip) together with the Postman collection | 10 | Final checklist in Phase 10 | 10 | todo (author: share the repository and the Postman collection) |
| C4 | AI assistants are allowed; judgment is what gets evaluated | 10 | `docs/AI_USAGE.md` records what was reviewed, changed or rejected | 10 | in progress (docs/AI_USAGE.md written; author to add what they reviewed themselves) |

## Non-functional requirements (self-imposed)

The brief grades "real engineering constraints". These requirements describe the
production building blocks we add on top of the brief. Each one is designed in
[ARCHITECTURE.md](ARCHITECTURE.md).

| ID | Requirement | Acceptance criterion | Design | Phase | Status |
|----|-------------|----------------------|--------|-------|--------|
| N1 | **API gateway layer** at the edge: request IDs, body-size limit, per-client rate limiting, optional API-key auth, idempotency keys, one error format | Every response has `X-Request-ID`; over-limit clients get 429 with `Retry-After`; errors are `application/problem+json` | [§4](ARCHITECTURE.md#4-api-gateway-layer), [ADR 007](adr/007-in-process-api-gateway.md) | 5 | done |
| N2 | **Input guardrails**: reject blank, oversized or control-character input; flag likely prompt-injection text | Blocked input returns 422 with the guardrail name; flags are stored on the run | [§8](ARCHITECTURE.md#8-guardrails), [ADR 006](adr/006-layered-guardrails.md) | 5, 6 | done |
| N3 | **Runtime guardrails**: per-run budgets, per-architecture tool allowlist, SSRF protection, web text fenced as data, repeated-action detection | A run never exceeds its budget; fetching a private IP is refused | [§8](ARCHITECTURE.md#8-guardrails) | 6, 7 | done |
| N4 | **Output guardrails**: report schema validation, citation validation, minimum-content check | Invalid citations are removed and counted; a report without sections never reaches `done` | [§8](ARCHITECTURE.md#8-guardrails) | 7 | done |
| N5 | **Model router**: each LLM call names a role (planner, worker, notes, critic, synthesizer, judge) and the router picks the model; cheaper models near the end of a budget | Changing a role's model is a config change; routing decisions are span attributes | [§7.1](ARCHITECTURE.md#71-model-router), [ADR 003](adr/003-ai-gateway-router-fallback.md) | 6 | done |
| N6 | **Fallback providers**: ordered provider chain per role, a circuit breaker per provider, search fallback, and an offline fake provider | Simulated 429s and outages switch provider without failing the run; breaker opens after repeated failures | [§7.2](ARCHITECTURE.md#72-fallback-and-circuit-breakers) | 6 | done |
| N7 | **Run orchestrator**: one component owns the run lifecycle (validated state transitions, deadline, cancellation, output guardrails, persistence); architectures plug in as strategies | Illegal state transitions raise; every terminal run has `finished_at` and, if failed, an error code | [§6](ARCHITECTURE.md#6-run-orchestrator-and-state-machine) | 5, 7 | done |
| N8 | **Monitoring**: metrics for API, queue, runs, LLM usage, cost, fallbacks, breaker changes and guardrail actions; logs correlated to traces; documented SLOs and alert rules | `/metrics` exposes the catalogue in [§9](ARCHITECTURE.md#9-observability-and-monitoring); every log line carries `trace_id` and `run_id` | [§9](ARCHITECTURE.md#9-observability-and-monitoring), [ADR 002](adr/002-opentelemetry-observability.md) | 8 | done |
| N9 | **Durability**: runs survive API and worker restarts; work held by a dead worker is recovered | A job held by a killed worker is requeued within two minutes | [ADR 001](adr/001-postgres-job-queue.md) | 5 | done |
| N10 | **Offline mode**: the full flow runs without any API key | `LLM_PROVIDER=fake SEARCH_PROVIDER=fake make e2e` passes | [ASSUMPTIONS.md A2](ASSUMPTIONS.md) | 6, 10 | done (fake model and fake web; full graphs in Phase 7) |
| N11 | **Fair comparison**: all architectures share tools, budgets, router and synthesizer; the judge uses a different model family from the writers | The router refuses a policy whose judge and synthesizer share a model family | [ADR 005](adr/005-evaluation-method.md) | 2, 6, 9 | done |
| N12 | **Testability**: CI runs lint, type checks and all tests with no API keys | CI is green on every push | Phase 10 | 3, 10 | done (CI: lint, types, unit + integration with Postgres, gitleaks, and an e2e job on the Docker stack with newman) |
| N13 | **MCP tools (outbound)**: tools are described in MCP's shape and come from native or MCP providers through one registry; only allowlisted MCP servers; MCP output fenced as untrusted data | Adding an allowlisted MCP server exposes its tools to agents with no agent code change; disallowed tools raise | [§16](ARCHITECTURE.md#16-mcp-integration), [ADR 008](adr/008-model-context-protocol.md) | 2, 6 | done |
| N14 | **MCP server (inbound)**: the platform's research operations are available as MCP tools and resources, using the same services as REST | An MCP client can start a run, poll it and read the report; REST and MCP return the same data | [§16](ARCHITECTURE.md#16-mcp-integration) | 10 | done |
