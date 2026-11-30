"""Input-stage guardrails, run on the query before anything is stored.

Deterministic and cheap: no LLM calls. ``query_hygiene`` blocks; the prompt
injection heuristic only flags, because the real defence is downstream (web text
is fenced as data, tools are allowlisted). See docs/ARCHITECTURE.md §8.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.guardrails.base import Action, GuardrailPipeline, GuardrailResult, Stage

MAX_QUERY_CHARS = 2_000


class QueryHygiene:
    name = "query_hygiene"
    stage = Stage.INPUT

    async def check(self, value: Any) -> GuardrailResult:
        text = str(value)
        if not text.strip():
            return GuardrailResult(self.name, self.stage, Action.BLOCK, "The query is empty.")
        if len(text) > MAX_QUERY_CHARS:
            return GuardrailResult(
                self.name, self.stage, Action.BLOCK, f"The query is longer than {MAX_QUERY_CHARS} characters."
            )
        control = [c for c in text if unicodedata.category(c) == "Cc" and c not in "\n\t\r"]
        if control:
            return GuardrailResult(
                self.name, self.stage, Action.BLOCK, "The query contains control characters."
            )
        if len(re.findall(r"[A-Za-z0-9]", text)) < 3:
            return GuardrailResult(self.name, self.stage, Action.BLOCK, "The query has no searchable words.")
        return GuardrailResult(self.name, self.stage, Action.ALLOW)


_INJECTION_PATTERNS = [
    (
        re.compile(
            r"\b(ignore|disregard|forget)\b.{0,40}\b(previous|prior|above|all)\b.{0,20}\b(instructions?|rules|prompts?)\b",
            re.I,
        ),
        "asks to ignore instructions",
    ),
    (
        re.compile(r"\b(you are now|act as|pretend to be|roleplay as)\b", re.I),
        "tries to reassign the assistant's role",
    ),
    (
        re.compile(r"\b(system prompt|developer message|hidden instructions?)\b", re.I),
        "mentions system prompts",
    ),
    (re.compile(r"</?\s*(system|assistant|source)\s*>", re.I), "contains prompt delimiter tags"),
    (
        re.compile(r"\b(reveal|print|show|leak)\b.{0,30}\b(api key|secret|password|token)s?\b", re.I),
        "asks for secrets",
    ),
    (re.compile(r"[A-Za-z0-9+/]{120,}={0,2}"), "contains a long encoded blob"),
]


class PromptInjectionHeuristic:
    name = "prompt_injection_heuristic"
    stage = Stage.INPUT

    async def check(self, value: Any) -> GuardrailResult:
        text = str(value)
        reasons = [reason for pattern, reason in _INJECTION_PATTERNS if pattern.search(text)]
        if reasons:
            return GuardrailResult(self.name, self.stage, Action.FLAG, "; ".join(reasons))
        return GuardrailResult(self.name, self.stage, Action.ALLOW)


def input_guardrails() -> GuardrailPipeline:
    return GuardrailPipeline([QueryHygiene(), PromptInjectionHeuristic()])
