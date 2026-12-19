# ag-init Architecture & P0–P3 Progress Tracker

Baseline: `v0.5.0` (`bfc2f8b899ea185f7e00db579a165b23adadc975`), 85 tests passing.
Note: `codex` CLI is not installed on PATH in this environment; Codex discovery is verified statically (TOML/YAML/JSON, paths, simulated hook payloads) and remains unverified live.

## Checklist

### P0 — Protect Project Data & Fix Inconsistent Behavior
- [x] Add `src/ag_init/_toml.py` (Python 3.10 `tomli` / 3.11+ `tomllib` shim + safe validated TOML serializer)
- [x] Add `src/ag_init/fs_ops.py` (exit codes `0/1/2/3`, safe path & symlink/junction guard including Windows `0x400`, unique backup snapshots, restore-with-prebackup, 3-way hash merge, shared plan-and-apply with atomic writes & full rollback including newly created files)
- [x] Remove automatic backup deletion from `hygiene.py` / `cli.py` and add `ag-init backups list|preview|restore`
- [x] Fix `--dry-run` accuracy (side-effect free, explicit unknown remote labels), nonzero exit codes for failures/conflicts, and repeated-run idempotency (ignoring volatile timestamps)
- [x] Preserve user-edited `project_profile`, `--language-in`/`--language-out`, `--badges`/`--no-badges`, exclusions, rule selections, and runtime across `init`, `update`, `rules add`, `rules sync`
- [x] Remove hardcoded Windows/PowerShell assumption from `project-profile` template and infer only reliable project evidence
- [x] Add marker validation (reject malformed/duplicate/overlapping/unclosed markers outside fenced code blocks)
- [x] Preserve custom Git policy without rewriting unrelated conventions; remove contradictory runtime claims from generated memory when Codex or multi-runtime is configured

### P1 — Separate Runtime Support from Package Installation
- [x] Add `src/ag_init/config.py` (`.ag-init/config.yaml` + `.ag-init/state.json`, CLI > config > legacy > defaults precedence, omitted vs explicit `False`, secret/absolute-path guard)
- [x] Add `src/ag_init/registry.py` + `src/ag_init/templates/registry.yaml` (declarative registry, integrity check, version pinning, dependency closure, cycle/conflict/skill-collision detection, local custom packages via `.ag-init/packages.yaml`)
- [x] Refactor `runner.py` package staging (`npm`/`npx`, GitHub archive, bundled fallback, safe extraction rejecting symlinks/hardlinks/devices/traversal, integrity enforcement, never downgrade newer installed package)
- [x] Add `src/ag_init/adapters/` (`base.py`, `antigravity.py`, `gemini.py`, `codex.py`)
  - Antigravity: existing `.agents/` + `AGENTS.md`
  - Gemini CLI: `GEMINI.md` + shared `.agents/skills/` (detects legacy `.gemini/skills/`)
  - Codex CLI: shared `.agents/skills/`, 20 `.codex/agents/*.toml` (validated, inherit session settings), 13 explicit `$ag-<workflow>` skills (`agents/openai.yaml` `allow_implicit_invocation: false`), new upstream workflow detection, single-owner `AGENTS.md` block, legacy `ag-kit:codex` detection, opt-in `.codex/hooks.json` & `.codex/config.toml` MCP merge

### P2 — Manageability
- [x] Add `src/ag_init/workspace.py` (shared plan-and-apply orchestrator for `init`, `update`, `packages`)
- [x] Add `src/ag_init/diagnostics.py` (`status`, `doctor`, JSON + human output, read-only)
- [x] Add `src/ag_init/migrate.py` (legacy `.codex/skills/`, mixed-fork deduplication, legacy `ag-kit:codex` block, legacy `project-profile`)
- [x] Add `packages list|install|update|remove` CLI commands
- [x] Add `lite` and `full` profiles
- [x] Add verified optional integrations (`playwright-cli`, `context7-mcp`, `gh-ci-repair`, `pr-comments`, `ticket-decomposition`) as opt-in registry entries (never auto-installed on dev machine)

### P3 — Context Efficiency & Evidence
- [x] Make always-loaded guidance concise; move extended checklists to on-demand `docs/engineering-reference.md`; drop mandatory agent counts / repetitive announcements / fixed question quotas
- [x] Add `ag-init handoff` command
- [x] Add `ag-init measure` command and record before/after measurements:
  - Baseline `bfc2f8b` raw rule bodies: `16,972` bytes (~`4,243` estimated tokens, `bytes / 4` rough estimate)
  - New rendered `AGENTS.md` (`full` Codex): `6,031` bytes (~`1,508` estimated tokens), `77` discovered / `77` unique / `0` duplicate skills (recursive frontmatter scan matching Codex CLI `0.179.0`), `20` `.codex/agents/*.toml` (`12,933` bytes)
  - New rendered `AGENTS.md` (`lite` Codex & transitioned `full` → `lite`): `5,916` bytes (~`1,479` estimated tokens), `70` discovered / `70` unique / `0` duplicate skills, `20` `.codex/agents/*.toml` (`12,933` bytes)

### Acceptance Gates, Packaging & Docs
- [x] Comprehensive regression & acceptance gate tests in `tests/test_fs_ops.py`, `tests/test_acceptance.py`, updated `tests/test_hygiene.py`, `tests/test_rules_merger.py`, `tests/test_cli.py`
- [x] `uv sync --extra dev`, `uv run --extra dev pytest -q` (99 passed, 1 skipped), `uv build` (wheel + sdist)
- [x] Built wheel installed in isolated temp venv and exercised (`--version`, `--dry-run`, `init`, `status --json`, `doctor --json` exit 0, `measure --json` for `full` and `lite`)
- [x] Verified `.github/workflows/ci.yml` covers Python 3.10–3.14 on `ubuntu-latest` and `windows-latest` with conditional `tomli>=2.0.1; python_version < "3.11"`
- [x] Updated `README.md`, `docs/architecture-and-usage.md`, `docs/migration-and-recovery.md`, `docs/troubleshooting.md`, `docs/config-example.yaml`
- [ ] Local commit on `main` (pending next command; no push, tag, release, or publish)

## Changed Interfaces
- New modules: `_toml.py`, `fs_ops.py`, `config.py`, `registry.py`, `adapters/{__init__,base,antigravity,gemini,codex}.py`, `workspace.py`, `migrate.py`, `diagnostics.py`
- New templates: `templates/registry.yaml`, `templates/references/engineering-reference.md`, `templates/integrations/{gh-ci-repair,pr-comments,ticket-decomposition}/SKILL.md`
- New CLI commands: `init`, `status`, `doctor`, `backups list|preview|restore`, `packages list|install|update|remove`, `migrate`, `measure`, `handoff`
- New CLI flags on root/`init`/`update`: `--runtime`, `--profile`, `--git-policy`, `--workflow`, `--codex-hooks/--no-codex-hooks`, `--codex-mcp/--no-codex-mcp`
- `hygiene.cleanup_backup_directories()` is now a non-destructive no-op returning `[]`
- `pyproject.toml`: added `'tomli>=2.0.1; python_version < "3.11"'`

## Remaining Limitations
- `codex` CLI is not installed on PATH in this environment; live Codex client discovery was not executed.
- Windows symlink creation privilege is disabled in this environment (`test_resolve_safe_path_rejects_symlink` skipped); Windows reparse-point (`0x400`) rejection is verified via unit test mock.
- Live npm/GitHub network updates and global installers were mocked/skipped during tests; offline bundled fallbacks and tarball extraction security were exercised directly.
