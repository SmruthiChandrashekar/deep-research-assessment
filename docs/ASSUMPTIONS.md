# Assumptions

The brief says: *"If any part of the brief is ambiguous, note the assumption you made
and why — do not wait to ask before making reasonable engineering decisions, but do
flag genuinely consequential ambiguities."*

Every ambiguity gets a row here. Rows marked **Asked** were also sent as questions
(see [clarifications.md](clarifications.md)). When an answer arrives, the row is
updated and the change is noted under "History".

| # | Ambiguity | Assumption | Why | Impact if wrong | Asked |
|---|-----------|------------|-----|-----------------|-------|
| A1 | How "runs in the background" must be implemented | A Postgres-backed job queue with a separate worker process | Runs survive restarts, workers scale on their own, and no extra infrastructure is needed ([ADR 001](adr/001-postgres-job-queue.md)) | Low: the queue sits behind a four-function interface; a `BackgroundTasks` adapter is a small change | Q2 |
| A2 | Whether reviewers have API keys | Support real providers **and** an offline `fake` provider for LLM and search, so the whole flow runs with no keys | Reviewers can always run the demo; CI needs no secrets | None: real providers stay the default | Q1 |
| A3 | Report format | Structured JSON (title, summary, sections, key findings, limitations, citations) is the source of truth; Markdown is rendered from it | JSON lets us validate citations mechanically | Low: add another renderer | Q6 |
| A4 | Per-run time and cost limits | Defaults: 12 steps, 15 searches, 40 LLM calls, 200k tokens, 300 s deadline; overridable per request within bounds | Free tiers have strict rate limits; budgets make cost predictable | Low: defaults are configuration | Q3 |
| A5 | Status vocabulary | Status uses exactly the brief's values (`queued`, `planning`, `running`, `done`, `failed`) plus `cancelled`. A separate `phase` field gives detail while running (`researching`, `replanning`, `critiquing`, `synthesizing`). A timeout is `failed` with error code `deadline_exceeded` | Matches the brief's contract while still showing useful progress | None | No |
| A6 | `/compare` concurrency | Architectures run concurrently, throttled by per-provider rate limiters | Shorter wall-clock time; limiters protect free tiers | Low: a setting switches to sequential | Q4 |
| A7 | When a comparison is "done" | Only when every run is terminal **and** the evaluation is stored | A comparison without scores answers nothing | Low | No |
| A8 | Progress updates | Polling only; an optional `callback_url` is future work | The brief allows "polls (or is later informed)" | Low | Q5 |
| A9 | Authentication | Off by default. The API gateway layer supports an optional `X-API-Key` check, enabled by setting `API_KEYS` | Not requested; documenting the extension point shows the design | Low | Q7 |
| A10 | Gateway placement | API gateway responsibilities (request IDs, rate limiting, auth, size limits, idempotency) are implemented in-process as FastAPI middleware, not as a separate Kong/Envoy service | One less service to run for the review; the same responsibilities move to a managed gateway in production ([ADR 007](adr/007-in-process-api-gateway.md)) | Low | No |
| A11 | Content safety expectations | Guardrails cover input hygiene, prompt-injection flagging, budgets, SSRF and output validation. No topic-based refusal policy beyond what the LLM providers apply | The brief sets no content policy; a refusal list would be guesswork | Medium: add a moderation guardrail stage | Q8 |
| A12 | Which models to use | A model router assigns models per role from configuration. Fast, cheap models for workers and notes; a stronger model for planning and synthesis; a different model family for judging | The brief does not grade the provider; routing by role is the cost/quality lever | None: configuration only | No |
| A13 | Provider outages | Each role has an ordered fallback chain; a circuit breaker per provider skips a failing provider for 30 s | Free tiers fail often under load | Low | No |
| A14 | Language and recency | Queries and reports are in English; no date filter on searches unless the planner adds one | Not specified; keeps the planner simple | Low | No |
| A15 | Which "metrics" count as observability | Traces are the graded artefact (OpenTelemetry to Jaeger). We add Prometheus metrics at `/metrics` (via `prometheus_client`), with an optional Prometheus + Grafana profile | The brief requires spans; metrics and SLOs show operational thinking | None | No |
| A17 | Role of MCP | MCP is optional for the brief. Outbound: our own tools stay native in-process by default, and MCP servers can be added from an allowlist. Inbound: an MCP server facade over the same services, built only after every graded requirement is done | Interoperability without putting a protocol hop on the hot path or risking the core deliverables | Low: the REST API is unaffected | No |
| A18 | Agent framework | LangGraph `StateGraph`s for the three architectures; LangChain for chat models, tools, structured output and MCP adapters. Routing, breakers, budgets, guardrails, recording, queue and API stay our own | The brief does not prescribe a framework; graphs make the structural differences explicit, and maintained integrations save time ([ADR 009](adr/009-langgraph-langchain.md)) | Low: the contracts in `app/agents/base.py` hide the framework from the API and orchestrator | No |
| A19 | Which sources can be read | The fetcher reads HTML (`text/html`, `application/xhtml+xml`) and plain text or Markdown only. PDFs and other binary types fail with `unsupported content type` and are recorded as error spans; video pages such as YouTube yield almost no text and are skipped as thin pages. The agent moves on to the next search result | One safe pipeline for every page (SSRF check, 2 MB cap, text extraction, quote-checked notes). PDF layout breaks quote matching, and PDF parsers widen the attack surface on untrusted files. Search returns several candidates, so skipping one costs little | Medium: academic papers are often PDFs; PDF text extraction is future work | No |
| A16 | Personal data in traces | Prompt and page text are **not** stored on spans by default (`TRACE_CAPTURE_CONTENT=false`); full step input and output live in Postgres only | Spans are often shipped to third-party backends | Low | No |

## History

| Date | Change |
|------|--------|
| _(fill in)_ | Initial assumptions written; questions Q1–Q8 sent |
