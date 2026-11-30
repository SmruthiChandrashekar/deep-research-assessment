# ADR 005: Evaluation method for comparing architectures

- **Status:** Accepted
- **Requirements:** R12, R16, R17, N11

## Context
The brief requires "some concrete way of judging which architecture produced
better research", stored rather than asserted. There is no ground-truth answer for
open research questions, and an LLM judge alone is known to be biased (position,
length, self-preference).

## Options
1. **LLM-as-judge only, scoring each report independently.** Simple, but absolute
   scores drift and bias goes unchecked.
2. **Deterministic metrics only.** Objective, but cannot judge depth or relevance.
3. **Hybrid:** deterministic metrics plus a pairwise LLM judge with bias controls.

## Decision
Option 3.

- **Deterministic metrics** from stored data: distinct sources and domains cited,
  citation validity, uncited paragraphs, latency, LLM calls, tokens, estimated cost.
- **Grounding rate:** a seeded sample of up to 8 cited claims per report, each
  checked against its quoted source excerpt (supported 1, partial 0.5, unsupported 0).
- **Pairwise judge** with a rubric (comprehensiveness, depth, grounding,
  relevance, clarity; 1–10 with reasons). Each pair is judged **in both orders**;
  inconsistent verdicts count as a tie. Architecture names are hidden. The judge
  uses a **different model family** than the synthesizer (enforced by the router),
  at temperature 0.
- **Score:** `overall = 100 × (0.6 × judge + 0.4 × deterministic quality)`. Cost
  and latency are reported next to it, not mixed in, so quality and efficiency can
  be read separately.
- **Stored** in `evaluations` with judge model and prompt version; the comparison
  records the winner.

## Consequences
- Each comparison costs extra LLM calls (two per pair plus grounding checks).
- Results are reproducible for a given judge model and prompt version.
- The weights are a judgment call; `EVALUATION.md` will show per-dimension scores
  so a reader can apply different weights.
