# ADR 006: Layered guardrails

- **Status:** Accepted
- **Requirements:** N2, N3, N4

## Context
The system takes free text from callers, sends it to LLMs, downloads arbitrary web
pages, and stores generated reports. Each step has its own risks: malformed or
malicious input, prompt injection hidden in pages, runaway cost, server-side
request forgery, invalid output and made-up citations.

## Options
1. **Ad-hoc checks inside each component.** Quick, but scattered, inconsistent,
   and invisible in traces.
2. **An external guardrail framework** (NeMo Guardrails, Guardrails AI). Powerful,
   but heavy, LLM-call-hungry, and hard to explain in a short assessment.
3. **A small pipeline of independent checks** with one result type, run at three
   stages, recorded on spans and as metrics.

## Decision
Option 3 ([app/guardrails/base.py](../../app/guardrails/base.py)).

- Every guardrail has a `name` and a `stage` (`input`, `runtime`, `output`) and
  returns `allow`, `flag`, `redact` (with a replacement value) or `block`.
- The pipeline runs a stage's checks in order, applies redactions, and stops at
  the first block.
- Results are recorded as span events, in the `guardrail_events` table, and as the
  `guardrail_actions_total` metric.
- The catalogue is in [ARCHITECTURE.md §8](../ARCHITECTURE.md#8-guardrails).
  Initial checks are deterministic (no extra LLM calls); an LLM-based or moderation
  check can be added as another stage member.

## Consequences
- One place to read and test every safety rule.
- Heuristic prompt-injection detection only **flags**; the real defence is fencing
  web text as data and never letting it select tools outside the allowlist.
- No topic-based content policy (see [ASSUMPTIONS.md A11](../ASSUMPTIONS.md)).
