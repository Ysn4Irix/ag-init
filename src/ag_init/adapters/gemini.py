"""Gemini CLI runtime adapter (GEMINI.md + shared .agents/skills/)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from ag_init.adapters.base import RuntimeProjection

GEMINI_RUNTIME_START = "<!-- ag-init:runtime:gemini:start -->"
GEMINI_RUNTIME_END = "<!-- ag-init:runtime:gemini:end -->"


class GeminiAdapter:
    """Projects concise Gemini CLI guidance into GEMINI.md using shared .agents/ resources."""

    name = "gemini"

    def project(
        self,
        project_dir: Path,
        *,
        staged_agents_files: Dict[str, bytes],
        selected_workflows: Sequence[str],
        known_workflows: Sequence[str],
        impeccable_enabled: bool,
        ag_kit_enabled: bool,
        codex_hooks: bool = False,
        codex_mcp: bool = False,
        mcp_servers: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> RuntimeProjection:
        proj = RuntimeProjection(runtime=self.name)

        lines = [
            GEMINI_RUNTIME_START,
            "## Gemini CLI Workspace Guidance",
            "Read `AGENTS.md` for project rules, language preferences, and authorization boundaries.",
        ]
        if ag_kit_enabled:
            lines.extend([
                "- Shared skills: `.agents/skills/` (do not duplicate into `.gemini/skills/`).",
                "- Specialist roles: `.agents/agent/` (load only relevant role Markdown on demand).",
                "- Workflows: `.agents/workflows/`.",
                "- Project memory: read `.agents/memory/MEMORY.md` when starting substantial work.",
            ])
        if impeccable_enabled:
            lines.append("- Impeccable design skill: `.agents/skills/impeccable/SKILL.md` (load on demand for UI, UX critique, audit, and polish).")
        if not ag_kit_enabled and not impeccable_enabled:
            lines.append("- No toolkit packages are currently active; follow `AGENTS.md` directly.")
        lines.append(GEMINI_RUNTIME_END)

        proj.instruction_blocks["GEMINI.md"] = (
            GEMINI_RUNTIME_START,
            GEMINI_RUNTIME_END,
            "\n".join(lines),
        )

        # Detect legacy .gemini/skills/ without copying shared skills into it
        legacy_gemini_skills = project_dir / ".gemini" / "skills"
        if legacy_gemini_skills.is_dir():
            proj.warnings.append(
                "Detected legacy .gemini/skills/. Shared skills live in .agents/skills/; "
                "run `ag-init doctor` to inspect for duplicates."
            )
        return proj
