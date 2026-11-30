# ADR 007: API gateway duties as in-process middleware

- **Status:** Accepted
- **Requirements:** N1

## Context
Production APIs usually sit behind a gateway that handles identity, rate limiting,
request IDs, size limits and consistent errors. The assessment runs locally via
curl or Postman, and reviewers should start it with one command.

## Options
1. **A separate gateway container** (Kong, Envoy, Traefik). Realistic, but adds a
   service, configuration in another language, and little to the grade.
2. **No gateway concerns.** Simplest, but leaves abuse, tracing and error
   consistency unaddressed.
3. **Gateway duties as FastAPI middleware** in a dedicated `app/gateway/` package.

## Decision
Option 3. Middleware order, outermost first: request ID, body-size limit (16 KB),
optional API-key auth (`API_KEYS`), per-client token-bucket rate limiting (stricter
for `POST`), idempotency keys on `POST`, and RFC 7807 error mapping
([ARCHITECTURE.md §4](../ARCHITECTURE.md#4-api-gateway-layer)).

## Consequences
- One process to run, and the gateway behaviour is unit-testable in Python.
- Rate-limit state is per API process; behind several API replicas it must move to
  Redis or to a managed gateway.
- Moving to Kong or Envoy later means deleting middleware, not changing routes,
  because the routes never depend on it.
