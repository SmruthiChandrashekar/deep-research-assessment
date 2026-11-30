# ADR 009: LangGraph for agent orchestration, LangChain for models and tools

- **Status:** Accepted (amends ADR 003 and ADR 008)
- **Requirements:** R6, R14, N5, N6, N7, N13

## Context
The three architectures must be "structurally different" (R14), and the grade
rewards being able to show and defend that structure. They also need models from
several providers, tool calling, structured output, fallbacks, MCP tools and
tracing. Writing all of this by hand is possible but slow, and hand-written loops
hide their structure inside code.

## Options
1. **Hand-written asyncio loops and provider SDKs** (the original plan). Full
   control; more code to write and test; structure is only visible by reading code.
2. **LangChain's prebuilt agent (`create_agent`) for everything.** Fast for a ReAct
   agent, but all three architectures would share one loop shape, which is exactly
   what the brief warns against.
3. **LangGraph `StateGraph`s for the architectures, LangChain for integrations,
   our own layers for routing, breakers, guardrails, budgets and recording.**

## Decision
Option 3.

**LangGraph (orchestration of each architecture).** Each architecture is its own
`StateGraph` with a typed state, nodes and edges:

| Architecture | Graph shape | Key LangGraph feature |
|--------------|-------------|------------------------|
| A · `react` | `agent ⇄ tools` cycle, conditional edge to `synthesize` | Conditional edges, `ToolNode`-style tool execution |
| B · `plan_parallel` | `plan → (Send × N) worker → gap_check → synthesize` | `Send` API for map-reduce fan-out, list reducer for fan-in |
| C · `critique` | `outline → research → draft → critique ⇄ (research → revise)` → `END` | Conditional loop on the critic's score |

Because the structure lives in the graph, `graph.get_graph().draw_mermaid()`
produces the diagram from the code itself, so docs cannot drift from behaviour.
`recursion_limit` is set from the run budget as a hard stop.

**LangChain (integrations).**
- Chat models: `langchain-groq`, `langchain-google-genai`, and `langchain-openai`
  pointed at OpenRouter; a fake chat model for tests and offline runs.
- `with_structured_output(PydanticModel)` for plans, critiques, notes and reports.
- Tools as LangChain `StructuredTool`s built from our `ToolRegistry` specs.
- MCP tools through `langchain-mcp-adapters` (`MultiServerMCPClient`), registered
  in the same registry and filtered by the same allowlist (amends ADR 008).

**What stays ours (amends ADR 003).** LangChain does not provide role-based routing
with economy mode, circuit breakers, judge-independence checks, per-run budgets or
our guardrail pipeline, so those remain in `app/llm/` and `app/guardrails/`:

```text
role ──▶ RoutingPolicy.resolve()          (skips providers whose breaker is open)
     ──▶ [ChatModel per target]           (LangChain integrations, with InMemoryRateLimiter)
     ──▶ primary.with_retry(...).with_fallbacks([fallback.with_retry(...)])
     ──▶ breaker.record_success / record_failure via callbacks
```

**Recording and tracing.** One async LangChain callback handler turns
`on_chat_model_start/end`, `on_tool_start/end` and errors into our step rows and
OpenTelemetry spans (`llm.chat`, `tool.*` with `gen_ai.*` attributes), so Jaeger
and Postgres stay the source of truth (ADR 002 unchanged). Graph nodes record
`agent.*` steps through the `RunRecorder`.

**Not adopted.** LangGraph Platform / LangGraph Server (our FastAPI service and
Postgres queue already cover serving and background execution), and LangSmith
(the brief asks for OpenTelemetry, Langfuse or Logfire).

**Deferred to Phase 7.** `langgraph-checkpoint-postgres` (`AsyncPostgresSaver`,
`thread_id = run_id`) so a retried job resumes from the last completed node instead
of starting over. It needs the psycopg driver alongside asyncpg; decide after
measuring how often retries happen.

## Consequences
- Each architecture's structure is explicit, testable node by node, and drawable
  from code.
- Faster delivery: provider clients, tool calling and structured output come from
  maintained libraries.
- More dependencies and a faster-moving API surface; versions are locked in
  `uv.lock`, and our code depends on `langchain-core` interfaces, not on vendor
  details.
- Callbacks must be passed through every invocation (`config={"callbacks": ...}`)
  for recording to be complete; a test asserts every node produces a step.
