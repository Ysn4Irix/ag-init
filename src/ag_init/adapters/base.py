"""Shared runtime adapter types and frontmatter parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

import yaml


@dataclass
class RuntimeProjection:
    """Files and metadata produced by a runtime adapter for the shared ChangePlan."""

    runtime: str
    files: Dict[str, bytes] = field(default_factory=dict)  # rel_path -> bytes
    owners: Dict[str, str] = field(default_factory=dict)  # rel_path -> owner label
    instruction_blocks: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)
    # instruction_blocks maps target md rel_path (e.g. "AGENTS.md", "GEMINI.md") -> (start, end, block)
    warnings: List[str] = field(default_factory=list)
    new_workflows: List[str] = field(default_factory=list)
    generated_agents: List[str] = field(default_factory=list)
    generated_workflow_skills: List[str] = field(default_factory=list)
    hook_registration_inserted: bool = False


class RuntimeAdapter(Protocol):
    name: str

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
        ...


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse optional YAML frontmatter from Markdown text, returning (meta, body)."""
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            raw_meta = parts[1].strip()
            body = parts[2].strip()
            try:
                loaded = yaml.safe_load(raw_meta)
                if isinstance(loaded, dict):
                    return loaded, body
            except yaml.YAMLError:
                pass
    return {}, text.strip()


def extract_first_heading(body: str, fallback: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip() or fallback
    return fallback


def extract_summary_line(body: str, fallback: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("<!--") or stripped.startswith(">"):
            continue
        if stripped.startswith("-") or stripped.startswith("*"):
            continue
        return stripped[:180]
    return fallback
