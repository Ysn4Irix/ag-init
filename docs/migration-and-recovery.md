# Migration and Recovery Guide

## Ownership Model

| Path | Owner | Safe to Edit? | Notes |
|---|---|---|---|
| `.ag-init/config.yaml` | User | Yes | Versioned settings, language, badges, exclusions, runtime(s), `project_profile`. Commit to Git. |
| `.ag-init/packages.yaml` | User | Yes | Optional custom/local package declarations extending the built-in registry. |
| `.ag-init/state.json` | Generated | No | Resolved versions, sources, integrity hashes, and 3-way merge baselines. |
| `.ag-init-backups/` | Preserved history | No | Never auto-deleted. Ignored by Git. Manage explicitly with `ag-init backups`. |
| `.ag-kit-backups/` | External tool | No | Never deleted or modified by `ag-init`. Listed read-only in `ag-init backups list`. |
| `AGENTS.md` / `GEMINI.md` | Shared | Outside markers | Text outside `<!-- ag-init:... -->` markers is preserved verbatim. |
| `.agents/skills/` | Shared packages | Local edits preserved | Canonical single skill directory shared across Antigravity, Gemini CLI, and Codex. |
| `.agents/skills/ag-<workflow>/SKILL.md` | `ag-init-workflows` | Local edits preserved | Shared workflow skill emitted for Antigravity and/or Codex; removing Codex keeps it when Antigravity remains active. |
| `.agents/skills/ag-<workflow>/agents/openai.yaml` | Codex adapter | Regenerable | Codex invocation policy (`allow_implicit_invocation: false`), omitted on Antigravity-only projects. |
| `.agents/agents/*.md` | Antigravity adapter | Local edits preserved | Native Antigravity specialists generated from installed `.agents/agent/*.md` metadata. |
| `.agents/hooks.json` | Single-writer merge | Yes | Native named-group layout (`ag-init-guard` and optional `ag-init-review`). Pure legacy flat AG Kit files migrate preserving `enabled: false`; mixed layouts are preserved untouched with exit code `2`. |
| `.agents/hooks/ag-init-guard.mjs` | Antigravity adapter | Regenerable | Packaged wrapper translating `toolCall.args.CommandLine` to `validate-tool-call.mjs` and emitting one stdout JSON decision. |
| `.codex/agents/*.toml` | Codex adapter | Regenerable | Generated from installed `.agents/agent/*.md` metadata; inherits session settings. |
| `.codex/hooks.json`, `.codex/config.toml` | Opt-in merge | Yes | Existing user entries are preserved untouched. |

## Checking and Repairing Runtime Compatibility

Use the offline compatibility commands before or after upgrades:

```bash
ag-init compatibility check --json
ag-init compatibility sync --dry-run
ag-init compatibility sync
ag-init compatibility verify --json
```

`compatibility sync` reuses `ChangePlan` and backup snapshots without upgrading upstream packages or running reviews. It restores missing generated compatibility projections (`antigravity-adapter`, `codex-adapter`, `ag-init-workflows`) while preserving local edits and conflicts. Both `check` and `verify` never execute hooks and report `live_status: "not_run"`.

## Previewing Changes Safely

Always preview before mutating an existing workspace:

```bash
ag-init --dry-run
ag-init update --dry-run
ag-init update --skip-upstream --dry-run   # Preview exact file-by-file bundled delta offline
ag-init migrate --dry-run
```

`--dry-run` is strictly side-effect free (no files, folders, or backups created). When live upstream packages cannot be queried during a dry run, they are explicitly marked `[?] Unknown (not fetched)`.

## Rolling Back with Backups

Every mutating operation that changes at least one file creates a unique snapshot under `.ag-init-backups/<timestamp>-<pid>-<seq>/` containing the exact pre-change bytes and a `manifest.json` listing newly created files (`existed: false`).

```bash
ag-init backups list
ag-init backups preview <snapshot-id>
ag-init backups restore <snapshot-id>
```

Before restoring a snapshot, `ag-init` automatically creates a **new snapshot of your current state** so restores are themselves reversible. Unchanged reruns create zero backups.

## Migrating Legacy Codex or Mixed-Fork Projects

If an older project uses `.codex/skills/` or a legacy `<!-- ag-kit:codex:start -->` block in `AGENTS.md` (from earlier `ag-init` versions or an AG Kit Codex fork):

1. Inspect the workspace read-only:
   ```bash
   ag-init status
   ag-init doctor
   ```
2. Preview consolidation without touching files:
   ```bash
   ag-init migrate --dry-run
   ```
3. Run migration:
   ```bash
   ag-init migrate
   ```
   - Identical duplicate skills in `.codex/skills/` are removed after confirming `.agents/skills/` matches byte-for-byte.
   - Legacy skills actually moved from `.codex/skills/` into `.agents/skills/` (such as `antislop-ui`) receive verified package ownership baselines when bytes match known historical templates, so a later `packages remove` will remove those imported copies. Pre-existing untracked files already under `.agents/` are never adopted or deleted automatically.
   - Differing skills (mixed-fork edits) are **both preserved** (including their supporting files such as `references/`) and reported as exit code `2` (conflict) for manual review.
   - Standard legacy `ag-kit:codex` boilerplate is replaced with the single-owner `ag-init:runtime:codex` block; custom unrecognized lines are preserved and reported as a conflict.
   - Filled-in `Project Profile` fields are extracted once into `.ag-init/config.yaml`.

## Recovering from 3-Way Merge Conflicts

During `ag-init update`, each managed file is compared across `(base_hash, current_bytes, incoming_bytes)`:
- **Clean upstream update** (`current == base`): applied automatically.
- **Local-only edit** (`incoming == base`): preserved automatically.
- **Intentional local deletion** (`current missing, base present`): preserved automatically.
- **Two-sided conflict** (`current != base` and `incoming != base`): local file preserved and CLI exits with code `2`.
- **Legacy differing file without baseline**: local file preserved and CLI exits with code `2`.

To accept upstream bytes for managed paths (creating a full backup first):

```bash
ag-init update --strategy replace
```
