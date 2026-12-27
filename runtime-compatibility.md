# Antigravity & Codex Runtime Compatibility Plan

## Goal
Deliver full Antigravity and Codex compatibility on `ag-init` (working guard hook, shared AG Kit catalog/workflow skills, native `.agents/agents/` specialists, preserved workflow/rule contracts, compatibility CLI checks, and verified T3 Code behavior) without duplicating skills or losing user edits.

## Tasks
- [x] Phase 1 (P0): Repair Antigravity `PreToolUse` guard (named `ag-init-guard` group, stdin `toolCall.args.CommandLine` wrapper reusing `evaluateCommand`, stdout JSON `{"decision":"deny","reason":"..."}` with exit 0, single writer in `workspace.py`, flat-to-named safe migration, updated `diagnostics.py`) → Committed `c3ab185`; offline wrapper/migration/toggle tests passed (live sentinel host test not run).
- [x] Phase 2 (P1): Add `src/ag_init/kit_catalog.py` and `src/ag_init/workflow_skills.py` to discover roles/workflows/skills dynamically, render one shared `.agents/skills/ag-<workflow>/SKILL.md`, keep `agents/openai.yaml` Codex-owned, and migrate unchanged `codex-adapter` state → Committed `7d897ea`; offline runtime matrix and idempotence tests passed.
- [x] Phase 3 (P1): Implement `AntigravityAdapter.project()` generating `.agents/agents/<role>.md` (`subagent: true`, `mainAgent: false`, `//.agents/skills/...` refs, validated 9-tool capability map, collision checks, no privilege escalation) alongside `.codex/agents/<role>.toml` → Committed `7d897ea`; offline YAML/TOML round-trip and ref checks passed (live delegation not run).
- [x] Phase 4 (P1): Preserve workflow semantics (`ag-plan` artifacts, `ag-debug` root cause, `ag-orchestrate` 3-distinct-agent requirement vs `ag-coordinate`, neutral invocation docs, no literal `$ARGUMENTS`), shared `AGENTS.md` rules, and `antislop` block/modes → Committed `7d897ea`; workflow selection and profile pruning tests passed.
- [x] Phase 5 (P2): Add `src/ag_init/compatibility.py` and `ag-init compatibility check|sync|verify` CLI commands reusing `ChangePlan`/backups/exit codes `0..3` and exposing concise `static_status` vs `live_status` findings in `doctor --json` → Committed `cc67e71`; `tests/test_compatibility_cli.py` and targeted suite passed.
- [x] Phase 6 (P2): Keep `t3.json` additive (reusing `Doctor`, `Review status`, `Review history`), run full offline CI matrix tests + wheel install smoke test + backup restore rollback check, and update docs/`CHANGELOG.md` → Offline verified, live `codex-cli 0.180.0` (`AG_INIT_LIVE_NATIVE=1`) and `t3 v0.1.17` (`t3 status` + `AG_INIT_LIVE_T3=1`) and `node v24.24.0` guard wrapper passed; standalone `agy 1.6.3` CLI live run blocked by unauthenticated OAuth login on this host.

## Done When
- [x] One shared source inventory, zero duplicate workflow skills, no silent privilege expansion, no lost user edits, at most one active review trigger, and empty second `compatibility sync --dry-run`.
- [x] Release notes clearly separate generated files, provider discovery, and demonstrated live execution.

## Notes
- Baseline `0.7.2` (`895d836`): 20 specialists, 13 workflows, 47 AG Kit skills, 6 bundled `antislop-ai` skills; all 9 tool labels confirmed (`Read`, `Grep`, `Glob`, `Bash`, `Edit`, `Write`, `ViewCodeItem`, `FindByName`, `Agent`).
- Host CLIs present: `node`, `agy`, `codex`, `t3`.
- Per `AGENTS.md`, deliver phases as sequential focused commits directly on `main` (not separate branches/PRs) unless explicitly requested.
- External pilot repos (`adm-boundaries`, `pa-watcher`, `journals`) are outside this workspace and will not be touched unless provided and approved.
- **T3 CLI review adapter (`t3-cli`):** Milestone 1 `src/ag_init/review_adapters/t3_cli.py` adds offline capability probing, clean committed checkpoint enforcement, atomic dispatch claims, stdin prompt delivery, Windows `.cmd` metacharacter guards, host-envelope provenance verification, `review reconcile`, and `legacy-delegate` upgrade default. Verified offline against fake `t3` launchers; live `t3 v0.1.17` JSON output keys have not been live-probed (no paid/live model call launched).
