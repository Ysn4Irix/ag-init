<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/ag-init-monogram-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/ag-init-monogram-light.svg" />
  <img alt="ag-init logo" src="docs/assets/ag-init-monogram-light.svg" width="60" height="60" />
</picture>

# ag-init

CLI to install, update, validate, migrate, and restore project-local AI tooling for Google Antigravity, Gemini CLI, and OpenAI Codex.

`ag-init` keeps upstream AG Kit and Impeccable (`pbakaus/impeccable`) independently updatable inside one shared `.agents/skills/` tree, with optional T3 Code project actions and an offline-safe independent code review engine.

Current version: `0.10.3` · Python `>= 3.10` · License: MIT

## Why `ag-init`

- **Single source of truth:** Share one canonical `.agents/skills/` directory across Antigravity, Gemini CLI, and OpenAI Codex without duplicating skills or specialist roles.
- **Safe 3-way updates:** Track managed files by hash (`base_hash`, current, incoming) inside backup-backed change plans so local edits and deletions are preserved.
- **Opt-in integrations:** Keep `--t3code`, `--profile`, `--codex-hooks`, `--codex-mcp`, and `ag-init review enable` independent; nothing modifies global `~/.codex/` or launches paid model calls automatically.
- **Code-derived review verdicts:** Compute `APPROVED`, `CHANGES_REQUESTED`, `BLOCKED`, and `UNREVIEWED` from locally bound evidence in `.ag-review/` rather than trusting model self-reports.

## Install

### Bootstrap Installer (installs `uv` if missing; no pre-installed Python required)

**macOS / Linux:**

```sh
curl -fsSL https://raw.githubusercontent.com/Ysn4Irix/ag-init/main/install.sh | sh
```

**Windows (PowerShell):**

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Ysn4Irix/ag-init/main/install.ps1 | iex"
```

### Run or Install with `uv` / `pipx`

```sh
# Run directly without a global install
uvx ag-init --path ./my-project

# Install globally from a local clone
uv tool install .
ag-init --version
```

## Quick Start

```sh
# Initialize an Antigravity workspace (default)
ag-init --path ./my-project

# Initialize for OpenAI Codex (shared .agents/skills/, 20 .codex/agents/*.toml, 13 ag-* workflow skills)
ag-init --path ./my-project --codex

# Initialize multiple runtimes without duplicating skills or specialists
ag-init --path ./my-project --runtime antigravity,gemini,codex

# Preview or initialize offline using bundled templates
ag-init --path ./my-project --skip-upstream --dry-run

# Add T3 Code project actions only (no automatic review hook, skill, or model call)
ag-init --path ./my-project --runtime antigravity,codex --t3code --skip-upstream

# Check, preview repair, sync, and verify runtime wiring offline
ag-init compatibility check --json
ag-init compatibility sync --dry-run
ag-init compatibility sync
ag-init compatibility verify --json
```

## Generated Workspace Layout

Files created depend on selected runtimes and opt-in flags:

```text
my-project/
├── AGENTS.md                        # Shared project instructions (managed blocks + user edits)
├── GEMINI.md                        # Generated when gemini runtime is enabled
├── t3.json                          # Additive T3 Code project actions (--t3code)
├── .ag-init/
│   ├── config.yaml                  # Committed project config (no secrets or absolute paths)
│   └── state.json                   # Local managed file hashes and installed package state
├── .ag-init-backups/                # Pre-operation snapshots for preview and rollback
├── .ag-review/                      # Git-ignored review requests, verdicts, and evidence
├── .agents/
│   ├── agents/<role>.md             # Antigravity specialists (20 baseline roles)
│   ├── hooks.json                   # Named groups: ag-init-guard and optional ag-init-review
│   ├── hooks/ag-init-guard.mjs      # PreToolUse command-guard wrapper
│   ├── memory/                      # AG Kit memory files (main-only unless branching policy)
│   └── skills/                      # One canonical shared skill tree (AG Kit, ag-*, Impeccable)
└── .codex/                          # Generated when codex runtime is enabled
    ├── agents/<role>.toml           # Native Codex specialist definitions
    └── config.toml / hooks.json     # Optional opt-in Codex configuration
