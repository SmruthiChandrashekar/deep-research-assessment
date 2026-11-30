# deep-research-assessment

An API-only service that takes one research question, plans and runs a multi-step
web research process in the background with one of three agent architectures, and
returns a cited report. Every run, plan, step, source and report is stored in
PostgreSQL and traced with OpenTelemetry.

**Stack:** Python · FastAPI · PostgreSQL · OpenTelemetry

> **Status:** Phases 1–2 done (requirements, assumptions, system and agent
> design, decision records, tested domain contracts). The service itself is built
> from Phase 3 onwards; see [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).
> Setup and run instructions arrive with the service.

## Design at a glance

- **Three agent architectures** that differ in who decides the next step: a ReAct
  single agent, a planner with parallel workers, and a draft-critique-revise loop.
- **Durable background execution:** a Postgres job queue and a separate worker; a
  run orchestrator owns the run lifecycle.
- **AI gateway:** a model router picks models by role, with fallback providers and
  circuit breakers.
- **Guardrails** at input, runtime and output.
- **API gateway layer:** request IDs, optional API keys, rate limits, idempotency,
  one error format.
- **Observability and monitoring:** one trace per run in Jaeger, plus metrics,
  correlated logs and SLOs.
- **MCP:** an MCP-compatible tool registry, and the platform exposed as an MCP server.
- **Evaluation:** deterministic metrics plus a bias-controlled pairwise LLM judge,
  stored per comparison.

## Documentation

| Document | Contents |
|----------|----------|
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | Every requirement from the brief, plus our own non-functional ones, with IDs and acceptance criteria |
| [docs/ASSUMPTIONS.md](docs/ASSUMPTIONS.md) | Ambiguities in the brief and the assumption made for each |
| [docs/clarifications.md](docs/clarifications.md) | Questions sent to the hiring team and their answers |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | System design: components, lifecycle, gateways, router, guardrails, observability, MCP |
| [docs/ARCHITECTURES.md](docs/ARCHITECTURES.md) | The three agent architectures and their expected tradeoffs |
| [docs/adr/](docs/adr/README.md) | Architecture decision records 001–008 |

## Running the unit tests

The Phase 2 contracts (run state machine, budget tracker, model router, circuit
breaker, guardrail pipeline, tool registry, report model) have unit tests:

```bash
python -m pip install pydantic pytest
python -m pytest tests/unit -q
```
