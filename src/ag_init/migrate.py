"""Previewable migration engine for legacy .codex/skills/, mixed forks, and legacy markers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional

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
    resolve_safe_path,
    sha256_bytes,
)

_KNOWN_LEGACY_CODEX_LINES = (
    "## ag-kit (codex runtime)",
    "this workspace uses ag kit resources projected under",
    "- **core rules**:",
    "- **specialist agents**:",
    "- **workflows**:",
    "- **skills**:",
    "- **project memory**:",
    "codex",
    "ag-kit",
)


def _is_standard_legacy_codex_block(block_body: str) -> bool:
    """Return True if a legacy ag-kit:codex block appears to be standard boilerplate only."""
    for raw_line in block_body.splitlines():
        line = raw_line.strip().lower()
        if not line:
            continue
        if not any(line.startswith(prefix) or prefix in line for prefix in _KNOWN_LEGACY_CODEX_LINES):
            return False
    return True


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

    # 1. Consolidate legacy .codex/skills/ -> shared .agents/skills/
    legacy_codex_skills = root / ".codex" / "skills"
    shared_skills = root / ".agents" / "skills"
    if legacy_codex_skills.is_dir():
        for skill_dir in sorted(legacy_codex_skills.iterdir()):
            if not skill_dir.is_dir():
                continue
            dest_skill_dir = shared_skills / skill_dir.name
            for dirpath, _dirnames, filenames in os.walk(skill_dir):
                for fname in sorted(filenames):
                    src_file = Path(dirpath) / fname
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
                                    reason=(
                                        f"Differs from shared {dest_rel}; both preserved for manual review."
                                    ),
                                    owner="migrate",
                                )
                            )

    # 2. Detect and migrate legacy ag-kit:codex block + generate native Codex artifacts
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
            staged_agents_files={},
            selected_workflows=cfg.effective_workflows(),
            known_workflows=state.known_workflows,
            antislop_enabled="antislop-ai" not in cfg.excluded_packages,
            ag_kit_enabled="ag-kit" not in cfg.excluded_packages,
            codex_hooks=cfg.codex_hooks,
            codex_mcp=cfg.codex_mcp,
        )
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
        if "AGENTS.md" in proj.instruction_blocks:
            _, _, codex_block = proj.instruction_blocks["AGENTS.md"]

    if existing_md and LEGACY_CODEX_START in existing_md:
        pattern = re.compile(
            rf"{re.escape(LEGACY_CODEX_START)}(.*?){re.escape(LEGACY_CODEX_END)}",
            re.DOTALL,
        )
        match = pattern.search(existing_md)
        if match:
            legacy_body = match.group(1)
            if _is_standard_legacy_codex_block(legacy_body) and codex_block is not None:
                # Replace legacy boilerplate block with single-owner runtime block
                if CODEX_RUNTIME_START in existing_md:
                    # Remove legacy duplicate only
                    new_md = (existing_md[:match.start()] + existing_md[match.end():]).strip() + "\n"
                else:
                    new_md = (
                        existing_md[:match.start()] + codex_block + existing_md[match.end():]
                    ).strip() + "\n"
                plan.entries.append(
                    PlanEntry(
                        rel_path="AGENTS.md",
                        action="update",
                        reason="Migrated legacy ag-kit:codex block to single-owner ag-init:runtime:codex",
                        owner="migrate",
                        content=new_md.encode("utf-8"),
                    )
                )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path="AGENTS.md",
                        action="conflict",
                        reason=(
                            "Legacy ag-kit:codex block contains custom/unrecognized content; "
                            "preserved untouched for manual review."
                        ),
                        owner="migrate",
                    )
                )
        else:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="conflict",
                    reason="Malformed legacy ag-kit:codex start marker without matching end marker.",
                    owner="migrate",
                )
            )

    # 3. Ensure .ag-init/config.yaml exists with migrated metadata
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