```

## T3 Code and Verified Reviews

T3 Code compatibility (`--t3code`), skill profile selection (`--profile`), and review enablement (`ag-init review enable`) operate independently.

- **`--t3code`:** Additively merges a `Doctor` action into root `t3.json` using `https://t3.codes/schema/t3.json`. Adds `Review status` and `Review history` when reviews are enabled. Preserves existing user scripts and reports slug collisions as conflicts instead of overwriting.
- **`ag-init review enable --mode t3code`:** Writes a managed `AGENTS.md` block and `.agents/skills/ag-t3-review/` (`SKILL.md`, `CODEX_REVIEW.md`, `verdict_schema.json`).
  - `transport: t3-cli`: Direct host CLI dispatch via `t3 thread start|show|configure` on a clean committed checkpoint SHA (requires `--provider-instance <id>`). Prompts are sent on stdin (`-`), never argv.
  - `transport: legacy-delegate`: Default on upgrade so existing `t3code: true` projects never unexpectedly trigger paid CLI calls. Manual `ag-init review record` imports remain advisory only (`source_verified: false`).
  - Read-only enforcement: `t3 v0.1.17` exposes no `--read-only`/`--sandbox` flag, so `read_only: true` returns `BLOCKED` unless you explicitly enable `review.fallback: native` or pass `--allow-writable`.
- **`ag-init review enable --mode native`:** Registers a single `Stop` hook in `.agents/hooks.json` calling `codex exec -s read-only --ephemeral --output-schema` with bounded timeouts and fixed continuation reasons. Requires both `model:` and `sandbox:` headers from `codex exec` to verify provenance.
- **One active trigger:** Switching modes or disabling reviews removes only exact `ag-init`-owned triggers and review actions while leaving user hooks, scripts, instructions, and unrelated skills intact.
- **Code-derived status & host provenance:** `APPROVED`, `CHANGES_REQUESTED`, `BLOCKED`, and `UNREVIEWED` are computed from bound local evidence in Git-ignored `.ag-review/` (including redacted `transport_evidence.json`). `review status --json` and `review ci --json` exit `0` only on a fresh, verified `APPROVED` result matching the repo root, worktree, fingerprint, model, host provenance, read-only requirement, and test outcome.
- **Personal defaults:** Optional `defaults.yaml` under `AG_INIT_CONFIG_DIR`, `%APPDATA%/ag-init`, or `~/.config/ag-init` provides reusable defaults with precedence `CLI > project config > personal defaults > legacy > defaults`.

