"""The structured research report every architecture must produce.

JSON is the source of truth (docs/ASSUMPTIONS.md A3); Markdown is rendered from
it. Citations in section text use ``[n]`` markers that refer to ``Citation.number``.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class Citation(BaseModel):
    number: int = Field(ge=1, description="The n in a [n] marker")
    source_id: str = Field(description="Id of a source this run retrieved")
    url: str
    title: str = ""


class ReportSection(BaseModel):
    heading: str = Field(min_length=1)
    content: str = Field(min_length=1, description="Prose with [n] citation markers")


class ResearchReport(BaseModel):
    title: str = Field(min_length=1)
    executive_summary: str = Field(min_length=1)
    sections: list[ReportSection] = Field(min_length=2)
    key_findings: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)

    def to_markdown(self) -> str:
        parts = [f"# {self.title}", "", self.executive_summary, ""]
        for section in self.sections:
            parts += [f"## {section.heading}", "", section.content, ""]
        for heading, items in (
            ("Key findings", self.key_findings),
            ("Limitations", self.limitations),
            ("Open questions", self.open_questions),
        ):
            if items:
                parts += [f"## {heading}", "", *[f"- {item}" for item in items], ""]
        if self.citations:
            parts += ["## Sources", ""]
            parts += [f"[{c.number}] {c.title or c.url} — {c.url}" for c in self.citations]
        return "\n".join(parts).rstrip() + "\n"
