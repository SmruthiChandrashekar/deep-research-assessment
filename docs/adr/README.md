# Architecture decision records

One page per significant decision: the context, the options weighed, the choice
and its consequences. New ADRs copy [000-template.md](000-template.md).

| # | Decision | Status |
|---|----------|--------|
| [001](001-postgres-job-queue.md) | Postgres-backed job queue with a separate worker | Accepted |
| [002](002-opentelemetry-observability.md) | OpenTelemetry for traces and metrics; Jaeger locally, optional Prometheus + Grafana | Accepted |
| [003](003-ai-gateway-router-fallback.md) | AI gateway with role-based model router, fallback chains and circuit breakers | Accepted, amended by 009 |
| [004](004-search-provider.md) | Tavily for search with DuckDuckGo fallback and a fake provider | Accepted |
| [005](005-evaluation-method.md) | Hybrid evaluation: deterministic metrics plus a bias-controlled pairwise LLM judge | Accepted |
| [006](006-layered-guardrails.md) | Layered guardrails at input, runtime and output | Accepted |
| [007](007-in-process-api-gateway.md) | API gateway duties as in-process middleware | Accepted |
| [008](008-model-context-protocol.md) | MCP-compatible tool layer, and the platform exposed as an MCP server | Accepted, amended by 009 |
| [009](009-langgraph-langchain.md) | LangGraph for agent orchestration, LangChain for models, tools and MCP adapters | Accepted |
| [010](010-string-enums-with-check-constraints.md) | Store enums as strings with named CHECK constraints, not native PostgreSQL enums | Accepted |
