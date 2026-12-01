"""Evidence notes: pages become a few short claims, each with a verbatim quote.

Agents never put raw pages into prompts; they synthesize from notes. Every note's
quote is checked against the page text, and notes whose quote cannot be found are
dropped. That makes "quote the source" a deterministic check rather than a hope.
"""

from __future__ import annotations

import re
from typing import Protocol

from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field

from app.guardrails.runtime import SOURCE_RULE, fence_source
from app.llm.routing import ModelRole
from app.llm.schemas import StrictModel

NOTES_PROMPT_VERSION = "notes-v1"

NOTES_SYSTEM = (
    "You extract evidence for a research question from one web source. "
    + SOURCE_RULE
    + " Return at most 5 notes. Each note is one specific fact relevant to the question, with a quote "
    "copied word for word from the source (at most 40 words). Return no notes if nothing is relevant."
)


class EvidenceNote(StrictModel):
    claim: str = Field(description="One specific fact, in your own words")
    quote: str = Field(description="Verbatim passage from the source supporting the claim")


class EvidenceNotes(StrictModel):
    notes: list[EvidenceNote] = Field(default_factory=list, max_length=5)


class StructuredModel(Protocol):
    async def structured(
        self, role: ModelRole, messages: LanguageModelInput, schema: type[EvidenceNotes]
    ) -> EvidenceNotes: ...


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower().strip("\"'“”‘’ .")


def quote_in_text(quote: str, text: str, *, min_chars: int = 12) -> bool:
    q = _normalize(quote)
    return len(q) >= min_chars and q in _normalize(text)


async def extract_notes(
    model: StructuredModel, *, question: str, number: int, url: str, text: str, max_chars: int
) -> tuple[list[EvidenceNote], int]:
    """Returns the verified notes and how many were dropped for unverifiable quotes."""
    excerpt = text[:max_chars]
    prompt = f"Research question: {question}\n\n{fence_source(number, url, excerpt)}"
    result = await model.structured(
        ModelRole.NOTES, [SystemMessage(NOTES_SYSTEM), HumanMessage(prompt)], EvidenceNotes
    )
    verified = [n for n in result.notes if quote_in_text(n.quote, excerpt)]
    return verified, len(result.notes) - len(verified)
