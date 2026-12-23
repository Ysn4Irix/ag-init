# Detailed Engineering Reference (On-Demand)

Read this file only when you need the extended checklists that were moved out of always-loaded `AGENTS.md` to reduce per-session context size.

## Extended Verification Checklist
- Confirm boundary values, invalid input, failure paths, and permission checks have tests.
- Run project test, lint, typecheck, format, and build commands from `.ag-init/config.yaml` / Project Profile.
- For UI work, check keyboard navigation, focus states, responsive layout, contrast, and interactive states.
- Run `ag-init doctor` to confirm workspace configuration, TOML/YAML validity, skill deduplication, and path hygiene.

## Extended Security & Privacy Checklist
- No secrets, tokens, or credentials committed or logged; document env var names in `.env.example`.
- Reject unsafe paths (`..`, absolute paths, symlink/junction escapes) when reading or writing project files.
- Keep user-owned configs and backups intact; preview changes with `--dry-run` before mutating.

## Delegated Agents Rules
- Subagents inherit these rules and do not commit, push, tag, or modify `AGENTS.md`, `DESIGN.md`, or `.ag-init/config.yaml`.
- Only delegate when subtasks are genuinely independent; the coordinating agent verifies and integrates all outputs.

## File Locations Reference
| Artifact | Location |
|---|---|
| Root tool files | `README.md`, `AGENTS.md`, `GEMINI.md`, `CHANGELOG.md`, `DESIGN.md`, `LICENSE` |
| Project config & state | `.ag-init/config.yaml` (user-owned), `.ag-init/state.json` (generated) |
| Backups (never auto-deleted) | `.ag-init-backups/` (manage via `ag-init backups`) |
| Task plans | `docs/plans/` |
| Shared skills | `.agents/skills/` |
| Codex subagents & opt-in configs | `.codex/agents/*.toml`, `.codex/hooks.json`, `.codex/config.toml` |
