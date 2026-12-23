# Changelog

All notable changes to `ag-init` are documented in this file.

## 0.7.2 - 2026-12-23

### Fixed
- Enforced review provenance trust boundary: imported local files via `ag-init review record` are always advisory (`source_verified: false`), and blocked routes never store or accept a pending request (R1).
- Keyed check results by `task_key:fingerprint` so `--tests-failed` revokes approval and `--tests-passed` recovers missing checks; bound derived verdicts to branch and effective policy; reconciled `followup_table` and prior blocking findings (R2).
- Validated explicit Git base refs and full verdict schema before writing artifacts; bound `round_number`, `base_ref`, `reviewed_revision`, `source_mode`, and `model_requested` against the pending request; rendered Markdown before persisting completed rounds (R3).
- Separated `prepared` and `dispatched` states so `ag-init review` claims existing prepared requests for single-shot fallback dispatch and releases pre-launch failures for immediate retry (R4).
- Updated native Antigravity Stop hook launcher to `ag-init review hook`, skipped clean checkouts with no baseline delta, honored `auto_fix: false`, and scoped findings and no-progress counters per task (R5).
- Rejected non-boolean YAML values like `"false"`, enforced opt-in before creating `.ag-review/`, and redacted `active_task` in `state.json` (R6).
- Removed the `scripts` key from `t3.json` when removing the last managed action (R7).
- Mocked `_prepare_windows_self_removal` in `tests/test_installer.py::test_uninstall_ag_init_execution_mocked` so Windows full test runs no longer move `.venv\Scripts\python.exe` or `ag-init.exe` into `%TEMP%`.

## 0.7.1 - 2026-12-23

### Changed
- Updated `README.md` with installation instructions, T3 Code and review engine documentation, personal defaults precedence, and the complete `0.7.x` command/option/exit-code reference.

## 0.7.0 - 2026-12-23

### Added
- Opt-in T3 Code project integration (`--t3code` / `--no-t3code`) with additive, collision-safe root `t3.json` action merges (`Doctor`, plus `Review status` and `Review history` when reviews are enabled).
- Shared offline-safe review engine (`src/ag_init/review.py`) supporting both `t3code` and `native` modes with Git dirty-checkout fingerprinting (including unborn HEAD, staged/unstaged/untracked/renames/deletions), per-worktree locking, atomic state, persistent `1 + max_fix_rounds` budgets, secret redaction, strict verdict validation, and code-derived status (`APPROVED`, `CHANGES_REQUESTED`, `BLOCKED`, `UNREVIEWED`).
- `ag-init review` CLI group (`review`, `enable`, `disable`, `prepare`, `record`, `status`, `history`, `cancel`, `ci`, `hook`).
- Native Antigravity workspace `Stop` hook integration (`.agents/hooks.json`, `ag-init.review_hook`) calling read-only ephemeral `codex exec` with bounded timeouts and fixed continuation reasons.
- Reusable personal defaults file support (`defaults.yaml` under `AG_INIT_CONFIG_DIR` / `%APPDATA%/ag-init` / `~/.config/ag-init`) with strict precedence (`CLI > project config > personal defaults > legacy > defaults`).
- Packaged review templates (`CODEX_REVIEW.md`, `verdict_schema.json`, `ag-t3-review/SKILL.md`), documentation ([docs/t3code-and-review.md](docs/t3code-and-review.md)), offline acceptance tests, and opt-in live integration tests.
- Doctor checks for `t3.json` validity, `duplicate_review_trigger`, `missing_native_review_hook`, `stale_review_trigger`, `t3_read_only_unverified`, and `missing_codex_cli` (never failing healthy offline projects for missing optional runtimes).
