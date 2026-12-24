# T3 Code Integration & Verified Review Engine

`ag-init` keeps **T3 Code compatibility** (`--t3code`), **skill profile selection** (`--profile`), and **automatic review enablement** (`ag-init review enable`) completely independent.

## Quick Start

```sh
# T3 Code project actions only (no automatic review hook, skill, or model call)
ag-init --runtime antigravity,codex --t3code

# Opt in to reviews (T3 Code mode or native Antigravity/Codex mode)
ag-init review enable --mode t3code
ag-init review enable --mode native

# Inspect status, history, or gate CI (exit 0 ONLY on fresh verified APPROVED)
ag-init review status --json
ag-init review history
ag-init review ci --json

# Disable reviews (keeps instructions, skills, and unrelated t3.json/hook entries intact)
ag-init review disable
```

## Native vs T3 Code Mode

| Aspect | Native mode (`--mode native`) | T3 Code mode (`--mode t3code`) |
|---|---|---|
| Trigger | Antigravity workspace `Stop` hook in `.agents/hooks.json` (`ag-init-review`, separate from `ag-init-guard`) | Managed `AGENTS.md` block + `.agents/skills/ag-t3-review/SKILL.md` |
| Reviewer execution | Local `codex exec -s read-only --ephemeral --output-schema` | In-thread T3 `delegate_task` on the shared checkout (`isolation: "shared"`) |
| Read-only enforcement | Enforced by Codex sandbox (`-s read-only`) | Host `delegate_task` narrow `runtimeMode` pauses for approval rather than enforcing read-only; blocks when `read_only: true` and `fallback: disabled` |
| Terminal fallback | Direct `ag-init review` | Explicit opt-in `review.fallback: native` only (never silent) |
| Offline without T3 | Full support | Local `prepare`, `record`, `status`, `history`, `doctor` work offline |

## Read-Only & Verification Rules

- **Derived verdicts:** `APPROVED` requires a fresh matching `repo_root`, `worktree_id`, `fingerprint`, exact `model_observed == model_requested`, `source_verified: true`, `read_only_enforced: true` (when `read_only: true`), zero unresolved blocking findings, and passing test evidence (when `require_passing_tests: true`).
- **Advisory results:** Unverified results (including any JSON imported via `ag-init review record`) are labeled `advisory: true` and derive `UNREVIEWED`. Only an actual trusted execution adapter can verify provenance.
- **Codex CLI version:** Native mode invokes `codex exec -m ... --effort ... -s read-only --ephemeral --output-schema`. Tested against `codex-cli 0.180.0` (`0.179.0` rejects `--effort`). Host tool versions noted during compatibility work: `agy 1.6.3`, `codex-cli 0.180.0`, `t3 v0.1.17`.
- **Static vs live status:** `ag-init doctor --json` and `ag-init compatibility verify --json` report both `static_status` and `live_status: "not_run"`. Static checks validate generated files and wiring offline; live `agy`, `codex`, and `t3` execution stays separate and opt-in.
- **Budget & safety:** At most `1 + max_fix_rounds` rounds (default 4) per task, per-worktree locking in `.ag-review/locks/`, atomic state updates, secret redaction (including `state.json`), traversal/symlink rejection on `proposed_tests`, and fixed Stop-hook continuation reasons (respecting `auto_fix: false` and never injecting raw model output).
- **Root `t3.json`:** Uses `https://t3.codes/schema/t3.json`. Adds `Doctor` when `--t3code` is enabled, plus `Review status` and `Review history` when reviews are enabled. Preserves all user scripts and flags slug collisions as conflicts instead of overwriting.
- **Instruction-driven triggers:** In T3 mode, an agent can skip an instruction-driven trigger; use `ag-init review ci --json` as an optional enforceable CI gate (no mandatory Git hook is installed).

## Provider Usage & Context Sent

When a review actually executes (`codex exec` or T3 `delegate_task`), the reviewer receives the request metadata (task scope, base/head refs, fingerprint, prior open findings, check commands/outcomes) and inspects the current workspace checkout. Secrets matching common token/key patterns are redacted before writing `.ag-review/` artifacts.

## Troubleshooting

- **Missing skills:** Run `ag-init doctor --json` and confirm `.agents/skills/ag-t3-review/SKILL.md` exists (present only when `review.enabled: true` and `review.mode: t3code`).
- **Unavailable model or CLI:** Native mode reports `missing_codex_cli` as `info` in `doctor` without failing offline projects. Never switch models silently; update `review.model` explicitly if needed.
- **Multiple worktrees:** Every review binds to `worktree_id` (canonical path + git dir). Reviewing a clean sibling worktree fails identity validation against the pending dirty checkout.
- **Interrupted or pending review:** Do not retry on another provider while a first request may still be running. Run `ag-init review cancel` to clear a cancelled run cleanly before starting a fresh request.
- **Disabled hooks or leftover trigger:** Run `ag-init doctor --json` to detect `duplicate_review_trigger`, `missing_native_review_hook`, or `stale_review_trigger`, then run `ag-init update` to reconcile to at most one active trigger.
