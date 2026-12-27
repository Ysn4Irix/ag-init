# Changelog

All notable changes to `ag-init` are documented in this file.

## 0.10.3 - 2026-12-27

### Fixed
- **T3 CLI status aliases, conditional release, and terminal cancelled reconciliation (P1, P4, P6):**
  - Collected all `status`/`state`/`runStatus`/`run_status` aliases (top-level and nested `thread`) per envelope so contradictory status aliases inside one envelope fail closed while preserving `start` → `show` progression.
  - Added a non-mutating claim & consumption check at the top of `run_t3_codex_review()` before preflight/binary checks, and made `_release_pending_if_matches()` refuse to release consumed launches or mismatched claim tokens across both T3 and native routes.
  - Updated `reconcile_t3_review()` so a verified terminal `completed` response for a locally cancelled request releases the reservation and records `cancelled_confirmed` history without accepting the cancelled verdict.
- **Unified finding resolution, native workdir binding, dispatch attempt budget, and provenance reuse (P2, P3, P5, P7):**
  - Added `_reconcile_finding_resolutions()` shared by `_derive_status_from_verdict()` and `record_review_result()` so conflicts between `findings` and `followup_table` (e.g. finding marked `fixed` alongside `still_open` follow-up) always resolve conservatively as unresolved.
  - Updated `_parse_codex_stderr_banner()` to return `workdir`, `provider`, and `session_id`; `run_native_codex_review()` now fails closed unless observed canonical `workdir` matches the requested project directory.
  - Enforced task-scoped `dispatch_attempts_by_task` against `1 + max_fix_rounds` in `prepare_review_request()` so consumed failed/cancelled launches are bounded across restarts and recovery.
  - Required `provenance_version >= 2` for `skip_unchanged_code` reuse so downgraded legacy approvals trigger fresh review instead of `skipped_unchanged`.
- **Nested instruction reference protection (P8):**
  - Walked the project tree (excluding `.git`, dependency/build dirs, backups, `.ag-review`, and symlinks) to scan all nested `AGENTS.md` and `GEMINI.md` files (resolving relative links against each containing file) before retiring `antislop-ai` skills.
- Added `tests/test_regression_0102.py` (all 43 independent `0.10.2` offline regression scenarios) and updated fake `codex exec` banners in `test_review_engine.py` and `test_regression_071.py` to emit `-C` `workdir`.

### Notes
- Verified offline: `109 passed in 326.19s` across `test_regression_0102.py`, `test_review_engine.py`, `test_regression_071.py`, `test_t3_review_adapter.py`, `test_t3code_integration.py`, and `test_acceptance.py` (excluding `test_full_init_update_rollback_dry_run_offline`). Live `t3-cli` / `codex` execution and real `t3 v0.1.17`/`v0.1.18` response contracts remain unprobed live (no paid/live model call launched); native `stderr` banner parsing is best-effort rather than cryptographically attested.

## 0.10.2 - 2026-12-27

### Fixed
- **T3 CLI nested identity, terminal state, and reconciliation guards (N1–N3):**
  - Updated `_extract_host_metadata()` to collect all top-level and nested (`thread`, `config`, `providerConfig`, `metadata`) occurrences so intra-envelope contradictions fail closed.
  - Required an observed matching `thread_id_observed` and verified terminal `completed` status inside `_finalize_t3_result()` (blocking unfinished `--wait` responses and missing-ID terminal envelopes).
  - Checked `conflicts` and `thread_id_observed` in `reconcile_t3_review()` before any lifecycle transition so mismatched-thread cancellations can never clear an active pending reservation.
- **Single-use dispatch claims, authoritative blocker preservation, and provenance v2 (N4–N7):**
  - Enforced single-consumption dispatch claim tokens (`launch_consumed`, `consumed_dispatch_tokens`) atomically under `worktree_lock` across both `run_t3_codex_review()` and `run_native_codex_review()` so tokens cannot be replayed and cancelled native requests cannot launch.
  - Unified follow-up resolution in `_followup_status_map()` across `_derive_status_from_verdict()` and `record_review_result()`, rejecting empty evidence or conflicting statuses for a finding ID.
  - Prevented unverified, stale, or mismatched-model results from clearing authoritative `open_findings_by_task` / `open_finding_records_by_task` or resetting no-progress counters.
  - Tightened `_parse_codex_stderr_banner()` to require an `OpenAI Codex` banner title and at least one session metadata key (`workdir`, `provider`, `session id`) before accepting `model:` / `sandbox:` entries (rejecting bare two-line stderr output).
  - Added `PROVENANCE_VERSION = 2` so pre-v2 legacy approvals are downgraded conservatively to `UNREVIEWED` on status derivation.
