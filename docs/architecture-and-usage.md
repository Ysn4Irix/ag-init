# ag-init Architecture & Usage Guide

`ag-init` separates **project configuration**, **declarative package management**, **runtime adapters**, **unified rule rendering**, and **safe filesystem operations** into simple, testable Python modules.

## Module Layout

| Module | Responsibility |
|---|---|
| `src/ag_init/_toml.py` | Python 3.10 (`tomli`) / 3.11+ (`tomllib`) parser + deterministic validated TOML serializer |
| `src/ag_init/fs_ops.py` | Exit codes, symlink/junction & traversal guard, SHA-256 helpers, unique backup snapshots, restore-with-prebackup, 3-way hash merge classifier, atomic `ChangePlan` + `apply_plan` with full rollback |
| `src/ag_init/config.py` | Versioned `.ag-init/config.yaml` and generated `.ag-init/state.json`, CLI > config > legacy > defaults precedence (omitted vs explicit `False`), reliable `project_profile` inference |
| `src/ag_init/registry.py` | Built-in (`templates/registry.yaml`) + project-local (`.ag-init/packages.yaml`) declarative package registry, topological dependency closure, cycle/conflict/skill-collision/runtime validation, integrity checks, downgrade guard |
| `src/ag_init/runner.py` | Out-of-target staging for `ag-kit` (`npm`/`npx` → GitHub tarball → bundled) and `antislop-ai` (`npm pack` → bundled), safe archive validation, local runtime & git-policy memory adaptation |
| `src/ag_init/kit_catalog.py` | Shared dynamic AG Kit inventory (`agent/*.md`, `workflows/*.md`, skills) with duplicate/collision checks and dependency validation |
| `src/ag_init/workflow_skills.py` | Shared renderer for `.agents/skills/ag-<workflow>/SKILL.md` (owned by `ag-init-workflows`) and Codex `agents/openai.yaml` invocation policy |
| `src/ag_init/adapters/` | Runtime projection adapters for **Antigravity** (`.agents/agents/*.md`, native named-group `.agents/hooks.json` + `ag-init-guard.mjs` wrapper, `AGENTS.md`), **Gemini CLI** (`GEMINI.md` + shared `.agents/skills/`), and **OpenAI Codex** (shared `.agents/skills/`, 20 `.codex/agents/*.toml`, 13 explicit `$ag-<workflow>` skills + `agents/openai.yaml`, single-owner `AGENTS.md` block, opt-in `.codex/hooks.json` & `.codex/config.toml`) |
| `src/ag_init/compatibility.py` | Offline `compatibility check`, `compatibility sync` (via `ChangePlan` restoring missing compatibility projections while keeping local edits), and independent `compatibility verify` |
| `src/ag_init/rules_merger.py` | Marker validator (outside fenced code blocks) + unified dynamic renderer shared by `init`, `update`, `rules add`, and `rules sync` |
| `src/ag_init/workspace.py` | Shared plan-and-apply orchestrator used by `init`, `update`, and `packages` commands |
| `src/ag_init/migrate.py` | Previewable migration for legacy `.codex/skills/`, mixed-fork duplicates, legacy `ag-kit:codex` markers, and legacy `project-profile` extraction |
| `src/ag_init/diagnostics.py` | Read-only `status`, `doctor`, `measure` (with labeled token estimates), and `handoff` |
| `src/ag_init/hygiene.py` | Non-destructive `.gitignore` and `docs/` hygiene (never deletes backup folders) |
| `src/ag_init/cli.py` | Thin Typer CLI handlers |

## Configuration Precedence

1. Explicit CLI flags (omitted options remain `None`, so explicit `--no-badges` or `--no-codex-hooks` cleanly override persisted `true` values)
2. Persisted `.ag-init/config.yaml`
3. Detected legacy artifacts (`.codex/`, `GEMINI.md`, legacy `ag-kit:codex` or `project-profile` blocks in `AGENTS.md`)
4. Defaults (`runtimes: [antigravity]`, `profile: full`, `language_in: english`, `language_out: english`, `badges: false`, `git_policy: preserve`)