```sh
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

See [docs/t3code-and-review.md](docs/t3code-and-review.md) for the transport matrix, environment variables (`AG_INIT_T3_BIN`, `AG_INIT_T3_BASE_DIR`, `AG_INIT_CODEX_BIN`), state machine, and troubleshooting steps.

## Commands

| Command | Purpose |
|---|---|
| `ag-init` / `ag-init init` | Initialize workspace using shared plan-and-apply with unique backup snapshots |
| `ag-init update` | 3-way hash merge (`base_hash`, current, incoming); preserves local edits and deletions |
| `ag-init status [--json]` | Read-only summary of runtimes, profile, T3/review settings, packages, drift, and backups |
| `ag-init doctor [--json]` | Offline checks for YAML/JSON/TOML validity, markers, duplicates, broken refs, hooks, `t3.json`, and review state (`static_status` / `live_status`) |
| `ag-init compatibility check \| sync \| verify` | Offline compatibility checks, ChangePlan repair, and independent YAML/TOML/JSON verification (`live_status: "not_run"`) |
| `ag-init backups list \| preview <id> \| restore <id>` | Manage `.ag-init-backups/` snapshots (current state backed up before restore) |
| `ag-init packages list \| install \| update \| remove` | Manage built-in and `.ag-init/packages.yaml` packages with dependency closure |
| `ag-init migrate [--dry-run] [--json]` | Consolidate legacy `.codex/skills/`, mixed-fork duplicates, and legacy `ag-kit:codex` blocks |
| `ag-init rules list \| add \| sync` | Manage `AGENTS.md` rules using persisted runtime, language, badges, and profile config |
| `ag-init measure [--json]` | Report always-loaded bytes, skill counts, duplicates, and labeled token estimates |
| `ag-init handoff` | Generate a concise session handoff document |
| `ag-init review [enable\|disable\|prepare\|record\|reconcile\|status\|history\|cancel\|ci\|hook]` | Configure, run, reconcile, record, inspect, and gate independent code reviews |
| `ag-init install` / `ag-init uninstall` / `ag-init update --self` | Manage global `ag-init` installation |

## Common Options

| Option | Behavior |
|---|---|
| `--runtime antigravity,gemini,codex` | Target one or more runtimes (`--codex` shorthand available) |
| `--profile full\|lite`, `--workflow <name>` | Select workflow profile (`full`: 13 default workflows; `lite`: 6) |
| `--language-in <lang>`, `--language-out <lang>` | Set input/output language directives written to `AGENTS.md` |
| `--badges` / `--no-badges` | Allow or prohibit decorative badges (default: prohibited) |
| `--git-policy preserve\|main-only\|branching` | Control branch-policy adaptation of upstream AG Kit memory files |
| `--exclude ag-kit\|impeccable` | Skip default packages (`--no-ag-kit` / `--no-impeccable` aliases) |
| `--include-rule <id>`, `--exclude-rule <id>`, `--rules-dir <dir>` | Customize rule selection or source directory |
| `--codex-hooks` / `--no-codex-hooks`, `--codex-mcp` / `--no-codex-mcp` | Opt-in Codex hooks and MCP entries (preserves existing entries; no secrets or global writes) |
| `--t3code` / `--no-t3code` | Opt-in root `t3.json` project actions (independent from review enablement) |
| `--skip-upstream` | Use bundled templates offline instead of fetching upstream archives |
| `--dry-run` | Side-effect-free preview (remote upstream state labeled explicitly when skipped/unknown) |

## Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success, healthy diagnostics, or fresh verified `APPROVED` review status |
| `1` | Runtime, I/O, integrity, or installation failure |
| `2` | Unresolved 3-way conflict, duplicate skill, custom legacy marker, or non-approved review status |
| `3` | Validation error (invalid config/TOML/YAML/JSON/markers, unsafe path/symlink, dependency cycle, `doctor` errors, or malformed review payload) |

## Runtime Compatibility Status

Tool versions observed on the development host: `agy 1.6.3`, `codex-cli 0.180.0`, `t3 v0.1.17`.

- **Generated files (offline-verified):** Antigravity `.agents/agents/<role>.md` specialists (20 baseline roles), `.agents/hooks.json` named `ag-init-guard` group with `.agents/hooks/ag-init-guard.mjs` wrapper, Codex `.codex/agents/<role>.toml` specialists, and one shared `.agents/skills/ag-<workflow>/SKILL.md` per selected workflow (with `agents/openai.yaml` owned separately by Codex).
- **Provider discovery:** `ag-init compatibility verify --json` and `ag-init doctor --json` parse local config, frontmatter, TOML, and hook files offline without launching providers and report `live_status: "not_run"`.
- **Live execution:** Live provider delegation (`agy`, `codex`, `t3`), live hook interception inside a running Antigravity host, and live `t3 v0.1.17` CLI JSON output keys are not executed by offline CLI commands or CI.

## Documentation

- [Architecture and Usage Guide](docs/architecture-and-usage.md)
- [T3 Code Integration and Verified Reviews](docs/t3code-and-review.md)
- [Migration and Recovery Guide](docs/migration-and-recovery.md)
- [Troubleshooting and Exit Codes](docs/troubleshooting.md)
- [Configuration Example](docs/config-example.yaml)
- [Installer Details](docs/installer-feature.md)
- [Python Packaging Guide](docs/ag-init-python-package.md)
- [Engineering Reference](docs/engineering-reference.md)
- [Architecture Plan and Progress](docs/plans/ag-init-architecture.md)
- [Runtime Compatibility Plan](runtime-compatibility.md)
- [Changelog](CHANGELOG.md)

## Development & Releases

- Matrix CI runs across Python 3.10 to 3.14 on Linux and Windows ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
- Default built-in integrations (`context7-mcp`, `gh-ci-repair`, `pr-comments`, `ticket-decomposition`) install through the declarative registry and can be excluded via `--exclude <id>` or removed with `ag-init packages remove <id>`.
- New `ag-init` / `ag-init init` runs sync `pbakaus/impeccable` from `impeccable@latest` online (`--prefer-online`, falling back to GitHub `main` then bundled templates when offline or `--skip-upstream` is passed).
- Development commits stay on `main`. Pushes, tags, releases, and publishing require explicit approval each time.
