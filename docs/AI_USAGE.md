# AI usage

This project was built with an AI coding assistant (Claude Code, Anthropic) as a
pair programmer. This note says where it was used and, more importantly, what was
checked, rejected or corrected, because AI output is a draft until it is verified.

## How the work was split

- **I set scope and made the decisions:** the phase plan, the stack (FastAPI,
  Postgres, LangGraph, LangChain), the system-design concepts to include (API
  gateway, guardrails, model router, fallback providers, monitoring, MCP), which
  phases to run and when, and the rule that nothing is committed or pushed
  without my review.
- **The assistant drafted code, tests and documentation** phase by phase, and ran
  the test suite, linters, type checker and the Docker stack after each change.
- **Every phase was verified against reality**, not just unit tests: the three
  architectures, the evaluator and the traces were run on real providers (Groq,
  Gemini, Tavily), and the end-to-end suite against the real Docker images.

## What running it for real caught

These came from real runs, not from review of the generated code, and each was
fixed and given a test. They are the main reason I don't trust untested AI output.

| Found | Fix |
|---|---|
| Default model names had been retired by the provider (404) | Current defaults; model family inferred from the model id |
| gpt-oss ignored forced tool calls, so structured output failed | Groq's JSON-schema mode; `tool_use_failed` made retryable |
| A model echoed the JSON Schema back and it parsed as "no notes" | Strict schemas that reject unknown fields, triggering a repair retry |
| The ReAct agent finished without reading anything (uncited report) | `finish_without_evidence` guardrail |
| The ReAct prompt outgrew the provider's per-request limit | History compaction; a 413 now falls back instead of failing |
| The agent ended by writing text instead of calling `finish` | A text reply counts as finish under the same evidence rule |
| Three architectures run in parallel starved one rate limit | Comparisons run sequentially by default |
| A daily-quota 429 was retried, then failed the run | Daily quotas skip to the next model; per-model circuit breakers |
| Economy mode dropped every fallback near the end of a budget | Economy routes keep their fallbacks |
| An in-code edit script silently lowered `max_revisions` and `job_max_attempts` | Caught by the critique loop's recorded stop reason; restored |

## Suggestions that were rejected

- **Forcing a tool call on every agent turn** (`tool_choice`): Groq answers a model
  that wants to reply in text with an error, which failed runs. Rejected in favour
  of treating text as an implicit finish.
- **OpenTelemetry metrics with its Prometheus exporter:** still pre-release; used
  `prometheus_client` and kept OpenTelemetry for traces.
- **Automatic SQLAlchemy tracing:** the worker's queue polling would create a trace
  every second.
- **Calling the services directly from the MCP server:** it would duplicate the
  REST layer's validation, guardrails and error handling; the MCP tools call the
  REST API in-process instead.

## What I reviewed myself

_To be completed by the author before submission: which modules you read line by
line, what you changed by hand, and anything you'd still treat with caution._
