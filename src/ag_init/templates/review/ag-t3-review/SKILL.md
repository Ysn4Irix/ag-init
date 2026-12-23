---
name: ag-t3-review
description: Coordinate an independent Codex review for the current checkout in T3 Code mode using ag-init's review engine.
---

# T3 Code Independent Review Workflow (`ag-t3-review`)

Use this skill only for implementation tasks when `review.enabled: true` and `review.mode: t3code`.
Do not invoke it for pure questions, planning turns, or status checks.

## Roles
- **Parent (implementer, e.g. Antigravity):** finishes a coherent change, runs approved project checks, prepares the review request, delegates once via T3's in-thread `delegate_task` tool, verifies returned findings, fixes confirmed issues, and checks `ag-init review status --json` before claiming completion.
- **Reviewer (Codex):** independently inspects the exact same checkout (including staged, unstaged, and untracked changes), never edits implementation files, and **never delegates another review**.

## Step-by-Step Procedure
1. Run the project's approved test/lint/build commands first.
2. Prepare the pending review request locally:
   ```sh
   ag-init review prepare --task "<concise task scope>" --tests-passed --json
   ```
   (Use `--tests-failed` if required checks failed; add `--checks-cmd "<cmd>"` to record exact commands.)
3. Check the read-only enforcement constraint reported by `prepare`:
   - T3 `delegate_task` narrow `runtimeMode` values pause for approval; they do **not** guarantee read-only enforcement.
   - If `review.read_only: true` and the host cannot enforce read-only:
     - If `review.fallback: native` is configured, run `ag-init review` (which claims the prepared request and invokes `codex exec -s read-only` once).
     - If `review.fallback: disabled`, stop and report `BLOCKED` — do **not** silently switch providers, models, or permissions.
4. When invoking T3's in-thread `delegate_task`:
   - Pass the exact `review_id`, `repo_root`, `worktree_id`, `base_ref`, `fingerprint`, and prior findings from `.ag-review/<review-id>/request.json`.
   - Select provider `codex`, the configured `model`, and `reasoningEffort` option from `config.yaml`.
   - Instruct the reviewer to follow `CODEX_REVIEW.md` and return strict JSON matching `verdict_schema.json`.
   - Review the **same checkout** (`isolation: "shared"`). Do not use a fresh worktree from `HEAD` alone because it misses uncommitted edits.
   - Never ask the reviewer to delegate another review.
5. Save the reviewer's raw JSON response to a local file under `.ag-review/<review-id>/raw-result.json` and validate/record it:
   ```sh
   ag-init review record .ag-review/<review-id>/raw-result.json --json
   ```
6. Handle the derived verdict:
   - `APPROVED`: confirm `ag-init review status --json` exits `0`.
   - `CHANGES_REQUESTED`: verify every finding, inspect any proposed tests before adding them, fix confirmed in-scope problems, re-run checks, and request a fresh review (up to `review.max_fix_rounds`, default 3 fix rounds after the initial review).
   - `BLOCKED` or `UNREVIEWED`: report the exact blocker, missing prerequisite, or unverified source limitation. Never accept an implementer-authored summary as independent approval.

## Failure Handling
- Do not retry via another provider path if the first request may still be running.
- On cancellation, timeout, or human-input request, run `ag-init review cancel` or report the state explicitly.
- Never copy responses manually between threads or inject raw model output into shell commands.
