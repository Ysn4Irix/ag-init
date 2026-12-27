# T3 Code Integration & Verified Review Engine

`ag-init` keeps **T3 Code compatibility** (`--t3code`), **skill profile selection** (`--profile`), and **automatic review enablement** (`ag-init review enable`) completely independent.

## Quick Start

```sh
# T3 Code project actions only (no automatic review hook, skill, or model call)
ag-init --runtime antigravity,codex --t3code

# Opt in to T3 Code host CLI reviews (`t3-cli` transport)
ag-init review enable --mode t3code --transport t3-cli --provider-instance <id>

# Or opt in to native Antigravity/Codex mode (`codex exec -s read-only`)
ag-init review enable --mode native

# Run, reconcile, inspect status/history, or gate CI (exit 0 ONLY on fresh verified APPROVED)
ag-init review --task "short scope" --base <commit-sha> --tests-passed --json
ag-init review reconcile --json
ag-init review status --json
ag-init review history
ag-init review ci --json

# Disable reviews (keeps instructions, skills, and unrelated t3.json/hook entries intact)
ag-init review disable
```

## Native vs T3 Code Mode

| Aspect | Native mode (`--mode native`) | T3 Code CLI (`--mode t3code --transport t3-cli`) | Legacy T3 delegate (`transport: legacy-delegate`) |
|---|---|---|---|
| Trigger | Antigravity workspace `Stop` hook in `.agents/hooks.json` (`ag-init-review`) | Explicit `ag-init review` command calling `t3 thread start` | Manual in-thread `delegate_task` + `ag-init review record` |
| Reviewer execution | Local `codex exec -s read-only --ephemeral --output-schema` | T3 host CLI (`t3 thread start --provider ... --model ... --option reasoningEffort=... --output-schema ... --json <project> -`) with prompt on stdin | Shared checkout (`isolation: "shared"`) |
| Read-only enforcement | Enforced by Codex sandbox (`-s read-only`) | Fail-closed: `t3 v0.1.17` exposes no `--read-only`/`--sandbox` flag, so `read_only: true` returns `BLOCKED` unless `fallback: native` or explicit `--allow-writable` | Advisory only; never confers independent `APPROVED` |
| Source scope | Clean or dirty checkout | Milestone 1: clean committed checkpoint SHA only (rejects dirty/unborn repos) | Local snapshot |
| Reconciliation | Local synchronous subprocess | `ag-init review reconcile --json` (read-only `t3 thread show` / `configure`) | Manual `ag-init review cancel` |
| Offline without T3 | Full support | Local `prepare`, `status`, `history`, `doctor` work offline | Local `prepare`, `record`, `status`, `history`, `doctor` work offline |

## T3 CLI Configuration & Environment

- **`review.transport`:** Defaults to `legacy-delegate` so upgrading existing `t3code: true` projects never unexpectedly triggers paid `t3-cli` calls. Passing `--provider-instance <id>` to `ag-init review enable --mode t3code` selects `t3-cli` automatically unless `--transport` is specified.
- **`review.t3_provider_instance`:** Required provider instance ID for `t3-cli` dispatch.
- **`review.timeout_seconds`:** Bounded timeout (`10..3600`, default `300`). Excluded from the effective review policy hash so tuning timeout does not invalidate approvals.
- **Machine-local env vars (never written to `.ag-init/config.yaml`):**
  - `AG_INIT_T3_BIN`: override path to `t3` executable.
  - `AG_INIT_T3_BASE_DIR`: optional T3 data directory passed as `--base-dir`.
  - `AG_INIT_CODEX_BIN`: override path to `codex` executable.
- **Windows `.cmd`/`.bat` safety:** Arguments passed through Windows batch shims are validated against control characters and `cmd.exe` metacharacters (`&|<>^%!"` and newlines). Review prompts are sent over stdin (`-`), never argv.

## Read-Only & Verification Rules

