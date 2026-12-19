"""Previewable migration engine for legacy 0.5.0 Codex layouts, mixed forks, and legacy markers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from ag_init.adapters.codex import (
    CODEX_RUNTIME_END,
    CODEX_RUNTIME_START,
    LEGACY_CODEX_END,
    LEGACY_CODEX_START,
    CodexAdapter,
)
from ag_init.config import (
    CONFIG_REL_PATH,
    ProjectConfig,
    detect_legacy_runtimes,
    extract_profile_from_agents_md,
    infer_project_profile,
    load_project_config,
    load_project_state,
)
from ag_init.fs_ops import (
    ApplyReport,
    ChangePlan,
    PlanEntry,
    apply_plan,
    is_link_or_junction,
    resolve_safe_path,
    sha256_bytes,
)
from ag_init.registry import scan_skill_inventory
from ag_init.runner import ANTISLOP_POINTER_END, ANTISLOP_POINTER_START

# Exact historical templates emitted by ag-init <= 0.5.0 generate_codex_ag_kit_block()
_EXACT_HISTORICAL_CODEX_BLOCKS: Tuple[Tuple[str, ...], ...] = tuple(
    (
        "## ag-kit (Codex Runtime)",
        f"This workspace uses AG Kit resources projected under `{prefix}/` for Codex CLI:",
        f"- **Core Rules**: `{prefix}/rules/core-protocol.md` and `{prefix}/rules/universal-rules.md`",
        f"- **Specialist Agents**: `{prefix}/agents/`",
        f"- **Workflows**: `{prefix}/workflows/`",
        f"- **Skills**: `{prefix}/skills/` (auto-discovered by Codex CLI)",
        f"- **Project Memory**: Read `{prefix}/memory/MEMORY.md` at session start when present",
    )
    for prefix in (".codex", ".agents")
)


def _normalize_block_lines(block_body: str) -> Tuple[str, ...]:
    return tuple(
        re.sub(r"[ \t]+", " ", line.strip())
        for line in block_body.replace("\r\n", "\n").splitlines()
        if line.strip()
    )


def _is_standard_legacy_codex_block(block_body: str) -> bool:
    """Match ONLY complete known historical boilerplate templates (whitespace-normalized).

    Custom rules, extra lines, or modified suffixes on bullet lines MUST return False so
    they are preserved byte-for-byte and surfaced as a conflict (exit 2).
    """
    normalized = _normalize_block_lines(block_body)
    return normalized in _EXACT_HISTORICAL_CODEX_BLOCKS


def _rewrite_legacy_refs_to_shared(text: str) -> str:
    """Translate known legacy .codex/* resource paths to shared .agents/* layout."""
    replacements = (
        (".codex/agents/", ".agents/agent/"),
        (".codex/agents", ".agents/agent"),
        (".codex/skills/", ".agents/skills/"),
        (".codex/rules/", ".agents/rules/"),
        (".codex/workflows/", ".agents/workflows/"),
        (".codex/memory/", ".agents/memory/"),
        (".codex/scripts/", ".agents/scripts/"),
        (".codex/schemas/", ".agents/schemas/"),
        (".codex/hooks/", ".agents/hooks/"),
    )
    updated = text
    for old, new in replacements:
        updated = updated.replace(old, new)
    return updated


def _rewrite_antislop_pointer_paths(
    md_text: str,
    planned_paths: Set[str],
    root: Path,
) -> Tuple[str, List[str], List[str]]:
    """Rewrite stale .codex/skills/antislop* paths inside <!-- antislop:start/end -->.

    Returns (updated_text, rewritten_paths, unresolved_paths).
    """
    pattern = re.compile(
        rf"({re.escape(ANTISLOP_POINTER_START)})(.*?)({re.escape(ANTISLOP_POINTER_END)})",
        re.DOTALL,
    )
    match = pattern.search(md_text)
    if not match:
        return md_text, [], []

    body = match.group(2)
    rewritten: List[str] = []
    unresolved: List[str] = []

    def _replace_ref(m: re.Match[str]) -> str:
        rel_suffix = m.group(1)  # e.g. antislop-ui/SKILL.md
        old_ref = f".codex/skills/{rel_suffix}"
        new_ref = f".agents/skills/{rel_suffix}"
        if new_ref in planned_paths or (root / new_ref).is_file():
            rewritten.append(new_ref)
            return new_ref
        unresolved.append(old_ref)
        return m.group(0)

    new_body = re.sub(r"\.codex/skills/(antislop[a-zA-Z0-9_.-]*/SKILL\.md)", _replace_ref, body)
    if new_body == body:
        return md_text, rewritten, unresolved
    updated = md_text[:match.start(2)] + new_body + md_text[match.end(2):]
    return updated, rewritten, unresolved


