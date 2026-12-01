# Clarifying questions

Questions sent to the hiring contact on Day 1. Work continued on the defaults in
[ASSUMPTIONS.md](ASSUMPTIONS.md) while waiting, as the brief asks.

- **Sent:** _(date, fill in after sending)_
- **To:** _(recruiter / hiring contact)_

## Email

```text
Subject: Deep Research assessment – a few clarifying questions

Hi [name],

Thanks for the assessment. I've started building and am working on the
defaults below. If any of them are wrong, a one-line reply is enough.

1. Running it: will reviewers use their own API keys? My default is to
   support both: real providers, and an offline "fake" mode that needs no keys.
2. Durability: should in-flight runs survive a server restart? My default
   is yes, using a Postgres-backed job queue rather than in-process tasks.
3. Budget: is there a target time or cost per run? My default is about
   2–5 minutes and at most 40 LLM calls, configurable per request.
4. Compare: should /compare run architectures in parallel or one after
   another? My default is parallel, with per-provider rate limiting.
5. Updates: is polling enough, or do you want push (webhook/SSE)?
   My default is polling.
6. Report format: Markdown, JSON, or both? My default is structured JSON,
   with Markdown rendered from it.
7. Auth: is authentication in scope? My default is an optional API-key
   check at the gateway layer, off by default.
8. Safety: are there content rules for queries (topics to refuse)? My
   default is input and output guardrails for hygiene, prompt injection and
   citation validity, with no topic-based refusals.

I'll record the answers, and any change they cause, in docs/ASSUMPTIONS.md.

Best regards,
[your name]
```

## Answers

Fill in any answers received. Where a question has no answer by submission, the
assumption recorded for it in [ASSUMPTIONS.md](ASSUMPTIONS.md) stands, and the design
note there says how cheaply it could be changed.

| Q | Answer | Received | Change made |
|---|--------|----------|-------------|
| Q1 | _pending_ | | |
| Q2 | _pending_ | | |
| Q3 | _pending_ | | |
| Q4 | _pending_ | | |
| Q5 | _pending_ | | |
| Q6 | _pending_ | | |
| Q7 | _pending_ | | |
| Q8 | _pending_ | | |
