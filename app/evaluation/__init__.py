"""Evaluation of comparisons: which architecture did better on one query, and why
(docs/ARCHITECTURE.md §8, Phase 9).

Two layers, stored per run in ``evaluations``:

1. **Measured metrics** (``metrics.py``): citation validity and density, source
   coverage, and a grounding check of sampled claims against their sources;
   efficiency (latency, model calls, tokens, cost) is reported separately.
2. **Pairwise LLM judge** (``judge.py``): every pair of reports, in both orders,
   with architecture names hidden, from a model family that wrote none of them.

``scoring.py`` combines them into a score, a rank and a plain-language summary;
``evaluator.py`` loads the runs, calls both layers and stores the result.
"""
