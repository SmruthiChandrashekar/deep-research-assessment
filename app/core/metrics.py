"""Prometheus metrics (catalogue in docs/ARCHITECTURE.md §9.2).

Traces explain one run; metrics answer "how is the system doing" across runs.
Both processes expose ``/metrics``: the API on its own port, the worker on
``WORKER_METRICS_PORT``. Each metric is defined once here and updated at the one
place that knows the fact (the callback handler for model calls, the search
service for searches, and so on), so call sites stay one line.

Labels are low-cardinality on purpose: provider, model, role, architecture,
status, guardrail. Never a run id, a URL or a query.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
_LLM_BUCKETS = (0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)
_RUN_BUCKETS = (5, 15, 30, 60, 120, 240, 480, 900)
_WAIT_BUCKETS = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 300)

# ------------------------------------------------------------------ API
HTTP_DURATION = Histogram(
    "http_server_request_duration_seconds",
    "API request latency.",
    ["route", "method", "status"],
    buckets=_DURATION_BUCKETS,
)
QUEUE_DEPTH = Gauge("research_queue_depth", "Jobs waiting to be claimed.", ["job_type"])

# ------------------------------------------------------------------ worker: runs and queue
QUEUE_WAIT = Histogram(
    "research_queue_wait_seconds",
    "Time a job waited before a worker claimed it.",
    ["job_type"],
    buckets=_WAIT_BUCKETS,
)
RUNS = Counter("research_runs_total", "Finished runs.", ["architecture", "status", "error_code"])
RUN_DURATION = Histogram(
    "research_run_duration_seconds",
    "Run duration from claim to final status.",
    ["architecture"],
    buckets=_RUN_BUCKETS,
)

# ------------------------------------------------------------------ worker: models
LLM_REQUESTS = Counter("llm_requests_total", "Model calls.", ["provider", "model", "role", "outcome"])
LLM_DURATION = Histogram(
    "llm_request_duration_seconds", "Model call latency.", ["provider", "role"], buckets=_LLM_BUCKETS
)
LLM_TOKENS = Counter("llm_tokens_total", "Tokens used.", ["provider", "role", "direction"])
LLM_COST = Counter("llm_cost_usd_total", "Estimated model cost in USD.", ["provider", "architecture"])
LLM_FALLBACKS = Counter("llm_fallbacks_total", "Calls served by a fallback provider.", ["role", "provider"])
LLM_RATE_LIMIT_WAIT = Histogram(
    "llm_rate_limit_wait_seconds",
    "Time a model call waited for the tokens-per-minute limiter.",
    ["provider", "model"],
    buckets=(0, 0.5, 1, 5, 15, 30, 60),
)
BREAKER_STATE = Gauge(
    "circuit_breaker_state", "Circuit breaker state: 0 closed, 1 half-open, 2 open.", ["provider"]
)

# ------------------------------------------------------------------ worker: tools and guardrails
GUARDRAIL_ACTIONS = Counter(
    "guardrail_actions_total", "Guardrail findings.", ["guardrail", "stage", "action"]
)
SEARCH_REQUESTS = Counter("search_requests_total", "Web searches.", ["provider", "outcome"])
MCP_SERVER_REQUESTS = Counter(
    "mcp_server_requests_total", "Calls to this platform's own MCP tools.", ["tool", "outcome"]
)
MCP_TOOL_CALLS = Counter(
    "mcp_tool_calls_total", "Calls to external MCP tools.", ["server", "tool", "outcome"]
)

# ------------------------------------------------------------------ worker: evaluation
EVAL_JUDGMENTS = Counter(
    "eval_pairwise_judgments_total",
    "Pairwise judgments; position_bias means the two orders disagreed (counted as a tie).",
    ["agreement"],
)
COMPARISONS = Counter("comparisons_evaluated_total", "Evaluated comparisons.", ["winner_architecture"])

BREAKER_VALUES = {"closed": 0, "half_open": 1, "open": 2}


def breaker_changed(name: str, old: object, new: object) -> None:
    """``on_state_change`` hook for circuit breakers."""
    BREAKER_STATE.labels(name).set(BREAKER_VALUES.get(str(getattr(new, "value", new)), 0))