- **Complete Antislop retirement edge cases (N9–N10):**
  - Always scanned `.agents/skills`, `.codex/skills`, and `.gemini/skills` (case-insensitive `antislop*` prefix) regardless of existing package/ownership state, emitting explicit `conflict` (`exit_code == 2`) when untracked legacy skills survive.
  - Seeded root/runtime instruction files (`AGENTS.md` outside the managed `<!-- antislop:start/end -->` block, `GEMINI.md`, `.agents/agents/*.md`, `.agents/rules/*.md`, `.agents/workflows/*.md`, `.codex/rules/*.md`) in retirement reference protection so user-authored links are never silently broken.
- Added `tests/test_regression_0101.py` (all 34 independent `0.10.1` offline regression scenarios) and updated `test_review_engine.py`, `test_regression_071.py`, `test_acceptance.py` (case 4 for N9), and `test_runtime_compatibility.py` (renamed custom local skill from `antislop-pixel` to `team-pixel`).

### Notes
- Verified offline: `104 passed in 323.03s` across `test_regression_0101.py`, `test_review_engine.py`, `test_regression_071.py`, `test_t3_review_adapter.py`, `test_t3code_integration.py`, `test_runtime_compatibility.py`, and `test_acceptance.py` (excluding `test_full_init_update_rollback_dry_run_offline`). Live `t3-cli` / `codex` execution and real `t3 v0.1.17`/`v0.1.18` response shapes remain unprobed live (no paid/live model call launched). Native `stderr` banner parsing is best-effort rather than cryptographically signed.

## 0.10.1 - 2026-12-27

### Fixed
- **T3 CLI isolation, provenance, and read-only enforcement (R1–R3, R9–R11):**
  - Required verified observed reviewer worktree matching `head_commit` and `base_ref`, clean state, and distinct identity from source checkout (and blocked writable launches lacking `--worktree` isolation before spawn).
  - Cross-checked all T3 host envelopes (`start`, `show`, `configure`) for consistent `thread_id`, `provider`, `model`, `reasoning_effort`, `sandbox`, `readOnlyEnforced`, `worktree`, and structured `output` (preserving normal `status` progression `show > start > configure`).
  - Distinguished `has_read_only_flag` (`--read-only`) vs `has_sandbox_flag` (`--sandbox`) and passed the actual enforced switch on launch (blocking if ambiguous); removed bare `"idle"` from completed states.
  - Updated `CODEX_REVIEW.md` to separate isolated-worktree (`t3-cli`) scope rules from shared-checkout identity checks.
  - Replaced `subprocess.run(capture_output=True)` in `_run_bounded()` with continuously draining memory-bounded pipe threads and enforced one monotonic deadline across polling and `configure` queries.
- **Shared review lifecycle, check evidence, findings, and binding (R4–R8):**
  - Retained `cancelled_local` external reservations until reconciled or explicitly cleared with `ag-init review cancel --confirm-remote-stopped`; preserved ambiguous start failures without a thread ID as `unknown_remote`; verified claim token and cancellation state immediately before spawn; added `dispatch_attempts_total` and `claim_for_dispatch=True` in `handle_antigravity_stop_hook()`.
  - Added generation-tracked `check_results_meta` and `checks_from_request=True` so older pending `checks_passed` values never overwrite newer failed checks.
  - Persisted `prior_blocking_ids`, `unresolved_blocking_ids`, and `open_finding_records_by_task` across `record`, `derive_review_status`, `ci`, and subsequent requests so omitted prior blockers cannot be dropped.
  - Restricted native `codex exec` banner parsing to leading `stderr` session headers (`_parse_codex_stderr_banner()`, never scanning `stdout` or post-separator text, rejecting duplicate conflicting values).
  - Strictly bound `fingerprint`, `repo_root`, and `worktree_id` in `record_review_result()` against the pending snapshot.
