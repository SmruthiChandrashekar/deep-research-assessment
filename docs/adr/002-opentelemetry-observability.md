# ADR 002: OpenTelemetry for traces and metrics

- **Status:** Accepted
- **Requirements:** R18, R19, R20, N8

## Context
The brief requires planning, search and synthesis to be "traced spans" using
OpenTelemetry, Langfuse or Logfire, viewable locally, and observable "end to end
— not just logged to stdout". Research crosses two processes (API and worker)
with a queue in between.

## Options
1. **Langfuse.** Excellent LLM-specific UI. Self-hosting needs extra services;
   the hosted tier sends data to a third party.
2. **Logfire.** Simple and built on OpenTelemetry. Hosted only.
3. **OpenTelemetry SDK exporting OTLP to Jaeger.** Vendor-neutral standard, one
   local container, automatic instrumentation for FastAPI, httpx and SQLAlchemy.
   The OTLP endpoint can later point at Langfuse, Phoenix, Grafana Tempo or
   Datadog with a config change.

## Decision
Option 3 for traces. Use the OpenTelemetry GenAI semantic conventions
(`gen_ai.request.model`, `gen_ai.usage.input_tokens`,
`gen_ai.usage.output_tokens`) on LLM spans.

**Cross-process continuity:** the API injects the W3C `traceparent` into the job
row; the worker extracts it and starts `research.run` as a child, so one run is
one trace. The `trace_id` is stored on the run for the `/trace` endpoint.

**Monitoring:** Prometheus metrics at `/metrics` on both processes (catalogue in
[ARCHITECTURE.md §9.2](../ARCHITECTURE.md#92-metrics)). Amended in Phase 8: metrics
use `prometheus_client` directly, because the OpenTelemetry metrics SDK's Prometheus
exporter is still pre-release; traces stay on OpenTelemetry. JSON logs
carrying `trace_id` and `run_id`, and an optional `monitoring` compose profile
with Prometheus, Grafana and alert rules.

## Consequences
- Reviewers see a full run in Jaeger at `localhost:16686` with no account.
- Jaeger's UI is generic, not LLM-specific; prompt previews appear as span events
  only when `TRACE_CAPTURE_CONTENT=true`.
- Full prompts and outputs live in Postgres (`research_steps`), so the trace
  stays small and free of personal data by default.
