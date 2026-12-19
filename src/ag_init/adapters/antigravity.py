"""Antigravity runtime adapter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from ag_init.adapters.base import RuntimeProjection


class AntigravityAdapter:
    """Antigravity natively discovers .agents/ and AGENTS.md with shared .agents/skills/."""

    name = "antigravity"

    def project(
        self,
        project_dir: Path,
        *,
        staged_agents_files: Dict[str, bytes],
        selected_workflows: Sequence[str],
        known_workflows: Sequence[str],
        antislop_enabled: bool,
        ag_kit_enabled: bool,
        codex_hooks: bool = False,
        codex_mcp: bool = False,
        mcp_servers: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> RuntimeProjection:
        # Antigravity consumes .agents/ directly (populated by the shared package staging step).
        return RuntimeProjection(runtime=self.name)
