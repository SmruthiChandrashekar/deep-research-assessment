# ADR 003: AI gateway with model router, fallback chains and circuit breakers

- **Status:** Accepted, amended by [ADR 009](009-langgraph-langchain.md)
- **Requirements:** N5, N6, N11

## Context
Free LLM tiers have low rate limits, change models often and fail under load.
Different steps need different models: planning and synthesis benefit from a
strong model, while note extraction is high-volume and simple. The evaluation
judge should not share a model family with the writers.

## Options
1. **Call one provider SDK directly from each agent.** Simple, but every agent
   hard-codes a model, retries are scattered, and a provider outage fails runs.
2. **LiteLLM as a proxy.** Broad provider support and routing. Adds a service or
   heavy dependency whose behaviour we would have to explain and trace.
3. **A small in-house gateway.** One `OpenAICompatProvider` class (Groq,
   OpenRouter and Gemini all expose OpenAI-compatible endpoints), plus a router,
   fallback chain, circuit breakers, rate limiter and accounting we control and
   instrument.

## Decision
Option 3. Callers pass a **role** (`planner`, `worker`, `notes`, `critic`,
`synthesizer`, `judge`), never a model name.

- **Router** ([app/llm/routing.py](../../app/llm/routing.py)): maps each role to
  an ordered list of targets from configuration. Switches `worker` and `notes` to
  an economy route when less than 20% of the run budget remains. Refuses a policy
  whose judge and synthesizer share a model family.
- **Fallback:** on rate limits, timeouts, connection errors and 5xx after retries
  (4 tries, exponential backoff with jitter, honouring `Retry-After`), move to the
  next target. Client errors (4xx except 429) fail fast.
- **Circuit breaker per provider**
  ([app/llm/circuit_breaker.py](../../app/llm/circuit_breaker.py)): opens after
  5 consecutive failures, skips the provider for 30 s, then allows one probe.
- **Accounting:** tokens, estimated cost and latency per call, on the span and in
  the run's usage.
- **Fake provider** for tests, CI and keyless demos.

> **Amended by [ADR 009](009-langgraph-langchain.md).** The provider calls no longer
> go through an in-house `OpenAICompatProvider`. Each routed target becomes a
> LangChain chat model (`ChatGroq`, `ChatGoogleGenerativeAI`, `ChatOpenAI` for
> OpenRouter, or a fake model) with an `InMemoryRateLimiter`, combined with
> `with_retry` and `with_fallbacks`. The router, economy mode, judge-independence
> check, circuit breakers and accounting above stay ours; a LangChain callback
> handler feeds the breakers and the accounting.

## Consequences
- Changing a role's model is configuration, and every routing decision is visible
  on the span (`router.role`, `router.fallback_used`, `router.economy`).
- Per-process breakers and rate limiters are not shared across workers; a shared
  store (Redis) is the next step at scale.
- Provider clients come from LangChain integrations (ADR 009); we maintain only the
  routing, breaker and accounting layers on top.