def _stage_legacy_codex_sources(root: Path) -> Tuple[Dict[str, bytes], Dict[str, bytes]]:
    """Read legacy .codex/{agents,workflows,memory}/*.md and existing .agents/{agent,workflows,memory}/*.md.

    Returns (staged_for_adapter, missing_shared_copies_to_add).
    """
    staged: Dict[str, bytes] = {}
    to_copy_to_agents: Dict[str, bytes] = {}

    # Prefer canonical .agents/* when already present
    for sub in ("agent", "workflows", "memory"):
        src_dir = root / ".agents" / sub
        if src_dir.is_dir() and not is_link_or_junction(src_dir):
            for md_file in sorted(src_dir.glob("*.md")):
                if is_link_or_junction(md_file):
                    continue
                rel = f".agents/{sub}/{md_file.name}"
                staged[rel] = md_file.read_bytes()

    # Fill missing entries from legacy 0.5.0 .codex/* layout
    legacy_map = (
        (".codex/agents", ".agents/agent"),
        (".codex/workflows", ".agents/workflows"),
        (".codex/memory", ".agents/memory"),
    )
    for old_sub, new_sub in legacy_map:
        old_dir = root / Path(*old_sub.split("/"))
        if not old_dir.is_dir() or is_link_or_junction(old_dir):
            continue
        for md_file in sorted(old_dir.glob("*.md")):
            if is_link_or_junction(md_file):
                continue
            target_rel = f"{new_sub}/{md_file.name}"
            if target_rel in staged:
                continue
            raw_text = md_file.read_text(encoding="utf-8", errors="replace")
            translated = _rewrite_legacy_refs_to_shared(raw_text).encode("utf-8")
            staged[target_rel] = translated
            to_copy_to_agents[target_rel] = translated

    return staged, to_copy_to_agents


