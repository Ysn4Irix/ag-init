---
name: ticket-decomposition
description: Break large specifications or epics into small, ordered, verifiable implementation tasks with clear acceptance criteria.
---

# Ticket Decomposition

Use this skill on demand when turning a broad spec, brief, or epic into concrete engineering tickets.

## Steps
1. Extract explicit goals, constraints, non-goals, and acceptance criteria from the spec.
2. Inspect affected files and existing interfaces to ground task boundaries in the real repository.
3. Split work into vertical, independently verifiable slices (schema/core, service/API, UI/CLI, tests, docs) ordered by dependency.
4. For each task specify: title, scope/files, dependencies, acceptance checks, and rollback/data-safety risk.
5. Flag unresolved product decisions and external blockers explicitly rather than guessing.
6. Record the resulting plan in `docs/plans/<task-slug>.md`.