- **Complete Antislop AI retirement and Impeccable replacement (R13–R16):**
  - Normalized and removed stale `antislop-ai` entries/aliases from `enabled_integrations` and `pinned_packages` before registry dependency resolution during full updates, and returned a clear retirement error for explicit install requests.
  - Archived user-modified retired `antislop-ai` files verbatim under `.ag-init-backups/retired-antislop/` (outside all active skill-discovery roots) before removing them, and emitted explicit `conflict` entries (exit `2`) when retained references, scan errors, or untracked `antislop*` skills survive.
  - Removed retired executable helpers (`get_bundled_skills_dir`, `generate_antislop_pointer`, `update_antislop_pointer`, `extract_skills_from_tarball`, `copy_bundled_skills`, `download_and_extract_npm_skills`, `run_antislop`, `stage_antislop`) from `src/ag_init/runner.py` and isolated historical test seeding inside `tests/legacy_antislop_helpers.py`.
  - Updated `migrate.py` to retain historical hash ownership strictly for safe retirement via `update`/`packages remove` without re-registering `antislop-ai` as an active package in `state.packages`.
- Added `tests/test_regression_0100.py` (all 23 independent `0.10.0` offline regression tests).

### Notes
- Verified offline: `tests/test_regression_0100.py` (`23 passed`), `test_review_engine.py`, `test_t3_review_adapter.py`, `test_t3code_integration.py`, `test_regression_071.py`, `test_runner.py`, `test_runtime_compatibility.py`, `test_review_fixes.py`, `test_regression_061..069.py` (with `063` and `065` re-run green after the `migrate.py` refinement). Live `t3-cli` execution and live `t3 v0.1.17`/`v0.1.18` response shapes were not live-probed (no paid/live model call launched).

## 0.10.0 - 2026-12-27

### Added
- T3 Code host CLI review adapter (`src/ag_init/review_adapters/t3_cli.py`, `transport: t3-cli`) with read-only capability probing, Milestone 1 clean committed checkpoint enforcement, `--worktree <head_commit>` dispatch without unsupported `--local`, stdin prompt delivery, Windows `.cmd`/`.bat` metacharacter validation, host-envelope provenance verification, `transport_evidence.json` persistence, and `ag-init review reconcile`.
- New `ReviewConfig` fields `transport` (default `legacy-delegate` so existing `t3code` configs never auto-dispatch paid CLI calls), `t3_provider_instance`, and `timeout_seconds` (10-3600, excluded from effective review policy hash), plus machine-local `AG_INIT_T3_BIN` and `AG_INIT_T3_BASE_DIR` environment variables.
- New CLI options: `ag-init review enable --transport --provider-instance --timeout-seconds` (auto-selecting `t3-cli` when `--provider-instance` is passed in `t3code` mode) and `ag-init review --acceptance`.
- Offline `t3code` doctor checks: `t3_binary_missing`, `t3_flags_unsupported`, `t3_read_only_unverified`, `t3_provider_instance_missing`, `t3_transport_legacy`, and `t3_pending_uncertain`.
- Comprehensive offline test suite in `tests/test_t3_review_adapter.py` (including an end-to-end shipping-calculator boundary-bug demo and forgery rejection).

### Changed
- Tightened `run_native_codex_review()` provenance so missing `model:` or `sandbox:` headers from `codex exec` fail closed (`source_verified: false`, `read_only_enforced: false`, `model_observed: "unobserved"`) instead of defaulting to `True`.
- Made review dispatch claims atomic (`claim_for_dispatch=True`, `dispatch_attempt_token`, `dispatched_at`, `dispatch_attempts`), preserved active external pending states (`dispatched`, `awaiting_input`, `unknown_remote`) across TTL expiry, blocked manual `review record` imports during active external dispatch, recorded `cancellation_state: "cancelled_local"` with `remote_stop_confirmed: false` on external cancel, pinned `effective_base` to resolved commit SHA, and failed closed on unreadable untracked files in `compute_workspace_snapshot()`.
- Updated `render_t3_review_block()`, `src/ag_init/templates/review/ag-t3-review/SKILL.md`, `README.md`, `docs/t3code-and-review.md`, `docs/config-example.yaml`, and `runtime-compatibility.md` to document `t3-cli` as primary and `legacy-delegate` as advisory.

