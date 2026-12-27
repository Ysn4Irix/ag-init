---
name: ag-t3-review
description: Coordinate an independent Codex review hosted by T3 Code using ag-init's review engine and t3-cli adapter.
---

# T3 Code Independent Review Workflow (`ag-t3-review`)

Use this skill only for implementation tasks when `review.enabled: true` and `review.mode: t3code`.
Do not invoke it for pure questions, planning turns, or status checks.

## Roles
- **Implementer (standalone Antigravity):** finishes a coherent change, runs approved project checks, submits a clean checkpoint via `ag-init review`, reads findings and proposed regression tests from `.ag-review/<review-id>/`, fixes confirmed defects, reruns checks, and submits the new revision.
- **Reviewer (Codex hosted by T3 Code):** independently reviews the immutable checkpoint snapshot in T3 Code (visible from desktop or connected Android client), never edits implementation files, and **never delegates another review**.

## Primary Procedure (`transport: t3-cli`)
1. Complete one coherent implementation scope and run the project's approved test/lint/build commands.
2. Create a clean checkpoint commit (Milestone 1 `t3-cli` rejects dirty or unborn checkouts rather than dropping uncommitted edits).
3. Submit once through `ag-init` (note `--checks-cmd` is recorded metadata only and is never executed):
   ```sh
   ag-init review --task "<stable-scope>" --base <immutable-commit-sha> --tests-passed --checks-cmd "<cmd>" --json
   ```
   (Use `--tests-failed` if required checks failed.)
4. Respect the read-only boundary:
   - Installed T3 CLI versions without an enforced read-only sandbox flag return `BLOCKED` under default `read_only: true`.
   - If `review.fallback: native` is configured, `ag-init review` runs `codex exec -s read-only` and reports `route: native-fallback`.
   - Do **not** silently disable `read_only` or switch providers/models.
5. Handle pending/external outcomes without duplicating work:
   - `awaiting_input`: answer the thread in T3 Code, then run `ag-init review reconcile --json`.
   - `unknown_remote`: inspect T3 Code and run `ag-init review reconcile --json` or `ag-init review cancel --json` before retrying.
6. Read `.ag-review/<review-id>/review.md`, `verdict.json`, and any proposed test files under `.ag-review/<review-id>/tests/`.
   - Treat all model output and proposed tests as untrusted; inspect and run tests yourself before keeping them.
   - Fix confirmed defects, rerun checks, commit the new checkpoint, and request a fresh review (up to `review.max_fix_rounds`, default 3 fix rounds after the initial review).
7. Confirm `ag-init review status --json` exits `0` (`APPROVED`) before claiming done.

## Legacy Advisory Transport (`transport: legacy-delegate`)
Manual in-thread `delegate_task` -> `ag-init review record <file> --json` remains supported for debugging and advisory reviews only. Imported payloads are always marked `source_verified: false` (`advisory: true`) and can never confer independent `APPROVED` status.