def build_migration_plan(project_dir: Path) -> ChangePlan:
    """Inspect a legacy or mixed-fork project and build a safe, previewable migration ChangePlan."""
    root = project_dir.resolve()
    plan = ChangePlan(root=root, reason="migrate-legacy")

    existing_cfg = load_project_config(root)
    cfg = existing_cfg if existing_cfg is not None else ProjectConfig(runtimes=detect_legacy_runtimes(root))
    if "codex" not in cfg.runtimes and (
        (root / ".codex").is_dir()
        or (
            (root / "AGENTS.md").is_file()
            and LEGACY_CODEX_START in (root / "AGENTS.md").read_text(encoding="utf-8", errors="replace")
        )
    ):
        cfg.runtimes.append("codex")

    planned_paths: Set[str] = set()

    # 1. Consolidate legacy .codex/skills/ -> shared .agents/skills/ (recursive & link-safe)
    legacy_codex_skills = root / ".codex" / "skills"
    if legacy_codex_skills.is_dir() and not is_link_or_junction(legacy_codex_skills):
        for dirpath, dirnames, filenames in os.walk(legacy_codex_skills, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not is_link_or_junction(cur / d))
            for fname in sorted(filenames):
                src_file = cur / fname
                if is_link_or_junction(src_file) or not src_file.is_file():
                    continue
                rel_inside = src_file.relative_to(legacy_codex_skills).as_posix()
                src_rel = f".codex/skills/{rel_inside}"
                dest_rel = f".agents/skills/{rel_inside}"
                src_bytes = src_file.read_bytes()
                dest_file = resolve_safe_path(root, dest_rel)

                if not dest_file.exists():
                    plan.entries.append(
                        PlanEntry(
                            rel_path=dest_rel,
                            action="add",
                            reason=f"Move legacy skill file from {src_rel} to shared .agents/skills/",
                            owner="migrate",
                            content=src_bytes,
                        )
                    )
                    planned_paths.add(dest_rel)
                    plan.entries.append(
                        PlanEntry(
                            rel_path=src_rel,
                            action="remove",
                            reason=f"Deduplicated after moving to {dest_rel}",
                            owner="migrate",
                        )
                    )
                else:
                    dest_bytes = dest_file.read_bytes()
                    if sha256_bytes(src_bytes) == sha256_bytes(dest_bytes):
                        planned_paths.add(dest_rel)
                        plan.entries.append(
                            PlanEntry(
                                rel_path=src_rel,
                                action="remove",
                                reason=f"Exact duplicate of shared {dest_rel}",
                                owner="migrate",
                            )
                        )
                    else:
                        plan.entries.append(
                            PlanEntry(
                                rel_path=src_rel,
                                action="conflict",
                                reason=f"Differs from shared {dest_rel}; both preserved for manual review.",
                                owner="migrate",
                            )
                        )

    # 2. Stage legacy 0.5.0 .codex/{agents,workflows,memory} sources -> canonical .agents/*
    staged_sources, missing_shared_copies = _stage_legacy_codex_sources(root)
    for rel_path, data in sorted(missing_shared_copies.items()):
        dest = resolve_safe_path(root, rel_path)
        if not dest.exists():
            plan.entries.append(
                PlanEntry(
                    rel_path=rel_path,
                    action="add",
                    reason="Stage legacy 0.5.0 role/workflow/memory into shared .agents/ layout",
                    owner="migrate",
                    content=data,
                )
            )
            planned_paths.add(rel_path)

    # Track already-existing shared skill files so Antislop link rewriting sees them accurately
    if (root / ".agents" / "skills").is_dir():
        for item in scan_skill_inventory({".agents/skills": root / ".agents" / "skills"})["entries"]:
            planned_paths.add(item["skill_md"])

    # 3. Generate native Codex TOMLs & explicit workflow skills from staged sources
    agents_md_path = root / "AGENTS.md"
    existing_md = agents_md_path.read_text(encoding="utf-8") if agents_md_path.is_file() else ""
    if existing_cfg is None:
        extracted = extract_profile_from_agents_md(agents_md_path)
        if extracted is not None:
            cfg.project_profile.merge_missing_from(extracted)
        cfg.project_profile.merge_missing_from(infer_project_profile(root))

    state = load_project_state(root)
    codex_block: Optional[str] = None
    if "codex" in cfg.runtimes:
        adapter = CodexAdapter()
        proj = adapter.project(
            root,
            staged_agents_files=staged_sources,
            selected_workflows=cfg.effective_workflows(),
            known_workflows=state.known_workflows,
            antislop_enabled="antislop-ai" not in cfg.excluded_packages,
            ag_kit_enabled="ag-kit" not in cfg.excluded_packages,
            codex_hooks=cfg.codex_hooks,
            codex_mcp=cfg.codex_mcp,
        )
        plan.warnings.extend(proj.warnings)
        for rel_path, data in sorted(proj.files.items()):
            dest = resolve_safe_path(root, rel_path)
            if dest.is_file():
                if sha256_bytes(dest.read_bytes()) == sha256_bytes(data):
                    plan.entries.append(PlanEntry(rel_path=rel_path, action="noop", reason="Up to date"))
                else:
                    plan.entries.append(
                        PlanEntry(
                            rel_path=rel_path,
                            action="preserve_legacy",
                            reason="Existing file differs; preserved during migration",
                        )
                    )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path=rel_path,
                        action="add",
                        reason="Generated native Codex artifact",
                        owner="codex-adapter",
                        content=data,
                    )
                )
                planned_paths.add(rel_path)
        if "AGENTS.md" in proj.instruction_blocks:
            _, _, codex_block = proj.instruction_blocks["AGENTS.md"]

    # 4. Update AGENTS.md safely: strict historical legacy marker check + Antislop path rewrite
    if existing_md:
        working_md = existing_md
        agents_md_reasons: List[str] = []
        agents_md_conflict: Optional[str] = None

        if LEGACY_CODEX_START in working_md:
            pattern = re.compile(
                rf"{re.escape(LEGACY_CODEX_START)}(.*?){re.escape(LEGACY_CODEX_END)}",
                re.DOTALL,
            )
            match = pattern.search(working_md)
            if match:
                legacy_body = match.group(1)
                if _is_standard_legacy_codex_block(legacy_body) and codex_block is not None:
                    if CODEX_RUNTIME_START in working_md:
                        working_md = (working_md[:match.start()] + working_md[match.end():]).strip() + "\n"
                        agents_md_reasons.append("Removed duplicate historical ag-kit:codex block")
                    else:
                        working_md = (
                            working_md[:match.start()] + codex_block + working_md[match.end():]
                        ).strip() + "\n"
                        agents_md_reasons.append(
                            "Migrated historical ag-kit:codex block to ag-init:runtime:codex"
                        )
                else:
                    agents_md_conflict = (
                        "Legacy ag-kit:codex block does not match a known historical template; "
                        "preserved byte-for-byte for manual review."
                    )
            else:
                agents_md_conflict = "Malformed legacy ag-kit:codex start marker without matching end marker."

        # Rewrite stale Antislop .codex/skills/antislop* links inside <!-- antislop:start/end -->
        working_md, rewritten_as, unresolved_as = _rewrite_antislop_pointer_paths(
            working_md, planned_paths, root
        )
        if rewritten_as:
            agents_md_reasons.append(
                f"Updated {len(rewritten_as)} Antislop pointer path(s) to .agents/skills/"
            )
        if unresolved_as:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="conflict",
                    reason=(
                        "Unresolved Antislop pointer reference(s) after migration: "
                        + ", ".join(unresolved_as)
                    ),
                    owner="migrate",
                )
            )

        if agents_md_conflict is not None:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="conflict",
                    reason=agents_md_conflict,
                    owner="migrate",
                )
            )
        elif working_md != existing_md:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="update",
                    reason="; ".join(agents_md_reasons) or "Updated managed references",
                    owner="migrate",
                    content=working_md.encode("utf-8"),
                )
            )

    # 5. Surface any remaining recursive duplicate skills in the workspace as conflicts
    skill_roots = {
        label: root / label
        for label in (".agents/skills", ".codex/skills", ".gemini/skills")
        if (root / label).is_dir()
    }
    if skill_roots:
        removed_paths = {e.rel_path for e in plan.entries if e.action == "remove"}
        inv = scan_skill_inventory(skill_roots)
        remaining_by_name: Dict[str, List[str]] = {}
        for item in inv["entries"]:
            if item["skill_md"] in removed_paths:
                continue
            remaining_by_name.setdefault(item["name"], []).append(item["location"])
        for skill_name, locs in sorted(remaining_by_name.items()):
            if len(locs) > 1:
                already_flagged = any(
                    e.is_conflict and any(e.rel_path.startswith(loc + "/") for loc in locs)
                    for e in plan.entries
                )
                if not already_flagged:
                    plan.entries.append(
                        PlanEntry(
                            rel_path=f"{locs[0]}/SKILL.md",
                            action="conflict",
                            reason=(
                                f"Duplicate skill '{skill_name}' remains across: {', '.join(sorted(locs))}."
                            ),
                            owner="migrate",
                        )
                    )

    # 6. Ensure .ag-init/config.yaml exists with migrated metadata
    if existing_cfg is None:
        plan.entries.append(
            PlanEntry(
                rel_path=CONFIG_REL_PATH,
                action="add",
                reason="Create versioned .ag-init/config.yaml from detected legacy layout",
                owner="migrate",
                content=cfg.to_yaml().encode("utf-8"),
            )
        )

    return plan


def run_migration(project_dir: Path, *, dry_run: bool = False) -> ApplyReport:
    """Preview or apply legacy workspace migration via the shared plan-and-apply path."""
    plan = build_migration_plan(project_dir)
    return apply_plan(plan, dry_run=dry_run)