### Notes
- Verified offline (`54 passed, 2 skipped` across review, T3 adapter, T3 integration, regression, and opt-in live test files). Live `t3-cli` execution and live `t3 v0.1.17` JSON output keys were not run (no paid/live model call launched).

## 0.9.4 - 2026-12-27

### Fixed
- Added `antislop-ai` 4.x pointer lines (including `antislop-pixel` and the updated core/usage-mode copy) to `_KNOWN_ANTISLOP_POINTER_LINES` and `_KNOWN_ANTISLOP_SKILL_LINES` so legacy 4.x blocks are removed cleanly instead of treated as custom instructions.
- Skipped fenced code blocks when locating `<!-- antislop:start/end -->` markers, removed pruned-to-empty marker pairs instead of emitting empty `start`/`end` tags, and emitted an explicit warning when a block is retained because referenced `antislop` skill files still exist on disk.

## 0.9.3 - 2026-12-25

### Fixed
- Updated `_reconcile_antislop_pointer_block()` in `src/ag_init/workspace.py` to match optional whitespace inside `<!-- antislop:start/end -->` markers (e.g. `<!-- antislop:end-->`) and remove empty, whitespace-only, or boilerplate-only marker blocks while preserving custom instructions.

## 0.9.2 - 2026-12-25

### Fixed
- Retired `antislop-ai` during full `ag-init update` runs: removes unmodified managed `antislop-ai` files (and empty dirs) inside the shared backup-aware `ChangePlan`, cleans `antislop-ai` from `state.json["packages"]` and legacy `<!-- antislop:start/end -->` pointers in `AGENTS.md`, preserves locally modified, referenced, or untracked legacy files (including core `antislop` when any specialization remains), and warns if untracked/modified `antislop*` folders remain.

## 0.9.1 - 2026-12-25

### Fixed
- Extracted `rewrite_main_branch_memory_bytes()` in `src/ag_init/runner.py` and reconciled on-disk `.agents/memory/MEMORY.md` and `.agents/memory/project-conventions.md` in `src/ag_init/workspace.py` so `ag-init update` (when `git_policy != "branching"`) rewrites upstream dedicated-branch boilerplate to `main`-only even on unmanaged, customized, or preserved memory files without adopting untracked files.

## 0.9.0 - 2026-12-25

### Changed
- Replaced `antislop-ai` with `pbakaus/impeccable` (`4.13.20`, Apache-2.0) as the default design skill package in `src/ag_init/templates/registry.yaml`, bundling the shared `.agents/skills/impeccable/` tree and `LICENSE` (69 files) and moving legacy `antislop_skills` to `tests/fixtures/`.
- Always sync `impeccable@latest` online via `npx --yes --prefer-online impeccable@latest install -y --providers=codex --scope=project --no-hooks` (with isolated `cwd` and `IMPECCABLE_HOME`, GitHub `main.tar.gz` fallback, then bundled template fallback when offline or `--skip-upstream` is passed), and display the synced version and source in `Workspace Summary`.
- Switched CLI exclusion flags and runtime/rule references to `impeccable` (`--no-impeccable` / `--skip-impeccable` / `--exclude impeccable`, `.agents/skills/impeccable/SKILL.md`), while keeping embedded legacy SHA-256 hashes and marker reconciliation for older `<= 0.5.0` workspaces migrating off `antislop-ai`.
- Changed `adapt_memory_bytes_for_runtimes()` to rewrite upstream `ag-kit`'s dedicated-branch boilerplate in `MEMORY.md` and `project-conventions.md` to `main`-only on every new init and online update unless `--git-policy branching` is explicitly configured.

### Removed
- Removed `antislop-ai` from the built-in registry and shipped package wheel.

## 0.8.1 - 2026-12-25

