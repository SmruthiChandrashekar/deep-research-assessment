# Agent architectures

The brief asks for 2–3 *"structurally different approaches to the same research
problem, not the same loop with different prompts."* We build three. This
document describes each design, why it exists, and what we expect it to trade
off. The measured numbers replace the expectations after the Phase 9 benchmark.

## 1. What "structurally different" means here

For each architecture, ask one question: **who decides what happens next?**

| | A · ReAct single agent | B · Planner + parallel workers | C · Draft-critique-revise |
|---|---|---|---|
| Next step decided by | The LLM, on every turn | A plan fixed before research starts | A critic judging a complete draft |
| Control-flow shape | Sequential loop | Fan-out, then fan-in | Refinement loop over the whole report |
| Planning | Implicit, one action at a time | Explicit decomposition into sub-questions | Outline, then re-planned from each critique |
| Concurrency | None | Sub-questions researched at the same time | Follow-up searches for one critique round run together |
| Re-planning | Every turn (implicitly) | At most one gap-filling round | Once per critique round |
| Stops when | Model calls `finish`, or budget runs out | All workers have returned | Critic score reaches the threshold, nothing left to fix, or max rounds |
| Registry name | `react` | `plan_parallel` | `critique` |

The code that picks the next step is different in each one. That is the test we
apply, and the one a reviewer can check in a minute.

**Built with LangGraph** ([ADR 009](adr/009-langgraph-langchain.md)). Each
architecture is its own `StateGraph`, so the difference is visible in the graph
itself: a cycle for A, a `Send` fan-out for B, a critic-controlled loop for C. The
diagrams below are what `graph.get_graph().draw_mermaid()` will produce from the
code. Models, tools and structured output come from LangChain.

## 2. What all three share

Keeping everything else identical means a difference in scores is caused by the
architecture, not by better tools (requirement N11).

```mermaid
flowchart TB
    orch[Run orchestrator<br/>lifecycle · deadline · cancel] --> ctx[RunContext]
    ctx --> A[A · react]
    ctx --> B[B · plan_parallel]
    ctx --> C[C · critique]
    A & B & C --> shared
    subgraph shared [Shared by every architecture]
        aigw[AI gateway<br/>model router · fallback · breakers]
        tools[Tools<br/>search · fetch · evidence notes]
        budget[Budget tracker]
        rec[Run recorder<br/>steps + spans]
        synth[Synthesizer<br/>structured report]
        guard[Guardrail pipeline]
    end
```

| Shared piece | Contract |
|--------------|----------|
| `ResearchArchitecture` protocol | `name`, `description`, `control_flow`, `model_roles`, `allowed_tools`, `build_graph(ctx)` returning a compiled LangGraph graph, and `async run(ctx) -> ResearchReport` ([app/agents/base.py](../app/agents/base.py)) |
| Models | LangChain chat models chosen per role by the model router, with retries and fallbacks (`with_retry`, `with_fallbacks`) |
| Recording | A LangChain callback handler writes every model and tool call as a step row and an OpenTelemetry span; graph nodes record `agent.*` steps |
| `RunContext` | Query, budget tracker, AI gateway, tools, recorder, guardrails, phase callback, limitations list |
| Budget | Defaults: 12 steps, 15 searches, 40 LLM calls, 200k tokens, 300 s. Hitting a limit triggers early synthesis, not failure |
| Tool registry | One MCP-compatible list of tools (native or from allowlisted MCP servers), filtered by each architecture's `allowed_tools` ([app/tools/base.py](../app/tools/base.py)) |
| Evidence notes | Agents never put raw pages into prompts. Pages become short notes with a verbatim quote and a source id |
| Synthesizer | One function, same prompt, produces the `ResearchReport` model ([app/domain/report.py](../app/domain/report.py)) |
| Output guardrails | Schema check and citation validation run on every report, by the orchestrator |

## 3. A · ReAct single agent (`react`)

**Idea.** One model with tool calling. After each observation it decides the
next action. Planning is implicit: the first action is stored as plan version 1.

