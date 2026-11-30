# ADR 001: Postgres-backed job queue with a separate worker

- **Status:** Accepted
- **Requirements:** R8, N7, N9

## Context
A research run takes minutes and makes dozens of network calls. The brief
requires the submit call to return quickly while research runs in the background,
and accepts "FastAPI BackgroundTasks, a task queue, or any worker pattern".

## Options
1. **FastAPI `BackgroundTasks`.** No extra code. But the work runs inside the API
   process: a restart or deploy loses in-flight runs, long work competes with
   request handling, and workers cannot be scaled separately from the API.
2. **Celery or RQ with Redis.** Durable and mature. Adds a broker to run, configure
   and explain, plus a second persistence layer for job state.
3. **A `jobs` table claimed with `SELECT … FOR UPDATE SKIP LOCKED`.** Durable,
   transactional with the run rows, safe across many workers, and uses only the
   Postgres we already need.

## Decision
Option 3. The API inserts the query, the run and the job in **one transaction**,
so a run never exists without its job. Workers claim jobs with `SKIP LOCKED`,
send a heartbeat every 10 s, and retry failed jobs with exponential backoff up to
`max_attempts`. A reaper requeues jobs whose heartbeat is older than 60 s.

The queue sits behind a small interface (`enqueue`, `claim`, `complete`, `fail`),
so replacing it with Redis Streams or SQS changes one module.

## Consequences
- Runs survive API and worker restarts; workers scale with `--scale worker=N`.
- Polling adds up to ~1.5 s pickup delay. `LISTEN/NOTIFY` can remove it later.
- We own crash recovery (heartbeat + reaper) and must test it.
- At very high throughput Postgres becomes the bottleneck; that is the point to
  move to a broker ([ARCHITECTURE.md §14](../ARCHITECTURE.md#14-scaling-path)).
