# Troubleshooting

## CLI Exit Codes

| Code | Meaning | Typical Cause |
|---|---|---|
| `0` | Success | Operation completed cleanly or `doctor` found no errors/conflicts. |
| `1` | Runtime / I/O error | Package stage failed, integrity mismatch, backup missing, or write rolled back. |
| `2` | Unresolved conflict | 3-way merge conflict, differing legacy file, duplicate skills, or legacy marker with custom text. |
| `3` | Validation error | Invalid YAML/JSON/TOML, malformed/duplicate markers, unsafe path/symlink, dependency cycle, or `doctor` errors. |

## Common Issues

### 1. Duplicate Skills Across `.agents/skills/` and `.codex/skills/`
Run `ag-init doctor` to list every collision, then `ag-init migrate --dry-run` to preview deduplication into the single shared `.agents/skills/` directory. Differing copies are never overwritten silently.

### 2. Marker Validation Errors in `AGENTS.md` or `GEMINI.md`
`ag-init` refuses to write if managed comment markers (`<!-- ag-init:rule:... -->`, `<!-- ag-init:runtime:... -->`, `<!-- antislop:... -->`) are duplicated, unclosed, orphaned, or overlapping outside fenced code blocks. Open the file, fix the flagged line number, and re-run `ag-init doctor`.

### 3. Node.js / `npx` Unavailable or Offline Machine
`ag-init` degrades gracefully when Node.js/npx is missing or offline:
- Pass `--skip-upstream` to use bundled templates predictably with zero network calls.
- When live upstream is enabled and fails, `ag-init` falls back from `npm`/`npx` → GitHub archive → bundled templates, recording the exact source used in `.ag-init/state.json`.
- A newer installed SemVer package is never silently downgraded by an older bundled template.

### 4. `codex` CLI Not Installed Locally
`ag-init` generates and statically validates `.codex/agents/*.toml`, `.agents/skills/ag-<workflow>/agents/openai.yaml`, `.codex/hooks.json`, and `.codex/config.toml` without requiring the `codex` binary. Live Codex discovery can only be verified on a machine where `codex` is installed.

### 5. Integrity Mismatch or Unsafe Archive Entry
Tarball entries containing symlinks, hardlinks, device nodes, absolute paths, or `..` traversal are rejected before writing anything to the workspace, leaving existing files untouched. Check the registry's `integrity: sha256:...` value or the upstream archive source.

### 6. Custom `project_profile` Values Overwritten?
Edit `project_profile:` directly in `.ag-init/config.yaml`. Filled-in values are treated as user data and preserved across `init`, `update`, and `rules sync`. Only blank or `TBD` fields are filled from reliable repository evidence (and `ag-init` never assumes Windows/PowerShell).
