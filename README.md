# ag-init

CLI to install, update, validate, migrate, and restore project-local AI tooling for Google Antigravity, Gemini CLI, and OpenAI Codex. Keeps upstream AG Kit and Impeccable (`pbakaus/impeccable`) independently updatable inside one shared `.agents/skills/` tree, with optional T3 Code project actions and an offline-safe code review engine.

Current version: `0.10.0` (Python `>= 3.10`).

## Install

```bash
# Run directly without installing
uvx ag-init --path ./my-project

# Or install globally with uv, pipx, or ag-init's installer
uv tool install .
ag-init --version
```

## Quick Start

```bash
# Initialize an Antigravity workspace (default)
ag-init --path ./my-project

# Initialize for OpenAI Codex (shared .agents/skills/, 20 .codex/agents/*.toml, 13 explicit ag-* skills)
ag-init --path ./my-project --codex

# Initialize for Antigravity and Codex without duplicating skills or specialists
ag-init --path ./my-project --runtime antigravity,codex

# Initialize for multiple runtimes without duplicating skills
ag-init --path ./my-project --runtime antigravity,gemini,codex

# Offline preview or init using bundled templates
ag-init --path ./my-project --skip-upstream --dry-run

# Add T3 Code project actions only (no automatic review hook, skill, or model call)
ag-init --path ./my-project --runtime antigravity,codex --t3code --skip-upstream

# Offline compatibility check, repair preview/sync, and independent file verification
ag-init compatibility check --json
ag-init compatibility sync --dry-run
ag-init compatibility sync
ag-init compatibility verify --json
```

## T3 Code and Verified Reviews

T3 Code compatibility (`--t3code`), skill profile selection (`--profile`), and automatic review enablement (`ag-init review enable`) operate independently.

- **`--t3code`:** Additively merges a `Doctor` action into root `t3.json` using `https://t3.codes/schema/t3.json`. Adds `Review status` and `Review history` when reviews are enabled. Preserves existing user scripts and reports slug collisions as conflicts instead of overwriting.
- **`ag-init review enable --mode t3code`:** Writes a managed `AGENTS.md` block and `.agents/skills/ag-t3-review/` (`SKILL.md`, `CODEX_REVIEW.md`, `verdict_schema.json`). Supports `transport: t3-cli` (direct host CLI dispatch via `t3 thread start|show|configure` on a clean committed checkpoint SHA, requiring `--provider-instance <id>`) and `transport: legacy-delegate` (default on upgrade for advisory manual handoffs without unexpectedly triggering paid CLI calls). Because `t3 v0.1.17` lacks a read-only sandbox flag, `read_only: true` blocks unless you explicitly set `review.fallback: native` or pass `--allow-writable`.
- **`ag-init review enable --mode native`:** Registers a single `Stop` hook in `.agents/hooks.json` (supporting both Antigravity's named-hook schema and AG Kit's flat `antigravity-hooks.schema.json`) that calls `codex exec -s read-only --ephemeral --output-schema` with bounded timeouts and fixed continuation reasons.
- **One active trigger:** Switching modes or disabling reviews removes only exact `ag-init`-owned triggers and review actions while leaving user hooks, scripts, instructions, and unrelated skills intact.
- **Code-derived status & host provenance:** `APPROVED`, `CHANGES_REQUESTED`, `BLOCKED`, and `UNREVIEWED` are computed from bound local evidence in Git-ignored `.ag-review/` (with redacted `transport_evidence.json`). `review status --json` and `review ci --json` exit `0` only on a fresh, verified `APPROVED` result matching the current repo root, worktree, fingerprint, model, host provenance, read-only requirement, and test outcome.
- **Personal defaults:** Optional `defaults.yaml` under `AG_INIT_CONFIG_DIR`, `%APPDATA%/ag-init`, or `~/.config/ag-init` provides reusable defaults with precedence `CLI > project config > personal defaults > legacy > defaults`.

```bash
ag-init review enable --mode t3code --transport t3-cli --provider-instance <id>
ag-init review enable --mode native
ag-init review --task "short scope" --base <commit-sha> --tests-passed --json
ag-init review reconcile --json
ag-init review prepare --task "short scope" --tests-passed --json
ag-init review record .ag-review/<review-id>/raw-result.json --json
ag-init review status --json
ag-init review history
ag-init review ci --json
ag-init review cancel
ag-init review disable
```

See [docs/t3code-and-review.md](docs/t3code-and-review.md) for the mode comparison, read-only rules, context sent to providers, and troubleshooting steps.

## Key Commands

