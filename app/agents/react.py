"""Architecture A: ReAct single agent (docs/ARCHITECTURES.md §3).

One model with tool calling decides its next action after every observation.

    START → agent ⇄ tools → … → synthesize → END
    agent → tools        the model called a tool
    agent → agent        the model answered in text before enough evidence (nudged, at most max_nudges)
    agent → synthesize   the model answered in text with enough evidence (an implicit finish),
                         the step budget is spent, or a budget ran out
    tools → synthesize   the finish tool was accepted

Guardrails specific to A: a step cap (``max_steps``), repeated-search detection
(``repeat_action``: the agent is told to try another angle), the tool allowlist,
nudges when the model replies without a tool, ``finish_without_evidence``, and a
bounded prompt: the history the model sees is compacted once it passes
``react_prompt_tokens`` (``compact_history``), so the loop never outgrows a
provider's per-request limit.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from app.agents import prompts
from app.agents.base import BudgetExceeded, RunContext
from app.agents.common import Graph, GraphArchitecture, Node, ResearchState, synthesize
from app.domain.enums import StepType
from app.domain.run_state import RunPhase
from app.llm.routing import ModelRole
from app.tools.research_tools import UnknownSource

NUDGE = "Use one of your tools, or call finish if the evidence already covers the question."
SHORTENED = "(Shortened to keep the prompt small; the evidence is saved and will be used in the report.)"
_RESULT_HEADER = re.compile(r"^\[\d+\] ")
SNIPPET_CHARS = 200  # enough to choose what to read; the full page comes from read_source


def _prompt_tokens(messages: Sequence[Any]) -> int:
    return sum(len(str(m.content)) + len(str(getattr(m, "tool_calls", ""))) for m in messages) // 4


def _shorten(message: ToolMessage) -> ToolMessage:
    text = str(message.content)
    # Search results keep their numbered titles so the agent can still read them.
    headers = [line[:160] for line in text.splitlines() if _RESULT_HEADER.match(line)]
    short = "\n".join(headers) if headers else text[:200]
    return message.model_copy(update={"content": f"{short}\n{SHORTENED}"})


def compact_history(messages: Sequence[Any], max_tokens: int, keep_recent: int = 2) -> list[Any]:
    """The messages to send the model: oldest tool results are shortened, one at a
    time, until the prompt fits ``max_tokens``. The newest ``keep_recent`` results
    stay whole, and every tool call keeps its reply, so the history stays valid.
    The graph state itself is not changed."""
    out = list(messages)
    if _prompt_tokens(out) <= max_tokens:
        return out
    tool_positions = [i for i, m in enumerate(out) if isinstance(m, ToolMessage)]
    older = tool_positions[: max(len(tool_positions) - keep_recent, 0)]
    for i in older:
        if SHORTENED not in str(out[i].content):
            out[i] = _shorten(out[i])
        if _prompt_tokens(out) <= max_tokens:
            break
    return out


def _normalize(query: str) -> str:
    return " ".join(query.lower().split())


def route_after_tools(state: ResearchState) -> str:
    return "synthesize" if state.get("finished") else "agent"


def route_after_agent(state: ResearchState) -> str:
    if state.get("finished"):
        return "synthesize"
    messages = state.get("messages", [])
    last = messages[-1] if messages else None
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return "agent"


class ReactArchitecture(GraphArchitecture):
    name = "react"
    description = (
        "One model with tool calling decides its next action after every observation: search, read a "
        "source, or finish. Planning is implicit."
    )
    control_flow = "LLM-driven loop: agent ⇄ tools until the agent calls finish or the budget is spent"
    model_roles: Sequence[ModelRole] = (ModelRole.WORKER, ModelRole.NOTES, ModelRole.SYNTHESIZER)
    # "mcp:*": tools from allowlisted MCP servers (MCP_SERVERS) are offered to this agent too.
    allowed_tools = frozenset({"web_search", "read_source", "finish", "mcp:*"})
    node_names = ("agent", "tools", "synthesize")

    def wire(self, graph: Graph) -> None:
        graph.set_entry_point("agent")
        graph.add_conditional_edges(
            "agent", route_after_agent, {"tools": "tools", "agent": "agent", "synthesize": "synthesize"}
        )
        graph.add_conditional_edges(
            "tools", route_after_tools, {"agent": "agent", "synthesize": "synthesize"}
        )
        graph.set_finish_point("synthesize")

    def nodes(self, ctx: RunContext) -> dict[str, Node]:
        tools = ctx.tools.langchain_tools()

        async def agent(state: ResearchState) -> dict[str, Any]:
            turn = state.get("turns", 0)
            history = list(state.get("messages", []))
            new: list[Any] = []
            if not history:
                new = [SystemMessage(prompts.REACT_SYSTEM), HumanMessage(state["query"])]
                history = list(new)
            if turn >= ctx.budget.budget.max_steps:
                ctx.add_limitation(f"Stopped after {turn} agent steps (the step budget).")
                return {"messages": new, "finished": True}
            try:
                async with ctx.recorder.step(
                    StepType.NODE, "agent.decide", {"turn": turn}, node="agent"
                ) as step:
                    prompt = compact_history(history, ctx.options.react_prompt_tokens)
                    reply = await ctx.llm.chat_model(ModelRole.WORKER, tools=tools).ainvoke(prompt)
                    calls = reply.tool_calls if isinstance(reply, AIMessage) else []
                    step.output = {
                        "tool_calls": [{"name": c["name"], "args": c["args"]} for c in calls],
                        "prompt_tokens_estimate": _prompt_tokens(prompt),
                    }
                    if not calls:
                        step.output["text"] = str(reply.content)[:300]
            except BudgetExceeded as exc:
                ctx.add_limitation(
                    f"Research stopped early: the {exc.limit.replace('_', ' ')} budget was reached."
                )
                return {"messages": new, "finished": True}
            if turn == 0 and calls:
                await ctx.save_plan(
                    {"first_actions": [{"name": c["name"], "args": c["args"]} for c in calls]},
                    "implicit plan: the agent's first action",
                )
            new.append(reply)
            if not calls:
                # A text answer means the agent considers research done. Treat it as
                # finish, under the same evidence rule as the finish tool.
                if self._has_enough_evidence(ctx):
                    async with ctx.recorder.step(StepType.NODE, "agent.text_as_finish", {}) as step:
                        step.output = {"action": "finish"}
                    return {"messages": new, "finished": True}
                nudges = state.get("nudges", 0) + 1
                if nudges > ctx.options.max_nudges:
                    ctx.add_limitation("The agent stopped calling tools before finishing.")
                    return {"messages": new, "finished": True, "nudges": nudges}
                new.append(HumanMessage(self._nudge(ctx, [*history, reply])))
                return {"messages": new, "nudges": nudges}
            return {"messages": new}

        async def run_tools(state: ResearchState) -> dict[str, Any]:
            await ctx.set_phase(RunPhase.RESEARCHING)
            last = state["messages"][-1]
            assert isinstance(last, AIMessage)
            searched = list(state.get("searched", []))
            replies: list[ToolMessage] = []
            finished = False
            refusals = state.get("finish_refusals", 0)
            for call in last.tool_calls:
                name, args = call["name"], call.get("args") or {}
                call_id = call.get("id") or name
                content: str | None
                if name == "finish":
                    content, accepted = await self._finish(ctx, refusals)
                    finished = finished or accepted
                    refusals += 0 if accepted else 1
                else:
                    content = await self._execute(ctx, name, args, searched)
                if content is None:  # budget ran out mid-turn
                    finished = True
                    content = "Budget reached; research is ending."
                replies.append(ToolMessage(content=content, tool_call_id=call_id, name=name))
            return {
                "messages": replies,
                "turns": state.get("turns", 0) + 1,
                "searched": searched,
                "finished": finished,
                "finish_refusals": refusals,
            }

        async def write(state: ResearchState) -> dict[str, Any]:
            return {"report": await synthesize(ctx)}

        return {"agent": agent, "tools": run_tools, "synthesize": write}

    @staticmethod
    def _has_enough_evidence(ctx: RunContext) -> bool:
        sources_with_notes = len({n.source_number for n in ctx.tools.notes_for()})
        return sources_with_notes >= ctx.options.min_sources_before_finish

    @staticmethod
    def _nudge(ctx: RunContext, history: Sequence[Any]) -> str:
        """What to tell an agent that replied with text instead of a tool call. While
        evidence is short, name sources it has not tried to read yet."""
        have = len({n.source_number for n in ctx.tools.notes_for()})
        wanted = ctx.options.min_sources_before_finish
        if have >= wanted:
            return NUDGE
        tried: set[int] = set()
        for message in history:
            for call in getattr(message, "tool_calls", None) or []:
                if call["name"] == "read_source":
                    try:
                        tried.add(int((call.get("args") or {}).get("source_id", 0)))
                    except (TypeError, ValueError):
                        continue
        unread = [s.number for s in ctx.tools.sources() if s.number not in tried][:3]
        if unread:
            options = ", ".join(f"[{n}]" for n in unread)
            return (
                f"Reply with a tool call, not text. Only {have} source(s) have given evidence; "
                f"read one of {options} with read_source, then call finish."
            )
        return (
            f"Reply with a tool call, not text. Only {have} source(s) have given evidence; "
            "run web_search with a new query, then read a result."
        )

    async def _finish(self, ctx: RunContext, refusals: int) -> tuple[str, bool]:
        """Guardrail ``finish_without_evidence``: refuse to finish until enough sources
        gave evidence, at most ``max_finish_refusals`` times, so the report has
        something to cite. A run that cannot find evidence still ends."""
        sources_with_notes = len({n.source_number for n in ctx.tools.notes_for()})
        wanted = ctx.options.min_sources_before_finish
        if sources_with_notes >= wanted or refusals >= ctx.options.max_finish_refusals:
            if sources_with_notes < wanted:
                ctx.add_limitation(f"The agent finished with evidence from {sources_with_notes} source(s).")
            return "Research finished.", True
        async with ctx.recorder.step(
            StepType.GUARDRAIL,
            "guardrail.finish_without_evidence",
            {"sources_with_notes": sources_with_notes},
        ) as step:
            step.output = {"action": "refuse", "wanted": wanted}
        return (
            f"Not finished: only {sources_with_notes} source(s) have given evidence so far. Read at least "
            f"{wanted - sources_with_notes} more with read_source(source_id) using numbers from web_search, "
            "then call finish.",
            False,
        )

    async def _execute(
        self, ctx: RunContext, name: str, args: dict[str, Any], searched: list[str]
    ) -> str | None:
        if name not in self.allowed_tools and name not in {t.name for t in ctx.tools.langchain_tools()}:
            async with ctx.recorder.step(
                StepType.GUARDRAIL, "guardrail.tool_allowlist", {"tool": name}
            ) as step:
                step.output = {"action": "block"}
            return f"The tool {name!r} is not available to this agent."
        try:
            if name == "web_search":
                query = str(args.get("query", "")).strip()
                if not query:
                    return "web_search needs a non-empty query."
                if _normalize(query) in searched:
                    async with ctx.recorder.step(
                        StepType.GUARDRAIL, "guardrail.repeat_action", {"query": query}
                    ) as step:
                        step.output = {"action": "flag"}
                    return "You already ran this search. Try a different angle or read a source."
                searched.append(_normalize(query))
                refs = await ctx.tools.search(query)
                if not refs:
                    return "No results."
                return "\n".join(
                    f"[{r.number}] {r.title} — {r.url}\n{r.snippet[:SNIPPET_CHARS]}" for r in refs
                )
            if name == "read_source":
                try:
                    number = int(args.get("source_id", 0))
                    notes = await ctx.tools.read(number, question=ctx.query)
                except (UnknownSource, ValueError):
                    return f"There is no source {args.get('source_id')!r}; use a number from web_search."
                if not notes:
                    return f"Source [{number}] had no usable evidence."
                return "\n".join(f'- {n.claim} (quote: "{n.quote}") [{n.source_number}]' for n in notes)
            if name == "finish":
                return "Research finished."
            tool = next(t for t in ctx.tools.langchain_tools() if t.name == name)  # MCP and other tools
            async with ctx.recorder.step(StepType.TOOL_CALL, f"tool.{name}", args) as step:
                output = await tool.ainvoke(args)
                step.output = {"output": str(output)[:2_000]}
            return output if isinstance(output, str) else json.dumps(output, default=str)
        except BudgetExceeded as exc:
            ctx.add_limitation(
                f"Research stopped early: the {exc.limit.replace('_', ' ')} budget was reached."
            )
            return None
