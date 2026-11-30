# ADR 004: Search provider

- **Status:** Accepted
- **Requirements:** R5, N6, N10

## Context
The agent must use web search. Any free-tier API or a defensible scraping approach
is acceptable. Search results feed citations, so stable URLs and useful snippets
matter.

## Options
1. **Tavily.** Built for LLM agents, returns cleaned content with results, has a
   free tier. Needs an API key.
2. **DuckDuckGo via the `ddgs` package.** No key. Unofficial, rate-limited and
   synchronous; acceptable as a fallback.
3. **Gemini grounding with Google Search.** Convenient, but ties search to one LLM
   provider and hides which queries ran, which weakens the trace.
4. **Scraping a search engine directly.** Fragile and against most terms of service.

## Decision
Tavily as primary, DuckDuckGo as fallback (wrapped in `asyncio.to_thread`), and a
`fake` provider for tests. All behind one `SearchProvider` interface returning
`{url, title, snippet}`. Results are normalized (tracking parameters stripped),
deduplicated per run and cached per query string to save quota and make reruns
reproducible. The same circuit-breaker logic as LLM providers applies.

## Consequences
- Every search query and result count is a step and a span, which makes the trace
  explain where each source came from.
- Free-tier quotas limit benchmark size; caching softens this.
- Check the current Tavily documentation for authentication and limits before use.
