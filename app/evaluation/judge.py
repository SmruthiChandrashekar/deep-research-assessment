"""The model-based layer: a grounding check per run and a pairwise judge per pair.

Bias controls:
- **Different model family.** The judge role routes to a family that wrote none of
  the reports (checked at startup, ``RoutingPolicyError`` otherwise).
- **Both orders.** Every pair is judged twice with the positions swapped. If the two
  verdicts disagree, the pair counts as a tie and is flagged inconsistent, so
  position bias cannot pick a winner.
- **Blind.** Reports are labelled A and B; architecture names never reach the judge.
- **Deterministic settings.** Temperature 0, strict schemas, versioned prompts.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from opentelemetry import trace

from app.agents.base import ModelGateway
from app.core import metrics as prom
from app.domain.report import ResearchReport
from app.evaluation.metrics import RunEvidence, sample_claims
from app.evaluation.prompts import GROUNDING_SYSTEM, PAIRWISE_SYSTEM
from app.evaluation.schemas import GroundingVerdict, PairVerdict
from app.guardrails.runtime import fence_source
from app.llm.routing import ModelRole

tracer = trace.get_tracer("deep_research.evaluation")

REPORT_CHARS = 12_000  # per report in a pairwise prompt
GROUNDING_CHARS = 30_000  # all source excerpts in one grounding prompt
EXCERPT_CHARS = 6_000  # one source excerpt at most


# --------------------------------------------------------------------------- grounding


async def check_grounding(llm: ModelGateway, evidence: RunEvidence) -> dict[str, Any] | None:
    """Label up to eight sampled claims as supported, partial or unsupported against
    the excerpts of the sources they cite (one model call). None if nothing to check."""
    sample = sample_claims(evidence)
    if not sample:
        return None
    numbers = sorted({n for c in sample for n in c.numbers if n in evidence.sources})
    per_source = min(EXCERPT_CHARS, GROUNDING_CHARS // max(len(numbers), 1))
    sources_block = "\n\n".join(
        fence_source(n, evidence.sources[n].url, evidence.sources[n].excerpt[:per_source]) for n in numbers
    )
    claims_block = "\n".join(
        f"{c.id}. {c.text} (cites {', '.join(f'[{n}]' for n in c.numbers)})" for c in sample
    )
    with tracer.start_as_current_span(
        "eval.grounding",
        attributes={
            "research.run_id": str(evidence.run_id),
            "eval.claims": len(sample),
            "eval.sources": len(numbers),
        },
    ) as span:
        verdict = await llm.structured(
            ModelRole.JUDGE,
            [
                SystemMessage(GROUNDING_SYSTEM),
                HumanMessage(
                    f"Source excerpts:\n{sources_block}\n\nClaims:\n{claims_block}\n\n"
                    "Label every claim by its number."
                ),
            ],
            GroundingVerdict,
        )
        labels = {item.claim_id: item.label for item in verdict.labels if 1 <= item.claim_id <= len(sample)}
        if not labels:
            return None
        counts = Counter(labels.values())
        rate = (counts["supported"] + 0.5 * counts["partial"]) / len(labels)
        span.set_attribute("eval.grounding_rate", round(rate, 3))
    return {
        "grounding_rate": round(rate, 3),
        "claims_checked": len(labels),
        "supported": counts["supported"],
        "partial": counts["partial"],
        "unsupported": counts["unsupported"],
        "claims": [
            {"claim": c.text[:300], "cites": list(c.numbers), "label": labels.get(c.id, "unchecked")}
            for c in sample
        ],
    }


# --------------------------------------------------------------------------- pairwise


@dataclass
class PairResult:
    first: uuid.UUID
    second: uuid.UUID
    winner: uuid.UUID | None  # None: a tie, or the two orders disagreed
    consistent: bool  # both orders picked the same outcome
    scores: dict[uuid.UUID, list[dict[str, int]]] = field(default_factory=dict)  # rubric, one per order
    reasoning: list[str] = field(default_factory=list)  # "first as A: …", "second as A: …"


def render(report: ResearchReport) -> str:
    text = report.to_markdown()
    return text if len(text) <= REPORT_CHARS else text[:REPORT_CHARS] + "\n[report truncated]"


async def _verdict(llm: ModelGateway, question: str, a: ResearchReport, b: ResearchReport) -> PairVerdict:
    return await llm.structured(
        ModelRole.JUDGE,
        [
            SystemMessage(PAIRWISE_SYSTEM),
            HumanMessage(
                f"Question: {question}\n\n=== Report A ===\n{render(a)}\n\n=== Report B ===\n{render(b)}"
            ),
        ],
        PairVerdict,
    )


async def judge_pair(llm: ModelGateway, question: str, x: RunEvidence, y: RunEvidence) -> PairResult:
    """Judge x against y twice, swapping positions; agreeing verdicts decide."""
    assert x.report is not None
    assert y.report is not None
    with tracer.start_as_current_span(
        "eval.judge", attributes={"eval.first_run_id": str(x.run_id), "eval.second_run_id": str(y.run_id)}
    ) as span:
        first = await _verdict(llm, question, x.report, y.report)  # x is A
        second = await _verdict(llm, question, y.report, x.report)  # y is A
        outcome_1 = {"A": x.run_id, "B": y.run_id, "tie": None}[first.winner]
        outcome_2 = {"A": y.run_id, "B": x.run_id, "tie": None}[second.winner]
        consistent = outcome_1 == outcome_2
        span.set_attribute("eval.consistent", consistent)
        prom.EVAL_JUDGMENTS.labels("consistent" if consistent else "position_bias").inc()
    return PairResult(
        first=x.run_id,
        second=y.run_id,
        winner=outcome_1 if consistent else None,
        consistent=consistent,
        scores={
            x.run_id: [first.report_a.as_dict(), second.report_b.as_dict()],
            y.run_id: [first.report_b.as_dict(), second.report_a.as_dict()],
        },
        reasoning=[f"first as A: {first.reasoning}", f"second as A: {second.reasoning}"],
    )
