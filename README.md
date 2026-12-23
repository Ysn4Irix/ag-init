# ag-init

Single CLI to install, update, validate, migrate, and restore project-local AI tooling for **Google Antigravity**, **Gemini CLI**, and **OpenAI Codex**. Keeps upstream **AG Kit** and **Antislop** independently updatable with a single shared `.agents/skills/` tree.

## Quick Start

```bash
# Initialize Antigravity workspace (default)
uvx ag-init --path ./my-project

# Initialize for OpenAI Codex (shared .agents/skills/, 20 .codex/agents/*.toml, 13 explicit $ag-* skills)
uvx ag-init --path ./my-project --codex

# Initialize for multiple runtimes without duplicating skills
uvx ag-init --path ./my-project --runtime antigravity,gemini,codex

# Offline deterministic preview / init using bundled templates
uvx ag-init --path ./my-project --skip-upstream --dry-run
```

## Key Commands

| Command | Purpose |
|---|---|
| `ag-init` / `ag-init init` | Initialize workspace using shared plan-and-apply with unique backup snapshots |
| `ag-init update` | 3-way hash merge (`base_hash`, current, incoming); preserves local edits & deletions |
| `ag-init status [--json]` | Read-only summary of runtimes, profile, packages, local drift, and backups |
| `ag-init doctor [--json]` | Read-only checks for YAML/JSON/TOML validity, markers, duplicates, broken refs, missing adapters |
| `ag-init backups list \| preview <id> \| restore <id>` | Manage preserved `.ag-init-backups/` snapshots (current state backed up before restore) |
| `ag-init packages list \| install \| update \| remove` | Manage declarative built-in and `.ag-init/packages.yaml` packages with dependency closure |
| `ag-init migrate [--dry-run] [--json]` | Consolidate legacy `.codex/skills/`, mixed-fork duplicates, and legacy `ag-kit:codex` blocks |
| `ag-init rules list \| add \| sync` | Manage `AGENTS.md` rules using persisted runtime, language, badges, and profile config |
| `ag-init measure [--json]` | Report always-loaded bytes, skill counts, duplicates, and labeled token estimates |
| `ag-init handoff` | Generate a concise session handoff document |
| `ag-init review [enable\|disable\|prepare\|record\|status\|history\|cancel\|ci]` | Opt-in independent code review coordination (`t3code` & `native` modes) |
| `ag-init install` / `ag-init uninstall` / `ag-init update --self` | Manage global `ag-init` installation |

## Common Options

- `--runtime antigravity,gemini,codex` (or `--codex` shorthand)
- `--profile full|lite` and `--workflow <name>`
- `--language-in <lang>` / `--language-out <lang>`
- `--badges` / `--no-badges` (default: prohibit decorative badges)
- `--git-policy preserve|main-only|branching`
- `--exclude ag-kit|antislop-ai` (or `--no-ag-kit` / `--no-antislop`)
- `--include-rule <id>` / `--exclude-rule <id>` / `--rules-dir <dir>`
- `--codex-hooks` / `--codex-mcp` (opt-in; preserves existing entries; no secrets or global writes)
- `--t3code` / `--no-t3code` (opt-in root `t3.json` project actions; independent from review enablement)
- `--skip-upstream` (use bundled templates offline)
- `--dry-run` (side-effect free preview; unknown remote upstream state labeled explicitly)

## Exit Codes

- `0`: Success / healthy
- `1`: Runtime, I/O, integrity, or installation failure
- `2`: Unresolved 3-way conflict, duplicate skill, or custom legacy marker
- `3`: Validation error (invalid config/TOML/YAML/JSON/markers, unsafe path/symlink, dependency cycle, `doctor` errors)

## Documentation

- [Architecture & Usage Guide](docs/architecture-and-usage.md)
- [Migration & Recovery Guide](docs/migration-and-recovery.md)
- [Troubleshooting & Exit Codes](docs/troubleshooting.md)
- [T3 Code Integration & Verified Reviews](docs/t3code-and-review.md)
- [Configuration Example](docs/config-example.yaml)
- [Changelog](CHANGELOG.md)
- [Progress Tracker](docs/plans/ag-init-architecture.md)

## CI/CD & Releases

- Matrix CI runs across Python 3.10–3.14 on Linux and Windows ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
- Optional integrations (`playwright-cli`, `context7-mcp`, `gh-ci-repair`, `pr-comments`, `ticket-decomposition`) are opt-in via the declarative registry and never auto-installed on your machine.
- Local commits are made on `main`; pushes, tags, releases, and publishing always require explicit user authorization.