```mermaid
flowchart TB
    q[Query] --> d{LLM decides<br/>role: worker}
    d -- web_search --> s[Search, store sources]
    d -- read_source --> r[Fetch, extract notes]
    s --> d
    r --> d
    d -- finish --> syn[Synthesize<br/>role: synthesizer]
    d -- "budget spent" --> syn
```

**LangGraph nodes and edges**

```text
state: query, messages (add_messages), notes, sources, limitations, report

agent      model = chat_model("worker").bind_tools([web_search, read_source, finish])
           budget check; on first turn save plan v1 from the model's first action
           no tool call → append "use a tool or finish" and loop back to agent
tools      run each tool call through the ToolRegistry (allowlist enforced);
           a repeated search returns "already searched, try another angle" (repeat_action)
synthesize shared synthesizer → ResearchReport

START → agent
agent → tools        if the model called web_search or read_source
agent → synthesize   if it called finish, or the budget is spent (adds a limitation)
tools → agent
synthesize → END
```

| Aspect | Design |
|--------|--------|
| Tools allowed | `web_search`, `read_source`, `finish` |
| Model roles | `worker` for decisions, `notes`, `synthesizer` |
| Guardrails specific to A | Step cap, repeated-search detection, nudge on tool-less replies |
| Trace shape | A flat sequence of `agent.decide` steps, each followed by a tool step |

**Why include it.** It is the simplest agent that can adapt mid-research, and it
is the baseline the other two must beat on quality to justify their cost.

**Expected tradeoffs.** Lowest token use and simple to reason about. Slow on
broad questions because everything is sequential. Quality depends on how well
the model uses tools: it can stop too early or wander.

## 4. B · Planner + parallel workers (`plan_parallel`)

**Idea.** The orchestrator-worker pattern. A planner splits the query into 2–6
sub-questions with search intents. One worker per sub-question runs at the same
time (LangGraph `Send` branches, capped by `WORKER_FANOUT`). A synthesizer merges
their findings.

```mermaid
flowchart TB
    q[Query] --> p[Planner<br/>role: planner<br/>plan v1: N sub-questions]
    p --> w1[Worker 1<br/>search · read · sub-answer]
    p --> w2[Worker 2]
    p --> w3[Worker N]
    w1 & w2 & w3 --> gap{Coverage gap?}
    gap -- "yes, once" --> p2[Plan v2: extra sub-questions] --> wx[Extra workers] --> m
    gap -- no --> m[Merge + synthesize<br/>role: synthesizer]
```

**LangGraph nodes and edges**

```text
state: query, plan, findings (operator.add), notes, sources, limitations, report, gap_round

plan       chat_model("planner").with_structured_output(Plan)   # validated: 2–6 sub-questions
           save plan v1
worker     receives one sub-question via Send:
           search 1–2 queries → rank + dedupe → read top 4 → notes → sub-answer (role: worker)
           on error: append a limitation instead of a finding (the run continues)
gap_check  no findings at all → fail with all_workers_failed
           coverage gap and budget left and gap_round == 0 → save plan v2
synthesize shared synthesizer over the findings → ResearchReport

START → plan
plan → worker         one Send per sub-question (parallel branches, fan-in via the reducer)
worker → gap_check
gap_check → worker    one Send per extra sub-question in plan v2 (at most once)
gap_check → synthesize
synthesize → END
```

| Aspect | Design |
|--------|--------|
| Tools allowed | `web_search`, `read_source` (no `finish`; the plan decides) |
| Model roles | `planner`, `worker`, `notes`, `synthesizer` |
| Guardrails specific to B | Plan size validated (2–6), fan-out limit, partial failure tolerated |
| Trace shape | `agent.plan`, then N overlapping `agent.worker[i]` subtrees, then `agent.synthesize` |

**Why include it.** It is the common production pattern for deep research: wide
coverage and short wall-clock time through parallelism.

**Expected tradeoffs.** Fastest and broadest. Highest token use (each worker runs
its own mini pipeline). It cannot change direction inside a worker, so a poor
initial split limits the result; merged sections can overlap.

## 5. C · Draft-critique-revise (`critique`)

**Idea.** A generate-evaluate-refine loop over the whole report. Write a draft
early, let a critic return structured feedback (score, unsupported claims,
missing angles, follow-up queries), research exactly what the critic asked for,
and revise.

