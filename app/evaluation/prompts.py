"""Versioned judge prompts. The version is stored with every evaluation, so scores
from different prompt versions are never compared by accident."""

from __future__ import annotations

from app.guardrails.runtime import SOURCE_RULE

JUDGE_PROMPT_VERSION = "judge-v1"

RUBRIC = (
    "Score each report from 1 (poor) to 10 (excellent) on:\n"
    "- comprehensiveness: covers the important aspects of the question\n"
    "- depth: explains mechanisms, numbers and tradeoffs, not just surface statements\n"
    "- grounding: claims are tied to cited sources; no unsupported assertions\n"
    "- relevance: stays on the question asked\n"
    "- clarity: well organised and easy to follow"
)

PAIRWISE_SYSTEM = (
    "You are an impartial evaluator of research reports. Two reports, A and B, answer the same "
    "question. Judge only their content against the rubric. Ignore length unless it adds substance, "
    "ignore which report comes first, and do not reward confident tone without evidence.\n\n"
    + RUBRIC
    + "\n\nThen pick the better report overall (A, B, or tie if they are genuinely equal) and "
    "explain the decisive differences in at most four sentences."
)

GROUNDING_SYSTEM = (
    "You check whether claims from a research report are supported by the sources they cite. "
    "For each claim, read the cited source excerpts and label it: supported (the excerpt states "
    "it), partial (the excerpt supports part of it, or a weaker version), or unsupported (the "
    "excerpt does not say it, or contradicts it). Judge only from the excerpts given, not from "
    "your own knowledge. " + SOURCE_RULE
)