| Command | Purpose |
|---|---|
| `ag-init` / `ag-init init` | Initialize workspace using shared plan-and-apply with unique backup snapshots |
| `ag-init update` | 3-way hash merge (`base_hash`, current, incoming); preserves local edits and deletions |
| `ag-init status [--json]` | Read-only summary of runtimes, profile, T3/review settings, packages, drift, and backups |
| `ag-init doctor [--json]` | Read-only checks for YAML/JSON/TOML validity, markers, duplicates, broken refs, hooks, `t3.json`, and review triggers (offline-safe; reports `static_status` and `live_status`) |
| `ag-init compatibility check \| sync \| verify` | Offline compatibility checks, ChangePlan repair (restoring missing projections while preserving local edits), and independent YAML/TOML/JSON verification (`live_status: "not_run"`) |
| `ag-init backups list \| preview <id> \| restore <id>` | Manage preserved `.ag-init-backups/` snapshots (current state backed up before restore) |
| `ag-init packages list \| install \| update \| remove` | Manage declarative built-in and `.ag-init/packages.yaml` packages with dependency closure |
| `ag-init migrate [--dry-run] [--json]` | Consolidate legacy `.codex/skills/`, mixed-fork duplicates, and legacy `ag-kit:codex` blocks |
| `ag-init rules list \| add \| sync` | Manage `AGENTS.md` rules using persisted runtime, language, badges, and profile config |
| `ag-init measure [--json]` | Report always-loaded bytes, skill counts, duplicates, and labeled token estimates |
| `ag-init handoff` | Generate a concise session handoff document |
| `ag-init review [enable\|disable\|prepare\|record\|reconcile\|status\|history\|cancel\|ci\|hook]` | Configure, run, reconcile, record, inspect, and gate independent code reviews |
| `ag-init install` / `ag-init uninstall` / `ag-init update --self` | Manage global `ag-init` installation |

## Common Options

- `--runtime antigravity,gemini,codex` (or `--codex` shorthand)
- `--profile full|lite` and `--workflow <name>` (`full`: 13 default workflows; `lite`: 6)
- `--language-in <lang>` / `--language-out <lang>`
- `--badges` / `--no-badges` (default: prohibit decorative badges)
- `--git-policy preserve|main-only|branching`
- `--exclude ag-kit|impeccable` (or `--no-ag-kit` / `--no-impeccable`)
- `--include-rule <id>` / `--exclude-rule <id>` / `--rules-dir <dir>`
- `--codex-hooks` / `--no-codex-hooks` and `--codex-mcp` / `--no-codex-mcp` (opt-in; preserves existing entries; no secrets or global writes)
- `--t3code` / `--no-t3code` (opt-in root `t3.json` project actions; independent from review enablement)
- `--skip-upstream` (use bundled templates offline)
- `--dry-run` (side-effect free preview; unknown remote upstream state labeled explicitly)

## Exit Codes

- `0`: Success, healthy diagnostics, or fresh verified `APPROVED` review status
- `1`: Runtime, I/O, integrity, or installation failure
- `2`: Unresolved 3-way conflict, duplicate skill, custom legacy marker, or non-approved review status
- `3`: Validation error (invalid config/TOML/YAML/JSON/markers, unsafe path/symlink, dependency cycle, `doctor` errors, or malformed review payload)

## Documentation

- [Architecture and Usage Guide](docs/architecture-and-usage.md)
- [T3 Code Integration and Verified Reviews](docs/t3code-and-review.md)
- [Migration and Recovery Guide](docs/migration-and-recovery.md)
- [Troubleshooting and Exit Codes](docs/troubleshooting.md)
- [Configuration Example](docs/config-example.yaml)
- [Changelog](CHANGELOG.md)
- [Progress Tracker](docs/plans/ag-init-architecture.md)

## Runtime Compatibility Status

Tested tool versions observed on this machine during development: `agy 1.6.3`, `codex-cli 0.180.0`, and `t3 v0.1.17`.

- **Generated files (offline-verified):** Native Antigravity `.agents/agents/<role>.md` specialists (20 baseline roles), native `.agents/hooks.json` named `ag-init-guard` group with `.agents/hooks/ag-init-guard.mjs` wrapper, Codex `.codex/agents/<role>.toml` specialists, and one shared `.agents/skills/ag-<workflow>/SKILL.md` per selected workflow (with `agents/openai.yaml` owned separately by Codex).
- **Provider discovery:** `ag-init compatibility verify --json` and `ag-init doctor --json` parse local config, frontmatter, TOML, and hook files offline without launching providers and always report `live_status: "not_run"`.
- **Live execution:** End-to-end live provider delegation (`agy`, `codex`, `t3`), live hook interception inside a running Antigravity host, and live `t3` worktree handoffs are separate checks and are not executed by offline CLI commands or CI.

## CI/CD and Releases

- Matrix CI runs across Python 3.10 to 3.14 on Linux and Windows ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
- Built-in integrations (`context7-mcp`, `gh-ci-repair`, `pr-comments`, `ticket-decomposition`) are installed by default through the declarative registry and can be excluded via `--exclude <id>` or removed with `ag-init packages remove <id>`.
- New `ag-init` / `ag-init init` runs always sync `pbakaus/impeccable` from `impeccable@latest` online (`--prefer-online`, falling back to GitHub `main` then the bundled template if offline or `--skip-upstream` is passed).
- Development commits stay on `main`. Pushes, tags, releases, and publishing require explicit approval each time.