```mermaid
flowchart TB
    q[Query] --> o[Outline + first search round<br/>role: planner · plan v1]
    o --> d[Draft report<br/>role: synthesizer]
    d --> c{Critic<br/>role: critic · score 0–10}
    c -- "score ≥ 8 or nothing to fix" --> f[Final report]
    c -- "below threshold" --> t["Targeted searches<br/>plan v(n+1)"]
    t --> rv[Revise draft<br/>role: synthesizer]
    rv --> c
```

**LangGraph nodes and edges**

```text
state: query, outline, draft, critique, round, notes, sources, limitations, report

outline    chat_model("planner").with_structured_output(Outline); save plan v1
research   search and read the pending queries concurrently (asyncio.gather inside the node)
draft      shared synthesizer → first draft
critique   chat_model("critic").with_structured_output(Critique), temperature 0
           below threshold → save plan v(round+1) with reason "critic score X/10"
revise     rewrite the draft using the critique and the new notes (role: synthesizer)

START → outline → research → draft → critique
critique → research   if score < THRESHOLD (8), follow-up queries exist, round < MAX_REVISIONS (3)
                      and budget is left
critique → END        otherwise (the latest draft becomes the report)
research → revise     on revision rounds (round > 0)
revise → critique
```

| Aspect | Design |
|--------|--------|
| Tools allowed | `web_search`, `read_source` |
| Model roles | `planner`, `critic`, `notes`, `synthesizer` |
| Guardrails specific to C | Max revision rounds, critic output schema, budget check before each round |
| Trace shape | `agent.plan`, `agent.synthesize`, then repeated `agent.critique` → searches → `agent.revise` rounds |

**Why include it.** It targets the weakness of the other two: unsupported claims.
The critic's follow-up queries make every extra search traceable to a specific gap.

**Expected tradeoffs.** Best grounding and fewest unsupported claims. Slowest and
most LLM calls (draft, critique and revision each round). Risk of hedged,
over-qualified prose; the critic can also be too easily satisfied, which is why
the threshold is configurable.

## 6. LangGraph implementation (as built)

Code: [app/agents/react.py](../app/agents/react.py),
[plan_parallel.py](../app/agents/plan_parallel.py),
[critique.py](../app/agents/critique.py); shared pieces in
[common.py](../app/agents/common.py). `GET /research/architectures` returns each
graph as Mermaid generated from the code, and a unit test asserts every node and
edge below, so this section cannot drift from the code.

All three graphs share one typed state (`ResearchState`); each uses the fields it
needs. Evidence notes and sources live in the run's tools (`RunTools`), not in the
graph state, so every architecture sees the same numbered sources.

| | A · `react` | B · `plan_parallel` | C · `critique` |
|---|---|---|---|
| State it uses | `messages` (`add_messages`), `turns`, `nudges`, `searched`, `finished` | `plan`, `findings` (`operator.add`), `pending`, `gap_round` | `outline`, `queries`, `draft`, `critique`, `rounds`, `done` |
| Nodes | `agent`, `tools`, `synthesize` | `plan`, `worker`, `gap_check`, `synthesize` | `outline`, `research`, `draft`, `critique`, `revise`, `finalize` |
| Edges | `agent→tools` (tool call), `agent→agent` (no tool, nudged), `agent→synthesize` (finish, step cap, budget); `tools→agent` | `plan→worker` once per sub-question via `Send`; `worker→gap_check`; `gap_check→worker` via `Send` (one extra round) or `→synthesize` | `outline→research→draft→critique`; `critique→research` (gaps remain) or `→finalize`; `research→revise` once a draft exists; `revise→critique` |
| Concurrency | none | `Send` branches in parallel, capped by `WORKER_FANOUT` (`max_concurrency`) | follow-up queries of one round in parallel |
| Model roles | `worker` decides; `notes`; `synthesizer` | `planner`, `worker`, `notes`, `synthesizer` | `planner`, `critic`, `notes`, `synthesizer` |
| Specific guardrails | step cap, `repeat_action`, `tool_allowlist`, nudge limit, `finish_without_evidence`, prompt compaction | plan size 2–5, partial failure tolerated, `all_workers_failed` only if every worker broke | revision limit, threshold, every stop reason recorded |

