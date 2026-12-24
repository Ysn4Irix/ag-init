"""Shared dynamic AG Kit catalog: agents, workflows, skills, and dependency validation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ag_init.adapters.base import extract_summary_line, parse_frontmatter
from ag_init.fs_ops import PathSafetyError, normalize_rel_path, sha256_bytes


def slugify_name(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.strip().lower()).strip("-")


def normalize_csv_or_list(raw: Any) -> List[str]:
    """Normalize comma-separated strings or YAML lists into a deduplicated ordered list."""
    items: List[str] = []
    if raw is None:
        return items
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = [str(raw)]
    seen: Set[str] = set()
    for part in parts:
        cleaned = str(part).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return items


@dataclass
class AgentRoleEntry:
    slug: str
    rel_path: str
    description: str
    tools: List[str] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    model: str = "inherit"
    version: str = ""
    sha256: str = ""
    raw_bytes: bytes = b""
    warnings: List[str] = field(default_factory=list)


@dataclass
class WorkflowEntry:
    slug: str
    rel_path: str
    description: str
    version: str = ""
    requires_agents: List[str] = field(default_factory=list)
    requires_skills: List[str] = field(default_factory=list)
    artifact_outputs: List[str] = field(default_factory=list)
    sha256: str = ""
    raw_bytes: bytes = b""
    warnings: List[str] = field(default_factory=list)


@dataclass
class KitCatalog:
    agents: List[AgentRoleEntry] = field(default_factory=list)
    workflows: List[WorkflowEntry] = field(default_factory=list)
    skill_names: Set[str] = field(default_factory=set)
    has_memory: bool = False
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def agent_map(self) -> Dict[str, AgentRoleEntry]:
        return {a.slug: a for a in self.agents}

    def workflow_map(self) -> Dict[str, WorkflowEntry]:
        return {w.slug: w for w in self.workflows}


def collect_effective_agents_files(
    project_dir: Path,
    staged_agents_files: Dict[str, bytes],
    *,
    ag_kit_enabled: bool,
) -> Dict[str, bytes]:
    """Build effective source map preferring staged files and falling back to installed `.agents/`."""
    effective: Dict[str, bytes] = {}
    if ag_kit_enabled:
        if staged_agents_files:
            effective = dict(staged_agents_files)
        else:
            agents_dir = project_dir / ".agents"
            if agents_dir.is_dir():
                for sub in ("agent", "workflows", "memory"):
                    sub_dir = agents_dir / sub
                    if sub_dir.is_dir():
                        for md_file in sorted(sub_dir.glob("*.md")):
                            rel = md_file.relative_to(project_dir).as_posix()
                            try:
                                effective[rel] = md_file.read_bytes()
                            except OSError:
                                pass
    return effective


def _is_ignored_role_or_workflow_stem(stem: str) -> bool:
    low = stem.strip().lower()
    return low in ("readme", "example", "examples", "template") or low.startswith("_")


def build_kit_catalog(
    project_dir: Path,
    effective_agents_files: Dict[str, bytes],
    *,
    extra_skill_names: Optional[Sequence[str]] = None,
) -> KitCatalog:
    """Build a deterministic, validated inventory of AG Kit roles, workflows, and skills."""
    catalog = KitCatalog()
    catalog.has_memory = any(p == ".agents/memory/MEMORY.md" for p in effective_agents_files) or (
        project_dir / ".agents" / "memory" / "MEMORY.md"
    ).is_file()

    # Collect known skills from effective files, extra names, and on-disk `.agents/skills/`
    skill_names: Set[str] = set(extra_skill_names or ())
    for rel in effective_agents_files:
        parts = rel.replace("\\", "/").split("/")
        if len(parts) >= 4 and parts[0] == ".agents" and parts[1] == "skills" and parts[-1] == "SKILL.md":
            skill_names.add(parts[2])
    on_disk_skills = project_dir / ".agents" / "skills"
    if on_disk_skills.is_dir():
        for child in sorted(on_disk_skills.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                skill_names.add(child.name)
    catalog.skill_names = skill_names

    seen_agent_cases: Dict[str, str] = {}
    seen_workflow_cases: Dict[str, str] = {}

    for raw_rel in sorted(effective_agents_files):
        try:
            rel = normalize_rel_path(raw_rel)
        except PathSafetyError as exc:
            catalog.errors.append(f"Unsafe path in kit inventory '{raw_rel}': {exc}")
            continue
        parts = rel.split("/")
        if len(parts) != 3 or parts[0] != ".agents" or not parts[2].endswith(".md"):
            continue

        stem = Path(parts[2]).stem
        if _is_ignored_role_or_workflow_stem(stem):
            continue

        raw_bytes = effective_agents_files[raw_rel]
        text = raw_bytes.decode("utf-8", errors="replace")
        meta, body = parse_frontmatter(text)
        digest = sha256_bytes(raw_bytes)

        if parts[1] == "agent":
            slug = slugify_name(str(meta.get("name") or stem))
            case_key = slug.lower()
            if case_key in seen_agent_cases:
                catalog.errors.append(
                    f"Duplicate/case-colliding specialist role '{slug}' in '{rel}' "
                    f"(conflicts with '{seen_agent_cases[case_key]}')."
                )
                continue
            seen_agent_cases[case_key] = rel
            desc = " ".join(
                str(meta.get("description") or extract_summary_line(body, f"AG Kit {slug.replace('-', ' ')} specialist.")).split()
            )[:240]
            role = AgentRoleEntry(
                slug=slug,
                rel_path=rel,
                description=desc,
                tools=normalize_csv_or_list(meta.get("tools")),
                skills=normalize_csv_or_list(meta.get("skills")),
                model=str(meta.get("model") or "inherit").strip() or "inherit",
                version=str(meta.get("version") or "").strip(),
                sha256=digest,
                raw_bytes=raw_bytes,
            )
            if not meta:
                role.warnings.append(f"Role '{rel}' is missing YAML frontmatter; used fallback metadata.")
            catalog.agents.append(role)

        elif parts[1] == "workflows":
            slug = slugify_name(str(meta.get("name") or stem))
            case_key = slug.lower()
            if case_key in seen_workflow_cases:
                catalog.errors.append(
                    f"Duplicate/case-colliding workflow '{slug}' in '{rel}' "
                    f"(conflicts with '{seen_workflow_cases[case_key]}')."
                )
                continue
            seen_workflow_cases[case_key] = rel
            desc = " ".join(
                str(meta.get("description") or extract_summary_line(body, f"Run the AG Kit '{slug}' workflow.")).split()
            )[:240]
            wf = WorkflowEntry(
                slug=slug,
                rel_path=rel,
                description=desc,
                version=str(meta.get("version") or "").strip(),
                requires_agents=[slugify_name(a) for a in normalize_csv_or_list(meta.get("requires_agents"))],
                requires_skills=normalize_csv_or_list(meta.get("requires_skills")),
                artifact_outputs=normalize_csv_or_list(meta.get("artifact_outputs")),
                sha256=digest,
                raw_bytes=raw_bytes,
            )
            catalog.workflows.append(wf)

    catalog.agents.sort(key=lambda a: a.slug)
    catalog.workflows.sort(key=lambda w: w.slug)

    # Validate unresolved skill/agent dependencies by source file
    known_agent_slugs = {a.slug for a in catalog.agents}
    for role in catalog.agents:
        for sk in role.skills:
            if sk not in catalog.skill_names:
                msg = f"Unresolved skill dependency '{sk}' declared in role '{role.rel_path}'."
                role.warnings.append(msg)
                catalog.warnings.append(msg)
    for wf in catalog.workflows:
        for ag in wf.requires_agents:
            if ag not in known_agent_slugs:
                msg = f"Unresolved agent dependency '{ag}' declared in workflow '{wf.rel_path}'."
                wf.warnings.append(msg)
                catalog.warnings.append(msg)
        for sk in wf.requires_skills:
            if sk not in catalog.skill_names:
                msg = f"Unresolved skill dependency '{sk}' declared in workflow '{wf.rel_path}'."
                wf.warnings.append(msg)
                catalog.warnings.append(msg)

    return catalog