## Runtime Layouts (Shared Skills, Zero Duplication)

- **Antigravity**:
  - `.agents/agents/<role>.md` (20 baseline native specialist files with `subagent: true`, `mainAgent: false`, `model: inherit`, validated 9-tool capability map, and `//.agents/skills/<skill>` refs)
  - Shared `.agents/skills/ag-<workflow>/SKILL.md` (owned by `ag-init-workflows`; no Codex `agents/openai.yaml` emitted on Antigravity-only workspaces)
  - Native named-group `.agents/hooks.json` (`ag-init-guard` `PreToolUse` group launching `.agents/hooks/ag-init-guard.mjs`, which reads `toolCall.args.CommandLine`, delegates to `evaluateCommand` in `./validate-tool-call.mjs`, prints one JSON decision to stdout, and exits `0`)
  - Single-writer reconciliation in `workspace.py` handles pure legacy flat-to-named migration (preserving `enabled: false`) and refuses mixed/ambiguous flat layouts
- **Gemini CLI**: `GEMINI.md` (managed `ag-init:runtime:gemini` block) + shared `.agents/skills/`
- **OpenAI Codex**:
  - Shared `.agents/skills/` (AG Kit + 6 Antislop skills + explicit `ag-<workflow>` skills owned by `ag-init-workflows`)
  - `.codex/agents/<role>.toml` (20 baseline roles derived from installed `agent/*.md`; omits model overrides to inherit session settings)
  - `.agents/skills/ag-<workflow>/agents/openai.yaml` (`policy.allow_implicit_invocation: false`, owned by `codex-adapter`) for all 13 baseline workflows; new upstream workflows are detected and surfaced
  - Single-owner `<!-- ag-init:runtime:codex:start/end -->` block in `AGENTS.md`
  - Opt-in `.codex/hooks.json` (with `.codex/hooks/ag_init_guard.py`) and `.codex/config.toml` MCP entries (never auto-trusts, never touches `~/.codex/`, never starts servers)

Workflow semantics are shared across both runtimes without literal `$ARGUMENTS` placeholders: `ag-plan` requires `project-planner`, `plan-writing`, and `architecture`; `ag-debug` requires `debugger`, `systematic-debugging`, and `verify-changes`; and `ag-orchestrate` requires at least 3 distinct participating agents (offering `ag-coordinate` as the lightweight alternative).

## Declarative Package Registry & Custom Local Skills

Extend the built-in registry without modifying CLI code by adding `.ag-init/packages.yaml`:

```yaml
schema_version: 1
packages:
  my-team-skill:
    id: my-team-skill
    name: My Team Skill
    source_type: local_skill
    source: custom_skills/my-team-skill
    version: "1.0.0"
    runtimes: [antigravity, gemini, codex]
    dependencies: []
    conflicts: []
    destination: .agents/skills/my-team-skill
    skills: [my-team-skill]
    opt_in: true
```

Optional verified integrations included in the built-in registry (all `opt_in: true`):
- `playwright-cli` (`@playwright/cli`, https://github.com/microsoft/playwright — external npm install notice)
- `context7-mcp` (`@upstash/context7-mcp`, https://github.com/upstash/context7 — MCP config snippet for `--codex-mcp`)
- `gh-ci-repair`, `pr-comments`, `ticket-decomposition` (bundled on-demand skills)

## Profiles: `full` vs `lite`

- `full`: Retains all baseline workflows (13 explicit Codex skills) and full toolkit.
- `lite`: Includes the core dependency closure and a reduced default workflow set (`plan`, `create`, `debug`, `test`, `verify`, `status`), customizable via `--workflow`.

## Context Efficiency & On-Demand Reference

Always-loaded rules in `AGENTS.md` are kept concise. Extended verification, security, delegation, and file-location checklists live on demand in `docs/engineering-reference.md`. Measure exact bytes, skill counts, duplicates, and labeled token estimates with `ag-init measure`.

## Offline Mode (`--skip-upstream`)

`--skip-upstream` skips live `npm`/`npx` and GitHub tarball downloads and uses bundled templates predictably (ideal for CI, air-gapped machines, and exact `--dry-run` previews).