### Changed
- Installed `context7-mcp`, `gh-ci-repair`, `pr-comments`, and `ticket-decomposition` by default (`default_installed: true`, `opt_in: false`) in the built-in registry (`src/ag_init/templates/registry.yaml`).
- Derived workspace default installs directly from `default_installed` registry entries instead of hardcoding `ag-kit` and `antislop-ai`, and recorded removed default packages in `excluded_packages` so subsequent `ag-init update` runs do not reinstall them.

### Removed
- Removed the `playwright-cli` entry from the built-in registry.

## 0.8.0 - 2026-12-24

### Added
- Shared dynamic AG Kit catalog (`src/ag_init/kit_catalog.py`) and shared workflow skill renderer (`src/ag_init/workflow_skills.py`) generating one canonical `.agents/skills/ag-<workflow>/SKILL.md` owned by `ag-init-workflows`, keeping Codex `agents/openai.yaml` invocation policies owned separately by `codex-adapter`.
- Native Antigravity specialist generation in `AntigravityAdapter.project()` emitting `.agents/agents/<role>.md` (20 baseline roles with `subagent: true`, `mainAgent: false`, `model: inherit`, validated 9-tool capability map, and `//.agents/skills/<skill>` references).
- Native Antigravity `PreToolUse` guard group (`ag-init-guard`) and packaged wrapper (`src/ag_init/templates/antigravity/ag-init-guard.mjs`) reading `toolCall.args.CommandLine`, delegating to `evaluateCommand` in `./validate-tool-call.mjs`, printing one stdout JSON decision, and exiting `0`.
- Offline compatibility CLI commands (`ag-init compatibility check|sync|verify`, `src/ag_init/compatibility.py`) reusing `ChangePlan`, backup snapshots, and exit codes `0..3`, plus `static_status` and `live_status: "not_run"` fields in `ag-init doctor --json`.

### Fixed
- Single-writer `.agents/hooks.json` reconciliation supporting pure legacy flat-to-named migration (preserving `enabled: false`) while refusing mixed/ambiguous flat layouts.
- Preserved shared workflow semantics (`ag-plan` artifacts, `ag-debug` root cause, `ag-orchestrate` requiring at least 3 distinct participating agents with `ag-coordinate` as the lightweight alternative) without literal `$ARGUMENTS` placeholders.
- Kept `migrate` run 1 and run 2 byte-identical by passing planned `.agents/skills/*/SKILL.md` entries into `CodexAdapter.project()` and recording shared workflows under `ag-init-workflows`.
- Updated `packages remove ag-kit` to remove unmodified derived `ag-init-workflows` skills and `.agents/agents/*` files alongside `codex-adapter` artifacts.
- Fixed OpenAI strict JSON Schema compliance in `src/ag_init/templates/review/verdict_schema.json` (`additionalProperties: false` on every object and all properties listed in `required`), caught during live `codex-cli 0.180.0` verification.
- Updated `run_native_codex_review` to stamp `source_verified`, `read_only_enforced`, and `model_observed` from actual `codex exec` `model:` and `sandbox:` header lines while preserving mismatched `source_mode` for request-binding rejection.
- Separated `generated_antigravity_agents_count` from `generated_agents_count` so Workspace Summary reports Antigravity and Codex role counts accurately instead of summing both under Codex.

### Verified
- Offline tests: `compatibility`, runtime compatibility, request binding, migration/removal regressions, and isolated wheel smoke test (details in release report).
- Live `codex-cli 0.180.0` (`gpt-6.3-astra`): `AG_INIT_LIVE_NATIVE=1` passed end-to-end (`CHANGES_REQUESTED` on planted bug, `APPROVED` after fix, invalidated after edit).
- Live `node v24.24.0`: packaged `ag-init-guard.mjs` denied `rm -rf /` and allowed `echo hello` with exit `0`.
- Live `t3 v0.1.17`: `t3 status` ran cleanly and `AG_INIT_LIVE_T3=1` passed (reporting read-only boundary as `BLOCKED` when `fallback: disabled`).
- Not verified live: standalone `agy 1.6.3` CLI execution requires interactive OAuth login on this host; `agy agents` returned empty output without registered global agents.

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
