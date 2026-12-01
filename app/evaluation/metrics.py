"""Measured metrics: computed from what the run stored, without a model.

- **citation_validity:** share of ``[n]`` markers that pointed to a retrieved
  source (invalid markers were already removed and counted by the output guardrail).
- **citation_density:** share of report paragraphs with at least one citation.
- **source_coverage:** distinct sources cited, scaled so ``COVERAGE_TARGET`` or more
  scores 1.0; distinct domains are reported alongside.
- **grounding_rate** (filled in by the judge layer): sampled claims checked against
  the cited sources' text.
- **Efficiency** (latency, model calls, tokens, cost) is reported, never folded
  into quality, so "better" and "cheaper" stay separate statements.

Claim sampling is seeded by the run id, so re-evaluating a run checks the same claims.
"""

from __future__ import annotations

import random
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.domain.report import ResearchReport

COVERAGE_TARGET = 5  # distinct cited sources for full coverage credit
CLAIM_SAMPLE_SIZE = 8

_MARKER = re.compile(r"\[(\d+)\]")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


@dataclass(frozen=True)
class SourceEvidence:
    number: int  # the [n] the report uses
    source_id: str
    url: str
    domain: str
    excerpt: str


@dataclass
class RunEvidence:
    """Everything the evaluator needs about one run, loaded once."""

    run_id: uuid.UUID
    architecture: str
    status: str
    error_code: str = ""
    report: ResearchReport | None = None
    citation_stats: dict[str, int] = field(default_factory=dict)
    sources: dict[int, SourceEvidence] = field(default_factory=dict)  # by citation number
    usage: dict[str, Any] = field(default_factory=dict)
    latency_seconds: float | None = None

    @property
    def has_report(self) -> bool:
        return self.report is not None


@dataclass(frozen=True)
class Claim:
    id: int
    text: str
    numbers: tuple[int, ...]


def paragraphs(report: ResearchReport) -> list[str]:
    parts = [report.executive_summary, *(s.content for s in report.sections)]
    return [p.strip() for text in parts for p in text.split("\n\n") if p.strip()]


def claims(report: ResearchReport) -> list[Claim]:
    """Sentences that carry at least one citation marker, in report order."""
    found: list[Claim] = []
    for paragraph in paragraphs(report):
        for sentence in _SENTENCE_END.split(paragraph):
            numbers = tuple(dict.fromkeys(int(n) for n in _MARKER.findall(sentence)))
            if numbers:
                found.append(Claim(len(found) + 1, sentence.strip(), numbers))
    return found


def sample_claims(evidence: RunEvidence, k: int = CLAIM_SAMPLE_SIZE) -> list[Claim]:
    """Up to ``k`` cited claims whose sources have text, chosen with a seed from the
    run id (reproducible) and renumbered 1..k in report order."""
    if evidence.report is None:
        return []
    checkable = [c for c in claims(evidence.report) if any(n in evidence.sources for n in c.numbers)]
    rng = random.Random(evidence.run_id.int)
    chosen = sorted(rng.sample(checkable, min(k, len(checkable))), key=lambda c: c.id)
    return [Claim(i + 1, c.text, c.numbers) for i, c in enumerate(chosen)]


def measured(evidence: RunEvidence) -> dict[str, Any]:
    """Quality and efficiency metrics for one run (no grounding yet)."""
    usage = evidence.usage
    efficiency = {
        "latency_seconds": round(evidence.latency_seconds, 1)
        if evidence.latency_seconds is not None
        else None,
        "llm_calls": int(usage.get("llm_calls", 0)),
        "searches": int(usage.get("searches", 0)),
        "tokens": int(usage.get("tokens_in", 0)) + int(usage.get("tokens_out", 0)),
        "cost_usd": round(float(usage.get("est_cost_usd", 0.0)), 6),
    }
    if evidence.report is None:
        return {"status": evidence.status, "error_code": evidence.error_code, **efficiency}

    stats = evidence.citation_stats
    valid, invalid = int(stats.get("valid", 0)), int(stats.get("invalid", 0))
    cited_numbers = {c.number for c in evidence.report.citations}
    cited = [evidence.sources[n] for n in cited_numbers if n in evidence.sources]
    all_paragraphs = paragraphs(evidence.report)
    with_citation = sum(1 for p in all_paragraphs if _MARKER.search(p))
    distinct_sources = len({s.source_id for s in cited})
    return {
        "status": evidence.status,
        "citation_validity": round(valid / (valid + invalid), 3) if valid + invalid else 0.0,
        "citation_density": round(with_citation / len(all_paragraphs), 3) if all_paragraphs else 0.0,
        "source_coverage": round(min(distinct_sources / COVERAGE_TARGET, 1.0), 3),
        "distinct_sources_cited": distinct_sources,
        "distinct_domains_cited": len({s.domain for s in cited}),
        "citations_valid": valid,
        "citations_removed": invalid,
        "sections": len(evidence.report.sections),
        **efficiency,
    }


QUALITY_KEYS = ("citation_validity", "citation_density", "source_coverage", "grounding_rate")


def quality_score(metrics: dict[str, Any]) -> float:
    """Mean of the quality metrics that are present (0..1). Grounding is left out
    when it could not be checked, rather than counted as zero."""
    values = [float(metrics[k]) for k in QUALITY_KEYS if metrics.get(k) is not None]
    return sum(values) / len(values) if values else 0.0
