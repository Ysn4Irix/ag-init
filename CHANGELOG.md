# Changelog

All notable changes to `ag-init` are documented in this file.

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