- **Derived verdicts:** `APPROVED` requires a fresh matching `repo_root`, `worktree_id`, `fingerprint`, exact `model_observed == model_requested`, exact host `provider_observed == t3_provider_instance` (and matching `reasoning_effort` when echoed), unchanged source checkout, `source_verified: true`, `read_only_enforced: true` (when `read_only: true`), zero unresolved blocking findings, and passing test evidence (when `require_passing_tests: true`).
- **Host provenance:** Both `run_t3_codex_review()` and `run_native_codex_review()` overwrite `source_verified`, `read_only_enforced`, `model_observed`, and `reviewer_thread_id` strictly from host/CLI envelopes (never trusting model-emitted booleans) and persist redacted `transport_evidence.json` alongside `verdict.json` and `review.md`. Native mode requires both `model:` and `sandbox:` headers from `codex exec`.
- **Advisory results:** Unverified results (including any JSON imported via `ag-init review record`) are labeled `advisory: true` and derive `UNREVIEWED`. Manual `record` is also blocked while an external review is actively dispatched (`dispatched`, `awaiting_input`, or `unknown_remote`).
- **State machine:** Active external requests transition atomically (`prepared` → `dispatched` → `awaiting_input` / `unknown_remote` / `cancelled_local` / terminal verdict). TTL expiry never clears an active external request (expired `dispatched` becomes `unknown_remote`). Because `t3 v0.1.17` exposes no `thread stop/cancel/abort` subcommand, `ag-init review cancel` records `cancellation_state: "cancelled_local"` with `remote_stop_confirmed: false` and **blocks new dispatch** until `ag-init review reconcile` confirms termination or you explicitly pass `ag-init review cancel --confirm-remote-stopped`. Ambiguous non-zero start failures without a thread ID also preserve the reservation as `unknown_remote`.
- **Host provenance caveat:** Native `codex exec` banner verification parses only a leading `OpenAI Codex` session banner on `stderr` containing session metadata (`workdir`/`provider`/`session id`) plus non-conflicting `model:` and `sandbox:` entries, and verifies canonical `workdir` matches the requested project directory (bare `model:`/`sandbox:` lines, `stdout`, and post-separator text are rejected); it is best-effort rather than cryptographically signed. T3 `t3-cli` collects and cross-checks all top-level and nested host envelope fields (`start`, `show`, `configure`), rejects contradictory status aliases within the same envelope, requires an observed matching `thread_id`, terminal `completed` status, and a verified distinct clean reviewer worktree, consumes each dispatch claim token exactly once (charging consumed attempts per task against `1 + max_fix_rounds`), and releases verified terminal `cancelled_local` completions without accepting their verdict. Pre-v2 stored approvals (`provenance_version < 2`) are downgraded conservatively to `UNREVIEWED` and are not skipped by `skip_unchanged_code`.
- **CLI metadata safety:** `--checks-cmd` is recorded as metadata only and is never executed.
- **Codex CLI version:** Native mode invokes `codex exec -m ... --effort ... -s read-only --ephemeral --output-schema`. Tested against `codex-cli 0.180.0` (`0.179.0` rejects `--effort`). Host tool versions noted during compatibility work: `agy 1.6.3`, `codex-cli 0.180.0`, `t3 v0.1.17`.
- **Static vs live status:** `ag-init doctor --json` and `ag-init compatibility verify --json` report both `static_status` and `live_status: "not_run"`. Static checks validate generated files and wiring offline; live `agy`, `codex`, and `t3` execution stays separate and opt-in. Note: live `t3-cli` JSON output keys from `t3 v0.1.17` have not been live-probed (no paid/live model call is executed automatically).
- **Budget & safety:** At most `1 + max_fix_rounds` rounds (default 4) per task, per-worktree locking in `.ag-review/locks/`, atomic state updates, secret redaction (including `state.json`), traversal/symlink rejection on `proposed_tests`, and fixed Stop-hook continuation reasons (respecting `auto_fix: false` and never injecting raw model output).
- **Root `t3.json`:** Uses `https://t3.codes/schema/t3.json`. Adds `Doctor` when `--t3code` is enabled, plus `Review status` and `Review history` when reviews are enabled. Preserves all user scripts and flags slug collisions as conflicts instead of overwriting.

## Provider Usage & Context Sent

When a review actually executes (`t3 thread start` or `codex exec`), the reviewer receives the request metadata (task scope, pinned base SHA / head ref, fingerprint, acceptance criteria, prior open findings, check commands/outcomes) and inspects the checkpoint checkout. Secrets matching common token/key patterns are redacted before writing `.ag-review/` artifacts.

## Troubleshooting

- **Missing binary or flags:** `ag-init doctor --json` reports `t3_binary_missing`, `t3_flags_unsupported`, `t3_provider_instance_missing`, `t3_read_only_unverified`, `t3_transport_legacy`, and `t3_pending_uncertain` offline.
- **Dirty checkout under `t3-cli`:** Milestone 1 requires a clean committed checkpoint SHA. Commit changes before invoking `ag-init review`, or use `review.mode: native` for dirty checkouts.
- **Uncertain or awaiting-input thread:** Never launch a second thread while the first may still run. Answer in T3 Code and run `ag-init review reconcile --json`, or run `ag-init review cancel` and confirm the remote thread is stopped in T3 Code.
- **Disabled hooks or leftover trigger:** Run `ag-init doctor --json` to detect `duplicate_review_trigger`, `missing_native_review_hook`, or `stale_review_trigger`, then run `ag-init update` to reconcile to at most one active trigger.
