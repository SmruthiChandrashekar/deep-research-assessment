# ADR 010: Store enums as strings with CHECK constraints

- **Status:** Accepted
- **Requirements:** R3, N7

## Context
Run status, run phase, step type, job status and other fields have fixed sets of
values, defined once as Python `StrEnum`s in `app/domain/`. The database must
reject anything else. These sets will grow while the project is built: Phase 4
already added `running` to step status when the recorder started inserting steps
at their start.

## Options
1. **Native PostgreSQL enum types.** Compact and self-describing. But adding a value
   needs `ALTER TYPE … ADD VALUE`, which cannot be used in the same transaction that
   then uses the value, and removing or renaming values is awkward. Autogenerate
   also leaves enum types behind on downgrade unless handled by hand.
2. **Plain strings, validated only in Python.** Easy to change, but the database
   accepts any value written by a bug or by hand.
3. **`VARCHAR` plus a named `CHECK` constraint** (SQLAlchemy
   `Enum(native_enum=False, create_constraint=True)`).

## Decision
Option 3. Every enum column is a `VARCHAR` sized to the longest value, with a
`CHECK (col IN (...))` constraint named by the metadata naming convention, for
example `ck_research_runs_run_status`. Values are written by `.value`, so the
database stores `done`, not `DONE`.

## Consequences
- Changing a set is an ordinary migration: drop the named constraint and create
  it again with the new list, inside one transaction.
- The database still rejects unknown values (covered by an integration test).
- Slightly larger rows than native enums; irrelevant at this scale.
