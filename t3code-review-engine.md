# T3 Code Integration & Shared Review Engine

## Goal
Add opt-in T3 Code project integration (`--t3code`) and one shared review engine (`t3code` and `native` modes) with strict schema validation, dirty-checkout identity checks, enforced read-only boundaries, persistent budgets, diagnostics, docs, and offline acceptance tests.

## Tasks
- [x] Extend config schema in `src/ag_init/config.py` (`t3code`, `review` section, personal defaults) → Verify: existing defaults preserved on upgrade; invalid values rejected; secrets/abs paths refused.
- [x] Add review templates (`CODEX_REVIEW.md`, `verdict_schema.json`, `ag-t3-review/SKILL.md`) under `src/ag_init/templates/review/` → Verify: packaged in wheel and discoverable without duplicate skills.
- [x] Implement shared review engine in `src/ag_init/review.py` and Stop hook entrypoint in `src/ag_init/review_hook.py` → Verify: Git snapshot/fingerprinting (including unborn HEAD, staged/unstaged/untracked/renames/deletions), locking, atomic state, secret redaction, strict verdict derivation, read-only enforcement, native `codex exec` adapter.
- [x] Implement T3 Code integration in `src/ag_init/t3code.py` (`t3.json` additive merge with collision checks, instruction block, skill projection) and native Antigravity Stop hook merge in `src/ag_init/adapters/antigravity.py` → Verify: at most one active trigger across modes; user hooks/scripts preserved.
- [x] Wire `--t3code` and `ag-init review` subcommands in `src/ag_init/cli.py`, workspace orchestration in `src/ag_init/workspace.py`, `.ag-review/` ignore in `src/ag_init/hygiene.py`, and checks in `src/ag_init/diagnostics.py` → Verify: `review status --json` exits 0 only on fresh verified `APPROVED`; offline doctor never fails for missing optional runtimes.
- [x] Add offline acceptance tests (`tests/test_review_engine.py`, `tests/test_t3code_integration.py`) and opt-in live tests (`tests/test_live_review_optin.py`) → Verify: all 10 matrix scenarios pass deterministically offline.
- [x] Update docs (`README.md`, `docs/config-example.yaml`, `docs/t3code-and-review.md`, `CHANGELOG.md`) and verify wheel build + disposable venv install → Verify: full pytest suite, `uv build`, and installed-wheel smoke test pass (no global installs, commits, tags, or pushes).

## Done When
- [x] All existing tests plus new offline review/T3 tests pass.
- [x] Wheel builds and passes disposable-venv smoke test.
- [x] Docs, config example, and changelog are updated.
- [x] No commits, tags, pushes, or global tool changes performed.

## Notes
- Verified live host capabilities: `t3 v0.1.17`, `codex-cli 0.180.0`, `agy 1.6.3`.
- Verified critical limitation: T3 `delegate_task` narrow `runtimeMode` values pause for approval rather than enforce read-only, and `t3 thread start` has no read-only sandbox flag. With `review.read_only: true`, T3 mode blocks unless `fallback: native` is explicitly enabled and `codex exec -s read-only` is available.
- Existing root `t3.json` / `.ag-init/config.yaml` files without `t3code` or `review` remain unaffected on upgrade.
