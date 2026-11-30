# ADR 008: Model Context Protocol (MCP) for tools and as a second interface

- **Status:** Accepted, amended by [ADR 009](009-langgraph-langchain.md)
- **Requirements:** N13, N14

## Context
The Model Context Protocol is the common standard for connecting LLM applications
to tools and data. It matters in two directions here:

1. **Outbound:** our agents need tools (search, fetch). Hard-coding them means
   every new tool is new agent code. Many tools already exist as MCP servers.
2. **Inbound:** the platform is a research service. Assistants such as Claude
   Desktop or other agents could use it directly if it spoke MCP, alongside REST.

## Options
1. **Ignore MCP.** Native Python tools only, REST only. Simplest; no interoperability.
2. **MCP everywhere.** Every tool call goes through an MCP client, even our own
   search and fetch. Uniform, but adds a protocol hop and a process to every call
   on the hot path, and makes tests slower.
3. **MCP-compatible tool layer plus an MCP server facade.** Tools are described in
   MCP's shape (name, description, JSON Schema). Native in-process providers are
   the default; MCP client providers plug into the same registry. The platform also
   exposes its research operations as an MCP server.

## Decision
Option 3.

**Outbound (Phase 6).** `ToolRegistry` ([app/tools/base.py](../../app/tools/base.py))
merges tools from native providers and from `McpToolProvider`s, each wrapping a
client session (official `mcp` Python SDK) to a configured server. Servers come
only from an allowlist in configuration (`MCP_SERVERS`). The architecture's tool
allowlist applies to MCP tools exactly as to native ones. MCP tool output is
untrusted text: it is fenced like web content and passes the same runtime
guardrails. Each call is a `tool.mcp.call` span with `mcp.server` and
`mcp.tool` attributes, and counts toward the run's step budget.

**Inbound (Phase 10, after the REST API is complete).** An MCP server built with
the SDK's `FastMCP`, mounted on the FastAPI app at `/mcp` (streamable HTTP) and
also runnable over stdio. It calls the **same service layer** as the REST routes,
so it gets the same validation, guardrails, queue and persistence, and passes
through the API gateway layer (auth and rate limits) when served over HTTP.

| MCP tool | Same as REST |
|----------|--------------|
| `start_research(query, architecture?)` | `POST /research/query` |
| `get_research_status(run_id)` | `GET /research/{id}/status` |
| `get_research_result(run_id)` | `GET /research/{id}/result` |
| `compare_architectures(query)` | `POST /research/compare` |
| `list_architectures()` | `GET /research/architectures` |

Resources: `research://runs/{run_id}/report` (Markdown report) and
`research://runs/{run_id}/trace` (step tree).

## Consequences
- New tools from the MCP ecosystem can be added through configuration; agents do
  not change.
- Native tools stay the default, so the hot path, tests and the comparison between
  architectures are unaffected by MCP.
- MCP servers are a new trust boundary: only allowlisted servers, output treated
  as data, per-call timeouts, and the breaker logic from ADR 003 per server.
- The inbound server is optional for the brief; it is built only after every
  graded requirement is done.