```mermaid
flowchart LR
    subgraph A [A · react]
        a0([START]) --> a1[agent] -- tool call --> a2[tools] --> a1
        a1 -- no tool --> a1
        a1 -- finish / cap / budget --> a3[synthesize] --> a4([END])
    end
    subgraph B [B · plan_parallel]
        b0([START]) --> b1[plan] -- "Send × N" --> b2[worker] --> b3{gap_check}
        b3 -- "Send × M, once" --> b2
        b3 -- covered --> b4[synthesize] --> b5([END])
    end
    subgraph C [C · critique]
        c0([START]) --> c1[outline] --> c2[research] --> c3[draft] --> c4{critique}
        c4 -- "gaps" --> c5[research] --> c6[revise] --> c4
        c4 -- "score ≥ 8, no gaps, round limit or budget" --> c7[finalize] --> c8([END])
    end
```

**Shared behaviour**

- **Gathering** (`gather_for`): search, then read new results until two sources
  gave evidence; pages that fail (404, login walls, too little text) do not count.
- **Synthesis** (`synthesize`): one prompt for every architecture; evidence first,
  every paragraph cites `[n]`; runs under the budget's *grace* so a run that used
  its budget while gathering still ends with a report (the deadline is never waived).
- **Citations** (orchestrator, output stage): markers pointing at sources the run
  never retrieved are removed and counted; the citation list is rebuilt from what
  remains; cited sources are marked in the database.
- **Budgets:** model calls check only model-call, token and deadline limits;
  searches check only search and deadline limits, and reserve their slot before
  running so parallel workers cannot overshoot. A spent budget ends gathering and
  moves to synthesis, with a limitation in the report.
- **Schemas** the model fills reject unknown fields, so an answer that echoes the
  schema triggers the repair retry instead of parsing as empty.

## 7. Expected comparison, and what was measured

| | A · ReAct | B · Plan + parallel | C · Critique |
|---|---|---|---|
| Wall-clock time | Medium | Lowest | Highest |
| LLM calls / tokens | Lowest | High | Highest |
| Source coverage | Variable | Highest | Medium-high |
| Grounding | Variable | Good per section | Highest |
| Main failure mode | Loops or stops early | Poor initial decomposition | Over-hedging, cost |
| Best suited to | Narrow factual questions | Broad survey questions | Contested or high-stakes questions |

**Measured so far** (real providers; details and the benchmark table in
[EVALUATION.md](EVALUATION.md)):

| | A · ReAct | B · Plan + parallel | C · Critique |
|---|---|---|---|
| Comparison on "heat pumps in cold climates" | 51.3, lost to C in both orders | failed (economy-route bug, fixed) | **90.0, winner**, rubric 9.4 vs 7.7 |
| Time / tokens / model calls | 135 s / 17.5k / 11 | — | 175 s / 17.7k / 10 |
| Sources cited · grounding (sampled claims) | 2 · 3 supported, 3 partial | 16 in its Phase 7 run | 4 · 5 supported, 1 partial, 2 unsupported |

The predictions held where measured: C's critique loop produced the deepest report
for about the same tokens as A, B is the broadest and the most expensive. One
surprise: C's richer report also had the most unsupported claims, which only
the grounding check caught.

## 8. How the comparison is judged

Summary of [ADR 005](adr/005-evaluation-method.md); full method in `EVALUATION.md`
(Phase 9).

- **Deterministic metrics:** distinct sources and domains cited, citation
  validity, uncited paragraphs, claim grounding rate on a seeded sample, latency,
  LLM calls, tokens, estimated cost.
- **LLM judge:** rubric (comprehensiveness, depth, grounding, relevance, clarity),
  pairwise, both orders, architecture names hidden, judge from a different model
  family, temperature 0.
- **Stored:** per-run metrics, judge scores, rationale, judge model and prompt
  version, rank and winner.

## 9. Measured results

_Filled in after the Phase 9 benchmark. Only numbers from real runs go here._
