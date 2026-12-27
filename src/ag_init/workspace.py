"""Shared plan-and-apply workspace orchestrator used by init, update, and packages commands."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ag_init.adapters import get_adapter
from ag_init.config import (
    CONFIG_REL_PATH,
    STATE_REL_PATH,
    InstalledPackageState,
    ProjectConfig,
    ProjectState,
    load_project_state,
    recover_codex_hook_ownership,
)
from ag_init.fs_ops import (
    ApplyReport,
    ChangePlan,
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_VALIDATION,
    MarkerValidationError,
    PathSafetyError,
    PlanEntry,
    apply_plan,
    classify_three_way,
    resolve_safe_path,
    sha256_bytes,
)
from ag_init.hygiene import compute_gitignore_update
from ag_init.registry import PackageRegistry, PackageSpec, RegistryError, normalize_package_id
from ag_init.rules_merger import RuleRegistry, build_merged_markdown, remove_marked_block_text
from ag_init.runner import (
    ANTISLOP_POINTER_END,
    ANTISLOP_POINTER_START,
    SKILL_LINES,
    StagedPackage,
    check_prerequisites,
    rewrite_main_branch_memory_bytes,
    stage_ag_kit,
    stage_builtin_or_local_skill,
    stage_impeccable,
)

ENGINEERING_REFERENCE_REL = "docs/engineering-reference.md"


_KNOWN_ANTISLOP_POINTER_LINES = {
    "## antislop",
    # antislop-ai 3.x boilerplate
    "For UI, copy, people, mobile layout, or code comments work, read these installed skill files directly (use these paths even if a same-named global skill exists):",
    'Before starting, follow the core\'s "Two Usage Modes" section in strict order: explicit session instruction first, then global preference, then ask. A session instruction always wins. For a resolved mode, say `antislop active: <mode> (session override).` or `antislop active: <mode> (global preference).` once before presenting findings or making edits, using the actual mode and source. Acknowledging the user\'s request without naming the source does not replace this notice.',
    # antislop-ai 4.x boilerplate
    "For UI, copy, people, mobile layout, code comments, or a pixel clone from a reference, read these installed skill files directly (use these paths even if a same-named global skill exists):",
    'Before starting UI, web, copy, or code comment work, follow the core\'s "Two Usage Modes" section in strict order: explicit session instruction first, then global preference, then ask. A session instruction always wins. For a resolved mode, say `antislop active: <mode> (session override).` or `antislop active: <mode> (global preference).` once before presenting findings or making edits, using the actual mode and source. Acknowledging the user\'s request without naming the source does not replace this notice. For a task with no UI, copy, interface, or comment surface, do not load or apply antislop and do not ask the mode question.',
    # Shared across 3.x and 4.x
    "Only an explicit choice of antislop during or after selects a session mode. A request to review, audit, or avoid file edits does not select a mode; read the global preference in that case. Another skill's mode does not select antislop's mode.",
    "If the mode is unresolved, ask during/after and end the response; wait for the answer before any UI review, planning, or concept. For read-only tasks, put the active-mode notice only at the start of the final answer, never in progress messages. For editing tasks, announce before the first edit and omit it from the final answer.",
    "To update antislop later: `npx antislop-ai --update`, or run `npx antislop-ai` and pick Overwrite them.",
}


_KNOWN_ANTISLOP_SKILL_LABELS: Dict[str, str] = {
    **SKILL_LINES,
    "antislop-pixel": "Pixel clone or measured design spec: `antislop-pixel`",
}
_KNOWN_ANTISLOP_SKILL_LINES = {
    f"- {label}: `{prefix}/skills/{skill_name}/SKILL.md`"
    for skill_name, label in _KNOWN_ANTISLOP_SKILL_LABELS.items()
    for prefix in (".agents", ".codex")
} | {
    f"- Core filter, UI, copy, or code comments: `antislop`: `{prefix}/skills/antislop/SKILL.md`"
    for prefix in (".agents", ".codex")
}


def _is_known_antislop_pointer_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped in _KNOWN_ANTISLOP_POINTER_LINES:
        return True
    return stripped in _KNOWN_ANTISLOP_SKILL_LINES


def _find_unfenced_antislop_block(md_text: str) -> Optional[Tuple[int, int, str, str, str]]:
    """Locate the first <!-- antislop:start/end --> block outside fenced code blocks."""
    import re

    fence_re = re.compile(r"^\s*(`{3,}|~{3,})")
    marker_re = re.compile(r"<!--\s*antislop:(start|end)\s*-->")

    in_fence = False
    fence_char = ""
    fence_len = 0
    start_span: Optional[Tuple[int, int, str]] = None
    offset = 0

    for line in md_text.splitlines(keepends=True):
        fence_match = fence_re.match(line)
        if fence_match:
            token = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = token[0]
                fence_len = len(token)
            elif token[0] == fence_char and len(token) >= fence_len:
                in_fence = False
            offset += len(line)
            continue
        if not in_fence:
            for m in marker_re.finditer(line):
                kind = m.group(1)
                abs_start = offset + m.start()
                abs_end = offset + m.end()
                if kind == "start" and start_span is None:
                    start_span = (abs_start, abs_end, m.group(0))
                elif kind == "end" and start_span is not None:
                    body = md_text[start_span[1]:abs_start]
                    return start_span[0], abs_end, start_span[2], body, m.group(0)
        offset += len(line)
    return None


def _strip_span_with_surrounding_newlines(md_text: str, start_idx: int, end_idx: int) -> str:
    """Remove md_text[start_idx:end_idx] along with adjacent blank lines cleanly."""
    while start_idx > 0 and md_text[start_idx - 1] in ("\n", "\r"):
        start_idx -= 1
    while end_idx < len(md_text) and md_text[end_idx] in ("\n", "\r"):
        end_idx += 1
    before = md_text[:start_idx]
    after = md_text[end_idx:]
    if before and after:
        cleaned = f"{before}\n\n{after}".strip()
    else:
        cleaned = f"{before}{after}".strip()
    return cleaned + "\n" if cleaned else ""


def _reconcile_antislop_pointer_block(
    md_text: str,
    root: Path,
    *,
    removed_paths: set[str],
) -> tuple[str, list[str]]:
    """Retire legacy <!-- antislop:start/end --> block ONLY if it matches known 3.x/4.x templates.

    Ignores fenced code examples, preserves custom project instructions inside or outside markers,
    never emits empty marker pairs, and returns (updated_text, warnings).
    """
    import re

    found = _find_unfenced_antislop_block(md_text)
    if not found:
        return md_text, []

    blk_start, blk_end, start_marker, body, end_marker = found
    has_custom_lines = any(not _is_known_antislop_pointer_line(ln) for ln in body.splitlines())
    refs = re.findall(r"`(\.(?:agents|codex)/skills/antislop[a-zA-Z0-9_.-]*/SKILL\.md)`", body)
    if not body.strip() or (not refs and not has_custom_lines):
        return _strip_span_with_surrounding_newlines(md_text, blk_start, blk_end), []
    if not refs:
        return md_text, []

    def _still_exists(rel: str) -> bool:
        return rel not in removed_paths and (root / rel).is_file()

    surviving = [r for r in refs if _still_exists(r)]
    warnings: list[str] = []

    if not surviving and not has_custom_lines:
        return _strip_span_with_surrounding_newlines(md_text, blk_start, blk_end), warnings

    if len(surviving) == len(refs):
        warnings.append(
            "Legacy <!-- antislop:start/end --> block in AGENTS.md was retained because referenced "
            f"skill file(s) still exist on disk ({', '.join(surviving[:4])}"
            + (f", +{len(surviving) - 4} more" if len(surviving) > 4 else "")
            + ")."
        )
        return md_text, warnings

    missing_set = {r for r in refs if not _still_exists(r)}
    kept_lines: list[str] = []
    stale_in_custom: list[str] = []
    for line in body.splitlines():
        matching_missing = [mr for mr in missing_set if f"`{mr}`" in line]
        if matching_missing and _is_known_antislop_pointer_line(line):
            continue
        if matching_missing:
            stale_in_custom.extend(matching_missing)
        kept_lines.append(line)

    inner = "\n".join(kept_lines).strip()
    if not inner:
        return _strip_span_with_surrounding_newlines(md_text, blk_start, blk_end), warnings

    new_block = f"{start_marker}\n{inner}\n{end_marker}"
    if not surviving and has_custom_lines:
        warnings.append(
            "Custom instructions inside <!-- antislop:start/end --> were preserved after removing antislop-ai; "
            "review AGENTS.md to keep or relocate them."
        )
    if stale_in_custom:
        warnings.append(
            "Preserved custom line(s) in <!-- antislop:start/end --> still reference removed skill(s): "
            + ", ".join(sorted(set(stale_in_custom)))
        )
    return md_text[:blk_start] + new_block + md_text[blk_end:], warnings


@dataclass
class WorkspaceOperationResult:
    config: ProjectConfig
    state: ProjectState
    report: ApplyReport
    staged_packages: List[StagedPackage] = field(default_factory=list)
    new_workflows: List[str] = field(default_factory=list)
    rules_added: List[str] = field(default_factory=list)
    rules_updated: List[str] = field(default_factory=list)
    rules_unchanged: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    failed_packages: List[Tuple[str, str]] = field(default_factory=list)
    gitignore_added: List[str] = field(default_factory=list)
    generated_agents_count: int = 0
    generated_antigravity_agents_count: int = 0
    generated_workflow_skills_count: int = 0

    @property
    def exit_code(self) -> int:
        if self.failed_packages or self.report.error:
            return EXIT_ERROR
        if self.report.has_conflicts:
            return EXIT_CONFLICT
        return EXIT_OK


def _get_reference_doc_bytes() -> bytes:
    ref_path = Path(__file__).resolve().parent / "templates" / "references" / "engineering-reference.md"
    if ref_path.is_file():
        return ref_path.read_bytes()
    return b""


def _add_file_entry(
    plan: ChangePlan,
    state: ProjectState,
    root: Path,
    rel_path: str,
    incoming_bytes: bytes,
    *,
    owner: str,
    source_package: Optional[str],
    strategy: str,
    file_mode: Optional[int] = None,
    restore_missing_owners: Optional[set[str]] = None,
) -> PlanEntry:
    target = resolve_safe_path(root, rel_path)
    current_bytes = target.read_bytes() if target.is_file() else None
    meta = state.managed_files.get(rel_path)
    base_hash = meta.sha256 if meta else None
    # Strict ownership: ONLY files with a recorded managed baseline are eligible for --strategy replace.
    # Never infer ownership for untracked existing files from incoming package owner.
    is_managed = bool(meta and meta.managed)

    import os
    import stat

    action, reason = classify_three_way(
        base_hash,
        current_bytes,
        incoming_bytes,
        strategy=strategy,
        is_managed=is_managed,
    )
    if restore_missing_owners and owner in restore_missing_owners and action == "preserve_deleted":
        action = "add"
        reason = "Restored missing compatibility projection"
    # Under explicit --strategy replace on POSIX, repair owner execute bit mismatch on managed files
    # even when bytes are identical (Finding #5). Normal merge preserves local mode when baseline is unknown.
    if (
        action == "noop"
        and os.name == "posix"
        and strategy == "replace"
        and is_managed
        and file_mode is not None
        and current_bytes is not None
    ):
        cur_mode = stat.S_IMODE(target.stat().st_mode)
        if bool(cur_mode & 0o100) != bool(file_mode & 0o100):
            action = "replace"
            reason = "Updated executable mode for managed file"
    # Opt-in additive JSON/TOML merges (.codex/hooks.json, .codex/config.toml) already
    # preserve every existing user entry inside the adapter; apply cleanly with backup.
    is_additive_shared = (
        owner in ("codex-hooks", "codex-mcp")
        and rel_path in (".codex/hooks.json", ".codex/config.toml")
    )
    if is_additive_shared and action in ("preserve_legacy", "conflict"):
        action = "update"
        reason = "Additive opt-in merge preserving existing user entries"
    entry = PlanEntry(
        rel_path=rel_path,
        action=action,
        reason=reason,
        owner=owner,
        content=incoming_bytes if action in ("add", "update", "replace") else None,
        base_hash=base_hash,
        is_managed=is_managed,
        current_hash=sha256_bytes(current_bytes) if current_bytes is not None else None,
        file_mode=file_mode if action in ("add", "update", "replace") else None,
    )
    plan.entries.append(entry)

    # Record state hash ONLY when ag-init actually writes/creates the file under management.
    # Untracked existing files that happen to match incoming bytes (noop with meta is None)
    # MUST NOT be adopted silently as deletable managed files.
    if action in ("add", "update", "replace"):
        state.record_file(
            rel_path,
            sha256_bytes(incoming_bytes),
            owner=owner,
            source_package=source_package,
            managed=not (is_additive_shared and current_bytes is not None and meta is None),
        )
    return entry


def _select_active_rules(
    rule_registry: RuleRegistry,
    config: ProjectConfig,
    *,
    only_installed_in: Optional[str] = None,
) -> List[Any]:
    all_rules = rule_registry.list_rules()
    includes = set(config.included_rules)
    excludes = set(config.excluded_rules)

    # Keep legacy no-badges alias consistent with config.badges
    if config.badges:
        excludes.add("no-badges")
    else:
        includes.add("no-badges")

    installed_ids: Optional[set[str]] = None
    if only_installed_in is not None:
        import re

        installed_ids = set(re.findall(r"<!-- ag-init:rule:([a-zA-Z0-9_-]+):start -->", only_installed_in))

    selected = []
    for rule in all_rules:
        if rule.id in excludes:
            continue
        if installed_ids is not None:
            if rule.id in installed_ids or rule.id in includes:
                selected.append(rule)
        elif rule.id in includes or rule.default:
            selected.append(rule)
    return selected


def execute_workspace_operation(
    project_dir: Path,
    config: ProjectConfig,
    *,
    reason: str = "init",
    strategy: str = "merge",
    skip_upstream: bool = False,
    dry_run: bool = False,
    rules_dir: Optional[Path] = None,
    requested_packages: Optional[Sequence[str]] = None,
    force_install_packages: Optional[Sequence[str]] = None,
    upgrade_packages: bool = False,
    only_installed_rules: bool = False,
    restore_missing_owners: Optional[set[str]] = None,
) -> WorkspaceOperationResult:
    """Plan, validate, back up, and atomically apply a workspace init/update/package operation."""
    root = project_dir.resolve()
    config.validate()
    if strategy not in ("merge", "replace"):
        raise ValueError(f"Unsupported strategy '{strategy}'. Expected 'merge' or 'replace'.")

    existing_state = load_project_state(root) if root.exists() else ProjectState()
    next_state = ProjectState.from_dict(json.loads(existing_state.to_json()))

    pkg_registry = PackageRegistry(project_dir=root if root.exists() else None)
    plan = ChangePlan(root=root, reason=reason)
    warnings: List[str] = []
    staged_list: List[StagedPackage] = []
    failed_packages: List[Tuple[str, str]] = []

    excluded_set = {normalize_package_id(p) for p in config.excluded_packages}

    # Normalize and retire obsolete 'antislop-ai' config settings BEFORE dependency resolution (R13).
    retired_id = "antislop-ai"
    if requested_packages is None and retired_id not in pkg_registry.packages:
        cleaned_enabled = [
            p for p in config.enabled_integrations if normalize_package_id(p) != retired_id
        ]
        if len(cleaned_enabled) != len(config.enabled_integrations):
            config.enabled_integrations = cleaned_enabled
            warnings.append(
                "Removed retired package 'antislop-ai' from enabled_integrations (replaced by 'impeccable')."
            )
        stale_pin_keys = [
            k for k in list(config.pinned_packages.keys()) if normalize_package_id(k) == retired_id
        ]
        for k in stale_pin_keys:
            config.pinned_packages.pop(k, None)
        if stale_pin_keys:
            warnings.append(
                "Removed obsolete version pin(s) for retired package 'antislop-ai' (replaced by 'impeccable')."
            )

    if requested_packages is not None:
        req_ids = [normalize_package_id(p) for p in requested_packages]
    else:
        default_ids = [p.id for p in pkg_registry.list_packages(include_opt_in=True) if p.default_installed]
        req_ids = list(
            dict.fromkeys(
                default_ids + [normalize_package_id(p) for p in config.enabled_integrations]
            )
        )

    # Separate explicit installs from excluded defaults
    effective_requests = [p for p in req_ids if p not in excluded_set or (force_install_packages and p in force_install_packages)]
    resolved_specs: List[PackageSpec] = pkg_registry.resolve_install_order(
        effective_requests,
        runtimes=config.runtimes,
        excluded_ids=[p for p in excluded_set if not (force_install_packages and p in force_install_packages)],
        pinned_versions=config.pinned_packages,
    )

    # Post-command effective package set (for consistent runtime rendering even during targeted package ops)
    post_ag_kit_enabled = "ag-kit" not in excluded_set and (
        any(s.id == "ag-kit" for s in resolved_specs)
        or (
            requested_packages is not None
            and (
                "ag-kit" in existing_state.packages
                or (root / ".agents" / "agent").is_dir()
                or (root / ".agents" / "workflows").is_dir()
            )
        )
    )
    post_impeccable_enabled = "impeccable" not in excluded_set and (
        any(s.id == "impeccable" for s in resolved_specs)
        or (
            requested_packages is not None
            and (
                "impeccable" in existing_state.packages
                or (root / ".agents" / "skills" / "impeccable").is_dir()
            )
        )
    )
    ag_kit_enabled = post_ag_kit_enabled
    impeccable_enabled = post_impeccable_enabled

    # Check if already installed (for dry-run unknown upstream reporting)
    staged_agents_files: Dict[str, bytes] = {}
    mcp_servers: Dict[str, Dict[str, Any]] = {}
    for int_id in config.enabled_integrations:
        int_spec = pkg_registry.get(int_id)
        if int_spec and int_spec.source_type == "external_mcp" and int_spec.mcp_server and int_spec.mcp_server.get("name"):
            mcp_servers[str(int_spec.mcp_server["name"])] = dict(int_spec.mcp_server)

    prereqs = check_prerequisites()
    for w in prereqs.warnings:
        if "ag-kit" in w and not ag_kit_enabled:
            continue
        warnings.append(w)

    # 1. Stage every resolved package strictly away from target
    now_iso = datetime.now(timezone.utc).isoformat()
    for spec in resolved_specs:
        installed_pkg = existing_state.packages.get(spec.id)
        pinned = None if upgrade_packages else config.pinned_packages.get(spec.id)

        if spec.source_type == "external_mcp":
            if spec.mcp_server and spec.mcp_server.get("name"):
                mcp_servers[str(spec.mcp_server["name"])] = dict(spec.mcp_server)
            next_state.packages[spec.id] = InstalledPackageState(
                id=spec.id,
                version=spec.version,
                source="registry-config",
                installed_at=now_iso,
                destination=spec.destination,
                skills=[],
            )
            if spec.id not in config.enabled_integrations:
                config.enabled_integrations.append(spec.id)
            continue

        if spec.source_type == "external_npm":
            warnings.append(
                f"Package '{spec.id}' ({spec.source}) is an optional external CLI tool. "
                f"Install separately with: {spec.install_command or f'npm install {spec.source}'}"
            )
            next_state.packages[spec.id] = InstalledPackageState(
                id=spec.id,
                version=spec.version,
                source="external-notice",
                installed_at=now_iso,
                destination=spec.destination,
                skills=list(spec.skills),
            )
            if spec.id not in config.enabled_integrations:
                config.enabled_integrations.append(spec.id)
            continue

        if dry_run and not skip_upstream and spec.source_type in ("npm_github_bundled", "npm_bundled"):
            plan.unknown_items.append(
                f"{spec.id}: remote upstream version/diff not fetched during --dry-run "
                f"(use --skip-upstream to preview bundled template delta)."
            )
            continue

        if spec.id == "impeccable":
            staged = stage_impeccable(
                dest_skill_rel=spec.destination or ".agents/skills/impeccable",
                skip_upstream=skip_upstream,
                expected_integrity=spec.integrity,
                installed_version=installed_pkg.version if installed_pkg else None,
                pinned_version=pinned,
                archive_url=spec.github_archive or "https://github.com/pbakaus/impeccable/archive/refs/heads/main.tar.gz",
            )
        elif spec.id == "ag-kit":
            staged = stage_ag_kit(
                runtimes=config.runtimes,
                git_policy=config.git_policy,
                skip_upstream=skip_upstream,
                expected_integrity=spec.integrity,
                installed_version=installed_pkg.version if installed_pkg else None,
                pinned_version=pinned,
                archive_url=spec.github_archive or "https://github.com/vudovn/ag-kit/archive/refs/heads/main.tar.gz",
            )
        else:
            staged = stage_builtin_or_local_skill(spec.id, spec.source, spec.destination, root)
            if staged.ok and spec.id not in config.enabled_integrations:
                config.enabled_integrations.append(spec.id)

        staged_list.append(staged)
        warnings.extend(staged.warnings)

        if not staged.ok:
            failed_packages.append((spec.id, staged.error or "Unknown staging failure"))
            continue

        if staged.source != "preserved":
            # Detect upstream removals/renames for files previously owned by this package
            incoming_keys = set(staged.files.keys())
            if staged.files:
                for prev_rel, prev_meta in list(existing_state.managed_files.items()):
                    if prev_meta.source_package == spec.id and prev_rel not in incoming_keys:
                        # Skip workflow adapter skills owned by codex-adapter
                        if prev_meta.owner == "codex-adapter":
                            continue
                        target = resolve_safe_path(root, prev_rel)
                        cur_bytes = target.read_bytes() if target.is_file() else None
                        action, act_reason = classify_three_way(
                            prev_meta.sha256,
                            cur_bytes,
                            None,
                            strategy=strategy,
                            is_managed=prev_meta.managed,
                        )
                        plan.entries.append(
                            PlanEntry(
                                rel_path=prev_rel,
                                action=action,
                                reason=act_reason,
                                owner=prev_meta.owner,
                                base_hash=prev_meta.sha256,
                                is_managed=prev_meta.managed,
                            )
                        )
                        if action == "remove":
                            next_state.remove_file(prev_rel)

            for rel_path, data in sorted(staged.files.items()):
                _add_file_entry(
                    plan,
                    next_state,
                    root,
                    rel_path,
                    data,
                    owner=spec.id,
                    source_package=spec.id,
                    strategy=strategy,
                    file_mode=staged.file_modes.get(rel_path),
                )
            if spec.id == "ag-kit":
                staged_agents_files = dict(staged.files)

        next_state.packages[spec.id] = InstalledPackageState(
            id=spec.id,
            version=staged.version,
            source=staged.source,
            integrity=staged.integrity,
            revision=spec.revision,
            installed_at=now_iso,
            destination=spec.destination,
            skills=list(staged.skills or spec.skills),
        )

    # Reconcile existing .agents/memory/{MEMORY.md,project-conventions.md} so upstream
    # dedicated-branch boilerplate is rewritten to main-only on update/init even when
    # files are unmanaged/legacy, carry custom notes, or staging returned 'preserved'.
    if ag_kit_enabled and config.git_policy != "branching":
        for mem_rel in (".agents/memory/MEMORY.md", ".agents/memory/project-conventions.md"):
            entry_idx = next((i for i, e in enumerate(plan.entries) if e.rel_path == mem_rel), None)
            if entry_idx is not None and plan.entries[entry_idx].action in ("add", "update", "replace"):
                continue
            mem_target = resolve_safe_path(root, mem_rel)
            if not mem_target.is_file():
                continue
            cur_bytes = mem_target.read_bytes()
            rewritten = rewrite_main_branch_memory_bytes(mem_rel, cur_bytes)
            if rewritten == cur_bytes:
                continue
            prev_meta = existing_state.managed_files.get(mem_rel)
            if entry_idx is not None:
                prev_entry = plan.entries[entry_idx]
                if prev_entry.action == "conflict":
                    warnings.append(
                        f"Rewrote upstream dedicated-branch boilerplate in {mem_rel} to main-only "
                        "while preserving other diverging lines; review against upstream manually."
                    )
                plan.entries[entry_idx] = PlanEntry(
                    rel_path=mem_rel,
                    action="update",
                    reason="Rewrote upstream dedicated-branch boilerplate to main-only (preserving all other lines)",
                    owner=prev_entry.owner,
                    content=rewritten,
                    base_hash=prev_entry.base_hash,
                    is_managed=prev_entry.is_managed,
                    current_hash=sha256_bytes(cur_bytes),
                )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path=mem_rel,
                        action="update",
                        reason="Rewrote upstream dedicated-branch boilerplate to main-only (preserving all other lines)",
                        owner=prev_meta.owner if prev_meta else "ag-kit-memory-policy",
                        content=rewritten,
                        base_hash=prev_meta.sha256 if prev_meta else None,
                        is_managed=bool(prev_meta and prev_meta.managed),
                        current_hash=sha256_bytes(cur_bytes),
                    )
                )

    # Retire removed built-in package 'antislop-ai' (replaced by 'impeccable') during full workspace updates.
    # Unmodified managed files are removed; modified managed files not referenced by retained skills are
    # archived verbatim outside all active skill-discovery roots under `.ag-init-backups/retired-antislop/`
    # so user edits are never lost AND Antislop does not remain active alongside Impeccable (R14).
    # Referenced files or scan failures emit explicit conflicts (never silent exit 0 with coexistence).
    if requested_packages is None and "antislop-ai" not in pkg_registry.packages:
        retired_id = "antislop-ai"
        retired_entries = [
            (rel, meta)
            for rel, meta in sorted(existing_state.managed_files.items())
            if meta.source_package == retired_id
        ]
        if retired_entries or retired_id in existing_state.packages:
            cand_removals: List[PlanEntry] = []
            cand_archives: List[Tuple[PlanEntry, bytes]] = []
            missing_managed: List[str] = []
            for rel_path, meta in retired_entries:
                target = resolve_safe_path(root, rel_path)
                if not target.is_file():
                    missing_managed.append(rel_path)
                    continue
                cur_bytes = target.read_bytes()
                if meta.managed and sha256_bytes(cur_bytes) == meta.sha256:
                    cand_removals.append(
                        PlanEntry(
                            rel_path=rel_path,
                            action="remove",
                            reason="Retired package 'antislop-ai' replaced by 'impeccable'",
                            owner=meta.owner,
                            base_hash=meta.sha256,
                        )
                    )
                else:
                    cand_archives.append(
                        (
                            PlanEntry(
                                rel_path=rel_path,
                                action="remove",
                                reason="User-modified legacy 'antislop-ai' file archived outside discovery roots during retirement",
                                owner=meta.owner,
                                base_hash=meta.sha256,
                            ),
                            cur_bytes,
                        )
                    )

            # Protect any retired file still referenced by retained skills/agents or reachable guides
            blocked_retired: set[str] = set()
            ref_by: Dict[str, List[str]] = {}
            planned_rem_set = {e.rel_path for e in cand_removals} | {e.rel_path for e, _ in cand_archives}
            if planned_rem_set:
                from ag_init.registry import scan_skill_inventory

                skill_roots = {
                    label: root / label
                    for label in (".agents/skills", ".codex/skills", ".gemini/skills")
                    if (root / label).is_dir()
                }
                all_wrappers: set[str] = set()
                skill_names: Dict[str, str] = {}
                scan_failed = False
                if (root / ".codex" / "agents").is_dir():
                    for p in sorted((root / ".codex" / "agents").glob("*.toml")):
                        all_wrappers.add(p.relative_to(root).as_posix())
                # Protect user-authored references outside the managed <!-- antislop:start/end --> block
                # in root AND nested AGENTS.md/GEMINI.md, plus rules, workflows, and agent specs (N10/P8).
                import os

                external_texts: Dict[str, str] = {}
                skip_walk_dirs = {
                    ".git", "node_modules", ".venv", "venv", "dist", "build",
                    "__pycache__", ".pytest_cache", ".ag-init-backups", ".ag-kit-backups", ".ag-review",
                }
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = sorted(
                        d for d in dirnames
                        if d not in skip_walk_dirs and not (Path(dirpath) / d).is_symlink()
                    )
                    for fname in filenames:
                        if fname not in ("AGENTS.md", "GEMINI.md"):
                            continue
                        inst_p = Path(dirpath) / fname
                        if inst_p.is_symlink() or not inst_p.is_file():
                            continue
                        inst_rel = inst_p.relative_to(root).as_posix()
                        try:
                            raw_inst = inst_p.read_text(encoding="utf-8", errors="replace")
                            if inst_rel == "AGENTS.md":
                                found_blk = _find_unfenced_antislop_block(raw_inst)
                                if found_blk:
                                    raw_inst = raw_inst[:found_blk[0]] + raw_inst[found_blk[1]:]
                            external_texts[inst_rel] = raw_inst
                            all_wrappers.add(inst_rel)
                        except OSError:
                            blocked_retired |= planned_rem_set
                            scan_failed = True
                for sub_glob in (
                    ".agents/agents/*.md",
                    ".agents/rules/*.md",
                    ".agents/workflows/*.md",
                    ".codex/rules/*.md",
                ):
                    for p in sorted(root.glob(sub_glob)):
                        if p.is_file():
                            all_wrappers.add(p.relative_to(root).as_posix())
                if skill_roots:
                    inv = scan_skill_inventory(skill_roots)
                    if inv.get("scan_errors"):
                        scan_failed = True
                    for item in inv["entries"]:
                        all_wrappers.add(item["skill_md"])
                        skill_names[item["skill_md"]] = item["name"]

                if scan_failed:
                    blocked_retired |= planned_rem_set
                else:
                    text_cache: Dict[str, str] = dict(external_texts)
                    refs_cache: Dict[str, set[str]] = {
                        rel: _resolve_local_markdown_refs(rel, txt)
                        for rel, txt in external_texts.items()
                    }
                    while not scan_failed:
                        changed = False
                        cur_removed = planned_rem_set - blocked_retired
                        cur_retained = sorted(all_wrappers - cur_removed)
                        for w_rel in cur_retained:
                            if w_rel not in text_cache:
                                try:
                                    w_path = resolve_safe_path(root, w_rel)
                                    w_text = w_path.read_text(encoding="utf-8", errors="replace")
                                    text_cache[w_rel] = w_text
                                    refs_cache[w_rel] = _resolve_local_markdown_refs(w_rel, w_text)
                                except (OSError, PathSafetyError):
                                    blocked_retired |= planned_rem_set
                                    scan_failed = True
                                    break
                            w_text = text_cache[w_rel]
                            for t_rel in sorted(refs_cache[w_rel]):
                                if t_rel.endswith(".md") and t_rel not in all_wrappers and t_rel not in cur_removed:
                                    try:
                                        if resolve_safe_path(root, t_rel).is_file():
                                            all_wrappers.add(t_rel)
                                            changed = True
                                    except PathSafetyError:
                                        pass
                            for cand in sorted(cur_removed):
                                if cand in w_text or cand in refs_cache[w_rel]:
                                    ref_by.setdefault(cand, []).append(w_rel)
                                    blocked_retired.add(cand)
                                    changed = True
                        if scan_failed:
                            break
                        # Preserve core 'antislop' SKILL.md only if a retained (non-removed) specialization survives
                        core_rels = [c for c in cur_removed if skill_names.get(c) == "antislop"]
                        retained_specs = [
                            r for r in cur_retained if skill_names.get(r, "").startswith("antislop-")
                        ]
                        if core_rels and retained_specs:
                            for c_rel in core_rels:
                                ref_by.setdefault(c_rel, []).extend(retained_specs[:3])
                                blocked_retired.add(c_rel)
                                changed = True
                        if not changed:
                            break

            for entry in cand_removals:
                if entry.rel_path in blocked_retired:
                    why_refs = ", ".join(dict.fromkeys(ref_by.get(entry.rel_path, [])))[:120]
                    msg = (
                        f"Retired 'antislop-ai' file '{entry.rel_path}' could not be removed because retained file(s) reference it: {why_refs}"
                        if why_refs
                        else f"Retired 'antislop-ai' file '{entry.rel_path}' preserved (could not verify references safely)"
                    )
                    warnings.append(msg)
                    plan.entries.append(
                        PlanEntry(
                            rel_path=entry.rel_path,
                            action="conflict",
                            reason=msg,
                            owner=entry.owner,
                            base_hash=entry.base_hash,
                        )
                    )
                else:
                    plan.entries.append(entry)
                    next_state.remove_file(entry.rel_path)

            for entry, raw_bytes in cand_archives:
                if entry.rel_path in blocked_retired:
                    why_refs = ", ".join(dict.fromkeys(ref_by.get(entry.rel_path, [])))[:120]
                    msg = (
                        f"Modified retired 'antislop-ai' file '{entry.rel_path}' kept due to active reference(s): {why_refs}"
                        if why_refs
                        else f"Modified retired 'antislop-ai' file '{entry.rel_path}' kept (could not verify references safely)"
                    )
                    warnings.append(msg)
                    plan.entries.append(
                        PlanEntry(
                            rel_path=entry.rel_path,
                            action="conflict",
                            reason=msg,
                            owner=entry.owner,
                            base_hash=entry.base_hash,
                        )
                    )
                else:
                    archive_rel = f".ag-init-backups/retired-antislop/{entry.rel_path}"
                    plan.entries.append(
                        PlanEntry(
                            rel_path=archive_rel,
                            action="add",
                            reason="Archive user-modified retired 'antislop-ai' content outside skill discovery roots",
                            owner="retired-antislop-archive",
                            content=raw_bytes,
                        )
                    )
                    plan.entries.append(entry)
                    next_state.remove_file(entry.rel_path)
                    warnings.append(
                        f"Archived user-modified retired 'antislop-ai' file '{entry.rel_path}' to '{archive_rel}' "
                        "so your edits are preserved outside active skill discovery roots."
                    )

            for rel_path in missing_managed:
                next_state.remove_file(rel_path)

            if not any(m.source_package == retired_id for m in next_state.managed_files.values()):
                next_state.packages.pop(retired_id, None)
            if retired_id in config.enabled_integrations:
                config.enabled_integrations.remove(retired_id)

        # Always scan all skill discovery roots regardless of ownership/package state (N9)
        # so untracked legacy 'antislop*' skills can never silently coexist with Impeccable.
        planned_rem_final = {e.rel_path for e in plan.entries if e.action == "remove"}
        existing_conflict_paths = {e.rel_path for e in plan.entries if e.action == "conflict"}
        remaining_active: List[str] = []
        for d_root_rel in (".agents/skills", ".codex/skills", ".gemini/skills"):
            d_root = root / d_root_rel
            if not d_root.is_dir():
                continue
            for entry_dir in sorted(d_root.iterdir()):
                if not entry_dir.is_dir() or not entry_dir.name.lower().startswith("antislop"):
                    continue
                smd = entry_dir / "SKILL.md"
                if not smd.is_file():
                    continue
                rel_s = smd.relative_to(root).as_posix()
                if rel_s not in planned_rem_final and rel_s not in existing_conflict_paths:
                    remaining_active.append(rel_s)
        if remaining_active:
            msg = (
                "Legacy untracked skill(s) from retired 'antislop-ai' remain active and cannot coexist "
                f"with 'impeccable'; remove or archive manually: {', '.join(remaining_active)}"
            )
            warnings.append(msg)
            plan.entries.append(
                PlanEntry(
                    rel_path=remaining_active[0],
                    action="conflict",
                    reason=msg,
                    owner="retired-antislop",
                )
            )

    # 2. Project active runtime adapters (antigravity, gemini, codex)
    extra_blocks_by_file: Dict[str, List[Tuple[str, str, str]]] = {}
    new_workflows: List[str] = []
    gen_agents = 0
    gen_ag_agents = 0
    gen_wf_skills = 0
    projected_rel_paths: set[str] = set()

    # Recover pre-0.6.4 hook registration ownership UP FRONT before rendering/persisting state.json
    # while keeping unknown ownership distinct from explicit False (Finding #2/#3).
    hook_reg_owned, hook_flag_explicit, hook_ownership_ambiguous = recover_codex_hook_ownership(
        root,
        existing_state,
        warnings=warnings,
    )
    if hook_reg_owned:
        next_state.codex_hook_registration_owned = True

    selected_wfs = config.effective_workflows()
    for rt in config.runtimes:
        adapter = get_adapter(rt)
        projection = adapter.project(
            root,
            staged_agents_files=staged_agents_files,
            selected_workflows=selected_wfs,
            known_workflows=existing_state.known_workflows,
            impeccable_enabled=impeccable_enabled,
            ag_kit_enabled=ag_kit_enabled,
            codex_hooks=config.codex_hooks,
            codex_mcp=config.codex_mcp,
            mcp_servers=mcp_servers,
        )
        warnings.extend(projection.warnings)
        new_workflows.extend(projection.new_workflows)
        if rt == "codex":
            gen_agents += len(projection.generated_agents)
        elif rt == "antigravity":
            gen_ag_agents += len(projection.generated_agents)
        gen_wf_skills += len(projection.generated_workflow_skills)

        for rel_path, data in sorted(projection.files.items()):
            projected_rel_paths.add(rel_path)
            owner = projection.owners.get(rel_path, f"{rt}-adapter")
            src_pkg = f"runtime:{rt}"
            # Keep shared workflow SKILL.md owned under `ag-init-workflows` so removing Codex
            # never deletes shared workflow skills still used by Antigravity (Phase 2).
            if (
                rt == "codex"
                and rel_path.startswith(".agents/skills/ag-")
                and rel_path.endswith("/SKILL.md")
            ):
                owner = "ag-init-workflows"
                src_pkg = "ag-init:workflows"
            _add_file_entry(
                plan,
                next_state,
                root,
                rel_path,
                data,
                owner=owner,
                source_package=src_pkg,
                strategy=strategy,
                restore_missing_owners=restore_missing_owners,
            )

        for md_rel, block_tuple in projection.instruction_blocks.items():
            extra_blocks_by_file.setdefault(md_rel, []).append(block_tuple)

        if rt == "codex" and config.codex_hooks:
            if projection.hook_registration_inserted:
                next_state.codex_hook_registration_owned = True
                hook_reg_owned = True
            elif hook_reg_owned:
                next_state.codex_hook_registration_owned = True
            elif hook_flag_explicit:
                next_state.codex_hook_registration_owned = False

        if projection.generated_workflow_skills:
            wf_names = [s.removeprefix("ag-") for s in projection.generated_workflow_skills]
            next_state.known_workflows = sorted(set(next_state.known_workflows) | set(wf_names))
        next_state.runtime_status[rt] = {
            "configured_at": now_iso,
            "agents_generated": len(projection.generated_agents),
            "workflow_skills_generated": len(projection.generated_workflow_skills),
        }

    # For Antigravity-only projects, emit shared `.agents/skills/ag-<workflow>/SKILL.md`
    # without Codex-owned `agents/openai.yaml` (Phases 2 & 4).
    if ag_kit_enabled and "antigravity" in config.runtimes and "codex" not in config.runtimes:
        from ag_init.kit_catalog import build_kit_catalog, collect_effective_agents_files
        from ag_init.workflow_skills import (
            SHARED_WORKFLOW_OWNER,
            SHARED_WORKFLOW_SOURCE,
            render_workflow_skill_md,
            select_workflows,
        )

        eff_files = collect_effective_agents_files(root, staged_agents_files, ag_kit_enabled=True)
        cat = build_kit_catalog(root, eff_files)
        chosen_wfs, ag_new_wfs, ag_wf_warns = select_workflows(
            cat,
            selected_workflows=selected_wfs,
            known_workflows=existing_state.known_workflows,
        )
        new_workflows.extend(ag_new_wfs)
        warnings.extend(ag_wf_warns)
        for wf in chosen_wfs:
            md_dest = f".agents/skills/ag-{wf.slug}/SKILL.md"
            if md_dest in projected_rel_paths:
                continue
            skill_md, s_warns = render_workflow_skill_md(wf, has_memory=cat.has_memory, catalog=cat)
            warnings.extend(s_warns)
            projected_rel_paths.add(md_dest)
            _add_file_entry(
                plan,
                next_state,
                root,
                md_dest,
                skill_md.encode("utf-8"),
                owner=SHARED_WORKFLOW_OWNER,
                source_package=SHARED_WORKFLOW_SOURCE,
                strategy=strategy,
                restore_missing_owners=restore_missing_owners,
            )
            gen_wf_skills += 1
        if chosen_wfs:
            wf_names = [wf.slug for wf in chosen_wfs]
            next_state.known_workflows = sorted(set(next_state.known_workflows) | set(wf_names))

    # Determine departing runtimes so switching away from Codex/Gemini reconciles registrations,
    # scripts, and instruction blocks together (Finding #3).
    previous_runtimes = set(existing_state.runtime_status.keys()) - {"t3code"}
    if existing_state.codex_hook_registration_owned or any(
        (m.source_package == "runtime:codex") for m in existing_state.managed_files.values()
    ):
        previous_runtimes.add("codex")
    departing_runtimes = previous_runtimes - set(config.runtimes)
    for dep_rt in departing_runtimes:
        next_state.runtime_status.pop(dep_rt, None)

    # T3 Code project integration & shared review mode triggers (at most ONE active trigger!)
    from ag_init.adapters.antigravity import ANTIGRAVITY_HOOKS_REL, merge_antigravity_hooks_json
    from ag_init.t3code import (
        T3_REVIEW_END,
        T3_REVIEW_START,
        get_t3_review_skill_files,
        merge_t3_json,
        render_t3_review_block,
    )

    t3_review_active = bool(config.review.enabled and config.review.mode == "t3code")
    native_review_active = bool(config.review.enabled and config.review.mode == "native")

    if t3_review_active:
        for rel_path, data in sorted(get_t3_review_skill_files().items()):
            projected_rel_paths.add(rel_path)
            _add_file_entry(
                plan,
                next_state,
                root,
                rel_path,
                data,
                owner="t3code-review",
                source_package="runtime:t3code-review",
                strategy=strategy,
            )
        extra_blocks_by_file.setdefault("AGENTS.md", []).append(render_t3_review_block(config))

    # Single writer for Antigravity workspace hooks (`.agents/hooks.json`).
    # Reconciles `ag-kit` flat template, native `ag-init-guard` PreToolUse wrapper, and
    # native `ag-init-review` Stop hook into one planned write without emitting flat top-level keys.
    enable_ag_guard = bool(
        "antigravity" in config.runtimes
        and ag_kit_enabled
        and (
            ".agents/hooks/validate-tool-call.mjs" in staged_agents_files
            or (root / ".agents" / "hooks" / "validate-tool-call.mjs").is_file()
        )
    )
    ag_hooks_path = resolve_safe_path(root, ANTIGRAVITY_HOOKS_REL)
    existing_ag_hooks = ag_hooks_path.read_text(encoding="utf-8") if ag_hooks_path.is_file() else None
    staged_ag_entry_idx: Optional[int] = None
    for idx_e, ent in enumerate(plan.entries):
        if ent.rel_path == ANTIGRAVITY_HOOKS_REL:
            staged_ag_entry_idx = idx_e
            break

    base_ag_hooks_text = existing_ag_hooks
    if existing_ag_hooks is None and staged_ag_entry_idx is not None and plan.entries[staged_ag_entry_idx].content is not None:
        base_ag_hooks_text = plan.entries[staged_ag_entry_idx].content.decode("utf-8", errors="replace")

    if (
        existing_ag_hooks is not None
        and staged_ag_entry_idx is not None
        and plan.entries[staged_ag_entry_idx].action in ("preserve_legacy", "conflict")
    ):
        plan.entries[staged_ag_entry_idx] = PlanEntry(
            rel_path=ANTIGRAVITY_HOOKS_REL,
            action="preserve_local",
            reason="Preserved existing user .agents/hooks.json",
            owner="user",
        )
        next_state.remove_file(ANTIGRAVITY_HOOKS_REL)

    if native_review_active or enable_ag_guard or base_ag_hooks_text is not None:
        projected_rel_paths.add(ANTIGRAVITY_HOOKS_REL)
        merged_ag, ag_changed, ag_warnings, _ag_owns = merge_antigravity_hooks_json(
            base_ag_hooks_text,
            enable_review_hook=native_review_active,
            enable_guard_hook=enable_ag_guard,
        )
        warnings.extend(ag_warnings)
        if ag_warnings and merged_ag is None:
            if staged_ag_entry_idx is not None:
                plan.entries[staged_ag_entry_idx] = PlanEntry(
                    rel_path=ANTIGRAVITY_HOOKS_REL,
                    action="conflict",
                    reason=ag_warnings[0],
                    owner="antigravity-adapter",
                )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path=ANTIGRAVITY_HOOKS_REL,
                        action="conflict",
                        reason=ag_warnings[0],
                        owner="antigravity-adapter",
                    )
                )
            prev_ag_meta = existing_state.managed_files.get(ANTIGRAVITY_HOOKS_REL)
            if prev_ag_meta is not None:
                next_state.managed_files[ANTIGRAVITY_HOOKS_REL] = prev_ag_meta
            else:
                next_state.remove_file(ANTIGRAVITY_HOOKS_REL)
        elif not ag_changed and staged_ag_entry_idx is not None and existing_ag_hooks is not None:
            plan.entries[staged_ag_entry_idx] = PlanEntry(
                rel_path=ANTIGRAVITY_HOOKS_REL,
                action="noop",
                reason="Up to date (native Antigravity hook groups reconciled)",
                owner="antigravity-adapter",
            )
            next_state.record_file(
                ANTIGRAVITY_HOOKS_REL,
                sha256_bytes(existing_ag_hooks.encode("utf-8")),
                owner="antigravity-adapter",
                source_package="runtime:antigravity",
                managed=bool(existing_state.managed_files.get(ANTIGRAVITY_HOOKS_REL) and existing_state.managed_files[ANTIGRAVITY_HOOKS_REL].managed),
            )
        elif ag_changed and merged_ag is not None:
            if staged_ag_entry_idx is not None:
                plan.entries.pop(staged_ag_entry_idx)
            if merged_ag == "":
                plan.entries.append(
                    PlanEntry(
                        rel_path=ANTIGRAVITY_HOOKS_REL,
                        action="remove",
                        reason="Removed ag-init-only Antigravity hooks",
                        owner="antigravity-adapter",
                    )
                )
                next_state.remove_file(ANTIGRAVITY_HOOKS_REL)
            else:
                new_action = "update" if existing_ag_hooks is not None else "add"
                reason_parts = []
                if enable_ag_guard:
                    reason_parts.append("native ag-init-guard PreToolUse")
                if native_review_active:
                    reason_parts.append("native ag-init-review Stop")
                plan.entries.append(
                    PlanEntry(
                        rel_path=ANTIGRAVITY_HOOKS_REL,
                        action=new_action,
                        reason=(
                            "Project Antigravity hooks (" + ", ".join(reason_parts) + ")"
                            if reason_parts
                            else "Reconcile Antigravity hooks"
                        ),
                        owner="antigravity-adapter",
                        content=merged_ag.encode("utf-8"),
                    )
                )
                next_state.record_file(
                    ANTIGRAVITY_HOOKS_REL,
                    sha256_bytes(merged_ag.encode("utf-8")),
                    owner="antigravity-adapter",
                    source_package="runtime:antigravity",
                    managed=existing_ag_hooks is None or bool(
                        existing_state.managed_files.get(ANTIGRAVITY_HOOKS_REL)
                        and existing_state.managed_files[ANTIGRAVITY_HOOKS_REL].managed
                    ),
                )

    # Root t3.json project actions merge (opt-in; never stores review settings in t3.json)
    prev_t3_status = existing_state.runtime_status.get("t3code") or {}
    prev_t3_owned = [str(n) for n in (prev_t3_status.get("owned_actions") or [])]
    include_t3_doctor = bool(config.t3code)
    include_t3_review_actions = bool(config.review.enabled and (config.t3code or config.review.mode == "t3code"))
    t3_json_path = resolve_safe_path(root, "t3.json")
    existing_t3_json = t3_json_path.read_text(encoding="utf-8") if t3_json_path.is_file() else None
    if include_t3_doctor or include_t3_review_actions or prev_t3_owned:
        merged_t3, t3_changed, t3_warnings, t3_conflicts, now_t3_owned = merge_t3_json(
            existing_t3_json,
            include_doctor=include_t3_doctor,
            include_review_actions=include_t3_review_actions,
            owned_action_names=prev_t3_owned,
        )
        warnings.extend(t3_warnings)
        for c_msg in t3_conflicts:
            plan.entries.append(
                PlanEntry(
                    rel_path="t3.json",
                    action="conflict",
                    reason=c_msg,
                    owner="t3code",
                )
            )
        if t3_changed and merged_t3 is not None:
            if merged_t3 == "":
                plan.entries.append(
                    PlanEntry(
                        rel_path="t3.json",
                        action="remove",
                        reason="Removed ag-init-only t3.json actions",
                        owner="t3code",
                    )
                )
                next_state.remove_file("t3.json")
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path="t3.json",
                        action="update" if existing_t3_json is not None else "add",
                        reason="Merge opt-in T3 Code project actions into t3.json",
                        owner="t3code",
                        content=merged_t3.encode("utf-8"),
                    )
                )
        if now_t3_owned:
            next_state.runtime_status["t3code"] = {"owned_actions": now_t3_owned}
        else:
            next_state.runtime_status.pop("t3code", None)

    preserve_guard_script = False
    codex_active_or_departing = ("codex" in config.runtimes) or ("codex" in departing_runtimes)
    disabling_codex_hooks = (not config.codex_hooks) or ("codex" in departing_runtimes)
    if codex_active_or_departing and disabling_codex_hooks:
        hooks_path = resolve_safe_path(root, ".codex/hooks.json")
        if hooks_path.is_file():
            from ag_init.adapters.codex import find_guard_script_references, remove_ag_init_hook_entry

            raw_hooks = hooks_path.read_text(encoding="utf-8", errors="replace")
            if hook_reg_owned:
                prev_hooks_meta = existing_state.managed_files.get(".codex/hooks.json")
                cleaned_hooks, hooks_changed, hook_warnings = remove_ag_init_hook_entry(raw_hooks, project_dir=root)
                if hook_warnings:
                    preserve_guard_script = True
                    for hw in hook_warnings:
                        plan.entries.append(
                            PlanEntry(
                                rel_path=".codex/hooks.json",
                                action="conflict",
                                reason=hw,
                                owner="codex-hooks",
                            )
                        )
                if cleaned_hooks is not None and hooks_changed:
                    parsed_after = json.loads(cleaned_hooks)
                    if not parsed_after and prev_hooks_meta and prev_hooks_meta.managed and not hook_warnings:
                        plan.entries.append(
                            PlanEntry(
                                rel_path=".codex/hooks.json",
                                action="remove",
                                reason="Codex hooks disabled; removed ag-init-only hooks.json",
                                owner=prev_hooks_meta.owner,
                                base_hash=prev_hooks_meta.sha256,
                            )
                        )
                        next_state.remove_file(".codex/hooks.json")
                    else:
                        plan.entries.append(
                            PlanEntry(
                                rel_path=".codex/hooks.json",
                                action="update",
                                reason="Codex hooks disabled; removed only exact owned ag-init hook object",
                                owner="codex-hooks",
                                content=cleaned_hooks.encode("utf-8"),
                                base_hash=prev_hooks_meta.sha256 if prev_hooks_meta else None,
                            )
                        )
                        if not hook_warnings:
                            next_state.remove_file(".codex/hooks.json")
                    if not hook_warnings:
                        next_state.codex_hook_registration_owned = False
                elif not hooks_changed and not hook_warnings:
                    next_state.codex_hook_registration_owned = False
                    if prev_hooks_meta:
                        next_state.remove_file(".codex/hooks.json")
            else:
                # Registration was pre-existing or ambiguous: preserve hooks.json untouched,
                # keep ag_init_guard.py on disk if referenced, and warn loudly if ambiguous.
                _ref_info = find_guard_script_references(raw_hooks, project_dir=root)
                if _ref_info["guard_refs"] or _ref_info["ambiguous_refs"]:
                    preserve_guard_script = True
                    guard_exists = (root / ".codex" / "hooks" / "ag_init_guard.py").is_file()
                    if hook_ownership_ambiguous:
                        plan.warnings.append(
                            "Hook registration in .codex/hooks.json could not be proven ag-init-owned; "
                            "it remains registered"
                            + (
                                " and .codex/hooks/ag_init_guard.py was preserved."
                                if guard_exists
                                else " (referenced script .codex/hooks/ag_init_guard.py is missing)."
                            )
                        )
                    elif not guard_exists:
                        plan.warnings.append(
                            "Hook registration referencing .codex/hooks/ag_init_guard.py in .codex/hooks.json "
                            "remains registered, but the referenced script is missing; verify ownership and remove it manually if unintended."
                        )
                    else:
                        plan.warnings.append(
                            "Hook registration referencing .codex/hooks/ag_init_guard.py in .codex/hooks.json "
                            "remains registered because codex_hook_registration_owned is false; verify ownership before removing."
                        )
        elif hook_reg_owned:
            next_state.codex_hook_registration_owned = False
            next_state.remove_file(".codex/hooks.json")

    for prev_rel, prev_meta in sorted(existing_state.managed_files.items()):
        is_runtime_owned = (
            (prev_meta.source_package or "").startswith("runtime:")
            or prev_meta.source_package == "ag-init:workflows"
            or prev_meta.owner in ("codex-adapter", "codex-hooks", "ag-init-workflows")
        )
        if not is_runtime_owned or prev_rel in projected_rel_paths:
            continue
        if prev_rel in (".codex/hooks.json", ".codex/config.toml"):
            # hooks.json handled above; never auto-delete shared user MCP config.toml
            continue
        if prev_rel == ".codex/hooks/ag_init_guard.py" and preserve_guard_script:
            plan.entries.append(
                PlanEntry(
                    rel_path=prev_rel,
                    action="preserve_local",
                    reason="Guard script retained because modified hook entry in .codex/hooks.json still references it",
                    owner=prev_meta.owner,
                    base_hash=prev_meta.sha256,
                )
            )
            continue

        target = resolve_safe_path(root, prev_rel)
        if not target.is_file():
            next_state.remove_file(prev_rel)
            continue
        cur_bytes = target.read_bytes()
        if prev_meta.managed and sha256_bytes(cur_bytes) == prev_meta.sha256:
            plan.entries.append(
                PlanEntry(
                    rel_path=prev_rel,
                    action="remove",
                    reason="Obsolete managed runtime/adapter file removed after config change",
                    owner=prev_meta.owner,
                    base_hash=prev_meta.sha256,
                )
            )
            next_state.remove_file(prev_rel)
        else:
            plan.entries.append(
                PlanEntry(
                    rel_path=prev_rel,
                    action="preserve_local",
                    reason="User-modified obsolete runtime file preserved for manual review",
                    owner=prev_meta.owner,
                    base_hash=prev_meta.sha256,
                )
            )

    # Protect runtime/workflow removals still referenced by post-apply skills/agents (transitive fixed point),
    # keep sibling invocation policy files for any retained workflow (including local edits), and keep
    # Codex hook registration/script/ownership/config coupled without blocking safe in-place edits of shared hooks.json.
    planned_runtime_removals = {e.rel_path for e in plan.entries if e.action == "remove"}
    if planned_runtime_removals:
        from ag_init.registry import scan_skill_inventory

        planned_text_overrides: Dict[str, bytes] = {
            e.rel_path: e.content
            for e in plan.entries
            if e.action in ("add", "update", "replace") and e.content is not None
        }
        rt_skill_roots = {
            label: root / label
            for label in (".agents/skills", ".codex/skills", ".gemini/skills")
            if (root / label).is_dir()
        }
        rt_wrapper_rels: set[str] = set()
        if (root / ".codex" / "agents").is_dir():
            for p in sorted((root / ".codex" / "agents").glob("*.toml")):
                rt_wrapper_rels.add(p.relative_to(root).as_posix())
        rt_scan_errors: List[Dict[str, str]] = []
        if rt_skill_roots:
            rt_inv = scan_skill_inventory(rt_skill_roots)
            rt_scan_errors = rt_inv.get("scan_errors", [])
            for item in rt_inv["entries"]:
                rt_wrapper_rels.add(item["skill_md"])

        # Include incoming/updated skills and agents from the current plan.
        for rel_ov in planned_text_overrides:
            if rel_ov.startswith(".codex/agents/") and rel_ov.endswith(".toml"):
                rt_wrapper_rels.add(rel_ov)
            elif rel_ov.endswith("/SKILL.md") and any(
                rel_ov.startswith(f"{pfx}/") for pfx in (".agents/skills", ".codex/skills", ".gemini/skills")
            ):
                rt_wrapper_rels.add(rel_ov)

        rt_refs: Dict[str, List[str]] = {}
        rt_keep_paths: set[str] = set()
        rt_block_all = False
        rt_scan_conflicts: List[Tuple[str, str]] = []
        rt_text_cache: Dict[str, str] = {}
        rt_refs_cache: Dict[str, set[str]] = {}
        rt_read_errors: Dict[str, str] = {}

        for err in rt_scan_errors:
            err_path = Path(err["path"])
            try:
                err_rel = err_path.resolve().relative_to(root).as_posix()
            except ValueError:
                err_rel = err_path.name or ".agents/skills"
            rt_scan_conflicts.append(
                (err_rel, f"Cannot enumerate skill directory '{err_rel}' ({err['error']}); runtime removal cancelled safely.")
            )
            rt_block_all = True

        if rt_block_all:
            rt_keep_paths |= planned_runtime_removals

        # Transitive fixed-point scan over retained wrappers (Finding #3).
        while True:
            changed = False
            current_removed = planned_runtime_removals - rt_keep_paths
            if not current_removed:
                break
            current_retained_rels = sorted(rt_wrapper_rels - current_removed)
            for w_rel in current_retained_rels:
                if w_rel not in rt_text_cache and w_rel not in rt_read_errors:
                    if w_rel in planned_text_overrides:
                        w_text = planned_text_overrides[w_rel].decode("utf-8", errors="replace")
                        rt_text_cache[w_rel] = w_text
                        rt_refs_cache[w_rel] = _resolve_local_markdown_refs(w_rel, w_text)
                    else:
                        try:
                            w_text = (root / Path(*w_rel.split("/"))).read_text(encoding="utf-8", errors="replace")
                            rt_text_cache[w_rel] = w_text
                            rt_refs_cache[w_rel] = _resolve_local_markdown_refs(w_rel, w_text)
                        except OSError as exc:
                            rt_read_errors[w_rel] = str(exc)
                            rt_scan_conflicts.append(
                                (w_rel, f"Cannot inspect retained skill/agent '{w_rel}' ({exc}); runtime removal cancelled safely.")
                            )
                            rt_block_all = True
                            rt_keep_paths |= planned_runtime_removals
                            changed = True
                if w_rel in rt_read_errors:
                    continue
                w_text = rt_text_cache[w_rel]
                local_refs = rt_refs_cache[w_rel]
                # Follow reachable project-local Markdown guides (e.g. sibling guide.md) safely (Finding #4).
                for target_rel in sorted(local_refs):
                    if not target_rel.endswith(".md") or target_rel in rt_wrapper_rels or target_rel in current_removed:
                        continue
                    if target_rel in planned_text_overrides:
                        rt_wrapper_rels.add(target_rel)
                        changed = True
                        continue
                    try:
                        resolved_guide = resolve_safe_path(root, target_rel)
                    except PathSafetyError:
                        continue
                    if resolved_guide.is_file():
                        rt_wrapper_rels.add(target_rel)
                        changed = True
                for cand in current_removed:
                    if cand in w_text or cand in local_refs:
                        lst = rt_refs.setdefault(cand, [])
                        if w_rel not in lst:
                            lst.append(w_rel)
                        if cand not in rt_keep_paths:
                            rt_keep_paths.add(cand)
                            changed = True
            if not changed:
                break

        # Keep sibling invocation policy files (e.g. agents/openai.yaml) whenever a workflow SKILL.md
        # is retained for ANY reason — reference conflict OR local edit.
        retained_skill_mds = {
            e.rel_path for e in plan.entries if e.action == "preserve_local" and e.rel_path.endswith("/SKILL.md")
        } | {rel for rel in rt_refs.keys() if rel.endswith("/SKILL.md")}
        for ref_rel in retained_skill_mds:
            skill_dir_prefix = ref_rel[: -len("/SKILL.md")] + "/"
            for cand in planned_runtime_removals:
                if cand.startswith(skill_dir_prefix):
                    rt_keep_paths.add(cand)

        # Keep Codex hook registration, guard script, ownership flag, and config flag coupled
        # ONLY when the hook deletion itself or scan is blocked — never block a safe in-place
        # edit of a shared `.codex/hooks.json` that keeps user commands intact (Finding #2).
        hook_files = {".codex/hooks.json", ".codex/hooks/ag_init_guard.py"}
        hook_blocked = disabling_codex_hooks and hook_reg_owned and (
            rt_block_all or bool(hook_files & set(rt_refs.keys()))
        )
        if hook_blocked:
            rt_keep_paths |= hook_files
            next_state.codex_hook_registration_owned = True
            if "codex" in config.runtimes and not config.codex_hooks:
                config.codex_hooks = True

        if rt_keep_paths or rt_scan_conflicts:
            updated_rt_entries: List[PlanEntry] = []
            for entry in plan.entries:
                keep_update = hook_blocked and entry.rel_path == ".codex/hooks.json" and entry.action == "update"
                if (entry.action == "remove" or keep_update) and entry.rel_path in rt_keep_paths:
                    refs = rt_refs.get(entry.rel_path)
                    if refs:
                        refs_list = ", ".join(refs[:3])
                        updated_rt_entries.append(
                            PlanEntry(
                                rel_path=entry.rel_path,
                                action="preserve_local",
                                reason=f"Generated wrapper preserved because retained skill/agent still references it: {refs_list}",
                                owner=entry.owner,
                                base_hash=entry.base_hash,
                            )
                        )
                        updated_rt_entries.append(
                            PlanEntry(
                                rel_path=entry.rel_path,
                                action="conflict",
                                reason=f"Cannot remove '{entry.rel_path}' while retained skill/agent references it: {refs_list}",
                                owner=entry.owner,
                            )
                        )
                    else:
                        updated_rt_entries.append(
                            PlanEntry(
                                rel_path=entry.rel_path,
                                action="preserve_local",
                                reason="Generated runtime file preserved due to incomplete dependency scan, coupled hook state, or retained sibling wrapper",
                                owner=entry.owner,
                                base_hash=entry.base_hash,
                            )
                        )
                    prev_meta = existing_state.managed_files.get(entry.rel_path)
                    if prev_meta is not None:
                        next_state.managed_files[entry.rel_path] = prev_meta
                else:
                    updated_rt_entries.append(entry)
            for rel_err, msg in rt_scan_conflicts:
                updated_rt_entries.append(
                    PlanEntry(
                        rel_path=rel_err,
                        action="conflict",
                        reason=msg,
                        owner="ag-init",
                    )
                )
            plan.entries = updated_rt_entries

    # 3. Render AGENTS.md (and GEMINI.md when active) using the single unified renderer
    rule_registry = RuleRegistry(project_dir=root if root.exists() else None, custom_rules_dir=rules_dir)
    agents_md_path = resolve_safe_path(root, "AGENTS.md")
    existing_agents_md = agents_md_path.read_text(encoding="utf-8") if agents_md_path.is_file() else ""

    active_rules = _select_active_rules(
        rule_registry,
        config,
        only_installed_in=existing_agents_md if only_installed_rules else None,
    )
    rendered_agents_md, merge_res = build_merged_markdown(
        existing_agents_md,
        active_rules,
        config=config,
        ag_kit_enabled=ag_kit_enabled,
        impeccable_enabled=impeccable_enabled,
        extra_blocks=extra_blocks_by_file.get("AGENTS.md"),
        remove_rule_ids=config.excluded_rules,
    )

    if "codex" in departing_runtimes:
        from ag_init.adapters.codex import CODEX_RUNTIME_END, CODEX_RUNTIME_START

        rendered_agents_md, _ = remove_marked_block_text(
            rendered_agents_md, CODEX_RUNTIME_START, CODEX_RUNTIME_END
        )

    if not t3_review_active:
        rendered_agents_md, _ = remove_marked_block_text(
            rendered_agents_md, T3_REVIEW_START, T3_REVIEW_END
        )

    if "antislop-ai" not in next_state.packages:
        planned_removed_set = {e.rel_path for e in plan.entries if e.action == "remove"}
        rendered_agents_md, as_warns = _reconcile_antislop_pointer_block(
            rendered_agents_md, root, removed_paths=planned_removed_set
        )
        warnings.extend(as_warns)

    if rendered_agents_md != existing_agents_md:
        plan.entries.append(
            PlanEntry(
                rel_path="AGENTS.md",
                action="update" if agents_md_path.is_file() else "add",
                reason="Unified rule & runtime block rendering",
                owner="ag-init-rules",
                content=rendered_agents_md.encode("utf-8"),
            )
        )
    else:
        plan.entries.append(
            PlanEntry(rel_path="AGENTS.md", action="noop", reason="Up to date", owner="ag-init-rules")
        )

    if "gemini" in departing_runtimes:
        gemini_md_path = resolve_safe_path(root, "GEMINI.md")
        if gemini_md_path.is_file():
            from ag_init.adapters.gemini import GEMINI_RUNTIME_END, GEMINI_RUNTIME_START

            existing_g = gemini_md_path.read_text(encoding="utf-8")
            cleaned_g, g_changed = remove_marked_block_text(
                existing_g, GEMINI_RUNTIME_START, GEMINI_RUNTIME_END
            )
            if g_changed:
                plan.entries.append(
                    PlanEntry(
                        rel_path="GEMINI.md",
                        action="update" if cleaned_g else "remove",
                        reason="Removed departing Gemini runtime block",
                        owner="ag-init-runtime",
                        content=cleaned_g.encode("utf-8") if cleaned_g else None,
                    )
                )

    for md_rel, blocks in sorted(extra_blocks_by_file.items()):
        if md_rel == "AGENTS.md":
            continue
        md_path = resolve_safe_path(root, md_rel)
        existing_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        rendered_md, _ = build_merged_markdown(
            existing_md,
            [],
            config=config,
            ag_kit_enabled=ag_kit_enabled,
            impeccable_enabled=impeccable_enabled,
            extra_blocks=blocks,
        )
        if rendered_md != existing_md:
            plan.entries.append(
                PlanEntry(
                    rel_path=md_rel,
                    action="update" if md_path.is_file() else "add",
                    reason=f"Runtime guidance block for {md_rel}",
                    owner="ag-init-runtime",
                    content=rendered_md.encode("utf-8"),
                )
            )
        else:
            plan.entries.append(
                PlanEntry(rel_path=md_rel, action="noop", reason="Up to date", owner="ag-init-runtime")
            )

    # 4. On-demand P3 reference doc (docs/engineering-reference.md)
    ref_bytes = _get_reference_doc_bytes()
    if ref_bytes:
        _add_file_entry(
            plan,
            next_state,
            root,
            ENGINEERING_REFERENCE_REL,
            ref_bytes,
            owner="ag-init",
            source_package="ag-init",
            strategy="merge",
        )

    # 5. .gitignore update
    git_modified, added_git_entries, new_gitignore = compute_gitignore_update(
        root,
        include_review_ignore=(bool(config.review.enabled) or (root / ".ag-review").exists()),
    )
    if git_modified and new_gitignore is not None:
        gi_path = resolve_safe_path(root, ".gitignore")
        plan.entries.append(
            PlanEntry(
                rel_path=".gitignore",
                action="update" if gi_path.is_file() else "add",
                reason=f"Protect backups ({', '.join(added_git_entries)})",
                owner="ag-init",
                content=new_gitignore.encode("utf-8"),
            )
        )

    # 6. Persist .ag-init/config.yaml & .ag-init/state.json ONLY if not failing package stage
    if not failed_packages:
        cfg_bytes = config.to_yaml().encode("utf-8")
        cfg_path = resolve_safe_path(root, CONFIG_REL_PATH)
        existing_cfg_bytes = cfg_path.read_bytes() if cfg_path.is_file() else None
        if existing_cfg_bytes != cfg_bytes:
            plan.entries.append(
                PlanEntry(
                    rel_path=CONFIG_REL_PATH,
                    action="update" if cfg_path.is_file() else "add",
                    reason="Persist project configuration",
                    owner="ag-init",
                    content=cfg_bytes,
                )
            )

        # Only bump state.json when something meaningfully changed (ignore volatile timestamps)
        def _strip_timestamps(d: Dict[str, Any]) -> Dict[str, Any]:
            cleaned = dict(d)
            cleaned.pop("last_sync_at", None)
            cleaned["packages"] = {
                pid: {k: v for k, v in pdata.items() if k != "installed_at"}
                for pid, pdata in (d.get("packages") or {}).items()
            }
            cleaned["runtime_status"] = {
                rt: {k: v for k, v in rdata.items() if k != "configured_at"}
                for rt, rdata in (d.get("runtime_status") or {}).items()
            }
            return cleaned

        state_path = resolve_safe_path(root, STATE_REL_PATH)
        if not state_path.is_file() or _strip_timestamps(existing_state.to_dict()) != _strip_timestamps(next_state.to_dict()):
            next_state.touch()
            plan.entries.append(
                PlanEntry(
                    rel_path=STATE_REL_PATH,
                    action="update" if state_path.is_file() else "add",
                    reason="Persist generated package/ownership state",
                    owner="ag-init",
                    content=next_state.to_json().encode("utf-8"),
                )
            )

    plan.warnings.extend(warnings)

    # If any package failed integrity/archive safety, abort without mutating target!
    if failed_packages:
        report = ApplyReport(
            plan=plan,
            dry_run=dry_run,
            error="; ".join(f"{pid}: {err}" for pid, err in failed_packages),
        )
        return WorkspaceOperationResult(
            config=config,
            state=existing_state,
            report=report,
            staged_packages=staged_list,
            new_workflows=new_workflows,
            rules_added=merge_res.rules_added,
            rules_updated=merge_res.rules_updated,
            rules_unchanged=merge_res.rules_unchanged,
            warnings=warnings,
            failed_packages=failed_packages,
            gitignore_added=added_git_entries,
            generated_agents_count=gen_agents,
            generated_antigravity_agents_count=gen_ag_agents,
            generated_workflow_skills_count=gen_wf_skills,
        )

    report = apply_plan(plan, dry_run=dry_run)
    return WorkspaceOperationResult(
        config=config,
        state=next_state,
        report=report,
        staged_packages=staged_list,
        new_workflows=new_workflows,
        rules_added=merge_res.rules_added,
        rules_updated=merge_res.rules_updated,
        rules_unchanged=merge_res.rules_unchanged,
        warnings=warnings,
        failed_packages=failed_packages,
        gitignore_added=added_git_entries,
        generated_agents_count=gen_agents,
        generated_antigravity_agents_count=gen_ag_agents,
        generated_workflow_skills_count=gen_wf_skills,
    )


_MARKDOWN_PARSER: Any = None


def _get_markdown_parser() -> Any:
    global _MARKDOWN_PARSER
    if _MARKDOWN_PARSER is None:
        from markdown_it import MarkdownIt

        _MARKDOWN_PARSER = MarkdownIt("commonmark")
    return _MARKDOWN_PARSER


def _resolve_local_markdown_refs(wrapper_rel: str, text: str) -> set[str]:
    """Return normalized workspace-relative targets referenced by local Markdown links in text.

    Reuses a cached CommonMark `markdown-it-py` parser with a fast-skip guard, decodes
    percent-encoded URL paths exactly once for Markdown links (preserving literal backticked
    filesystem paths), and enforces workspace containment.
    """
    import posixpath
    import re
    from urllib.parse import unquote, urlsplit

    refs: set[str] = set()
    wrapper_dir = posixpath.dirname(wrapper_rel)

    def _add_candidate(raw_target: str, *, decode_percent: bool = False) -> None:
        if not raw_target:
            return
        parsed = urlsplit(raw_target)
        if parsed.scheme or parsed.netloc:
            return
        rel_part = unquote(parsed.path) if decode_percent else parsed.path
        if "\x00" in rel_part or not rel_part or rel_part.startswith("/"):
            return
        joined = posixpath.normpath(f"{wrapper_dir}/{rel_part}" if wrapper_dir else rel_part)
        if joined and joined != "." and not joined.startswith("../") and joined != "..":
            refs.add(joined)

    if "](" in text or "][" in text or "]:" in text:
        def _walk_tokens(tokens: Sequence[Any]) -> None:
            for tok in tokens:
                if tok.type == "link_open":
                    href = tok.attrGet("href")
                    if isinstance(href, str):
                        _add_candidate(href, decode_percent=True)
                if tok.children:
                    _walk_tokens(tok.children)

        _walk_tokens(_get_markdown_parser().parse(text))

    for raw_bt in re.findall(r"`(\.\.?/[^`\s?#]+)`", text):
        _add_candidate(raw_bt, decode_percent=False)
    return refs


def remove_packages_from_workspace(
    project_dir: Path,
    config: ProjectConfig,
    package_ids: Sequence[str],
    *,
    dry_run: bool = False,
) -> ApplyReport:
    """Safely remove managed, unmodified files and reconcile derived runtime outputs & docs."""
    root = project_dir.resolve()
    state = load_project_state(root)
    next_state = ProjectState.from_dict(json.loads(state.to_json()))
    targets = {normalize_package_id(pid) for pid in package_ids}

    plan = ChangePlan(root=root, reason=f"packages-remove:{','.join(sorted(targets))}")

    # Recover pre-0.6.4 hook registration ownership before persisting state.json on removal (Finding #3).
    recovered_hook_owned, _hook_flag_explicit, _hook_ambiguous = recover_codex_hook_ownership(
        root,
        state,
        warnings=plan.warnings,
    )
    if recovered_hook_owned:
        next_state.codex_hook_registration_owned = True

    def _is_derived_from_ag_kit(rel_path: str, meta: Any) -> bool:
        return meta.owner in ("codex-adapter", "ag-init-workflows") or (
            meta.owner == "antigravity-adapter" and rel_path.startswith(".agents/agents/")
        )

    def _package_for_path(rel_path: str) -> Optional[str]:
        meta = state.managed_files.get(rel_path)
        if meta is None:
            return None
        if meta.source_package in targets:
            return meta.source_package
        if "ag-kit" in targets and _is_derived_from_ag_kit(rel_path, meta):
            return "ag-kit"
        return None

    # Gather candidate removals per target package first (before touching config/state).
    candidate_removals: List[PlanEntry] = []
    candidate_preserved: List[PlanEntry] = []
    removed_from_state: set[str] = set()
    removing_ag_kit = "ag-kit" in targets
    for rel_path, meta in sorted(state.managed_files.items()):
        is_direct = meta.source_package in targets
        is_derived_ag_kit = removing_ag_kit and _is_derived_from_ag_kit(rel_path, meta)
        if not (is_direct or is_derived_ag_kit):
            continue
        file_path = resolve_safe_path(root, rel_path)
        if not file_path.is_file():
            removed_from_state.add(rel_path)
            continue
        cur_bytes = file_path.read_bytes()
        if sha256_bytes(cur_bytes) == meta.sha256 and meta.managed:
            why = (
                "Derived from removed package 'ag-kit' and unmodified"
                if is_derived_ag_kit and not is_direct
                else f"Owned exclusively by {meta.source_package} and unmodified"
            )
            candidate_removals.append(
                PlanEntry(
                    rel_path=rel_path,
                    action="remove",
                    reason=why,
                    owner=meta.owner,
                    base_hash=meta.sha256,
                )
            )
        else:
            candidate_preserved.append(
                PlanEntry(
                    rel_path=rel_path,
                    action="preserve_local",
                    reason=f"User-modified file preserved on removal of {meta.source_package}",
                    owner=meta.owner,
                    base_hash=meta.sha256,
                )
            )

    # Dependent-source & declared-dependency safety net (Findings #2/#3):
    # - Check declared PackageRegistry dependencies of all remaining installed/enabled packages.
    # - Scan all retained skills/agents (including locally edited files and newly blocked packages)
    #   to a fixed point for root-relative paths and relative Markdown links.
    # - Enforce the Antislop core requirement for EVERY retained specialization.
    # - Fail closed if any retained skill/agent cannot be read.
    planned_removal_set = {e.rel_path for e in candidate_removals}
    referenced_by_retained: Dict[str, List[str]] = {}
    declared_dep_conflicts: Dict[str, Tuple[str, str]] = {}
    unreadable_wrappers: Dict[str, str] = {}
    blocked_packages: set[str] = set()
    if planned_removal_set or targets:
        from ag_init.registry import scan_skill_inventory

        pkg_reg = PackageRegistry(project_dir=root if root.exists() else None)
        installed_pkg_ids = set(state.packages.keys()) | set(config.enabled_integrations)

        all_wrapper_paths: List[Path] = []
        skill_name_by_path: Dict[str, str] = {}
        scan_dir_errors: List[Tuple[str, str]] = []
        if (root / ".codex" / "agents").is_dir():
            all_wrapper_paths.extend(sorted((root / ".codex" / "agents").glob("*.toml")))
        skill_roots = {
            label: root / label
            for label in (".agents/skills", ".codex/skills", ".gemini/skills")
            if (root / label).is_dir()
        }
        if skill_roots:
            inv = scan_skill_inventory(skill_roots)
            for err in inv.get("scan_errors", []):
                err_path = Path(err["path"])
                try:
                    err_rel = err_path.resolve().relative_to(root).as_posix()
                except ValueError:
                    err_rel = err_path.name or ".agents/skills"
                scan_dir_errors.append((err_rel, err["error"]))
            for item in inv["entries"]:
                all_wrapper_paths.append(root / Path(*item["skill_md"].split("/")))
                skill_name_by_path[item["skill_md"]] = item["name"]

        if scan_dir_errors:
            blocked_packages |= targets

        all_wrapper_rels: set[str] = {p.relative_to(root).as_posix() for p in all_wrapper_paths}
        wrapper_text_cache: Dict[str, str] = {}
        wrapper_read_errors: Dict[str, str] = {}
        wrapper_refs_cache: Dict[str, set[str]] = {}

        def _add_ref(target_rel: str, referrer_rel: str) -> None:
            lst = referenced_by_retained.setdefault(target_rel, [])
            if referrer_rel not in lst:
                lst.append(referrer_rel)

        while not scan_dir_errors:
            changed = False
            current_targets = targets - blocked_packages
            current_removed = {
                rel for rel in planned_removal_set if _package_for_path(rel) not in blocked_packages
            }

            # A. Declared package dependencies of remaining installed/enabled packages
            if current_targets:
                for dep_owner, dep_pkg, reason in pkg_reg.check_dependency_issues(
                    installed_pkg_ids,
                    excluded_packages=config.excluded_packages,
                    removing_packages=current_targets,
                ):
                    if dep_pkg in current_targets and dep_pkg not in blocked_packages:
                        blocked_packages.add(dep_pkg)
                        declared_dep_conflicts[dep_pkg] = (dep_owner, reason)
                        changed = True

            # Refresh removed set if declared dependencies blocked additional packages
            if changed:
                continue

            current_retained_rels = sorted(all_wrapper_rels - current_removed)

            # B. File-level references from every retained skill/agent and reachable local Markdown guide
            for w_rel in current_retained_rels:
                if w_rel not in wrapper_text_cache and w_rel not in wrapper_read_errors:
                    try:
                        w_text = (root / Path(*w_rel.split("/"))).read_text(encoding="utf-8", errors="replace")
                        wrapper_text_cache[w_rel] = w_text
                        wrapper_refs_cache[w_rel] = _resolve_local_markdown_refs(w_rel, w_text)
                    except OSError as exc:
                        wrapper_read_errors[w_rel] = str(exc)
                if w_rel in wrapper_read_errors:
                    unreadable_wrappers[w_rel] = wrapper_read_errors[w_rel]
                    if targets - blocked_packages:
                        blocked_packages |= targets
                        changed = True
                    continue
                w_text = wrapper_text_cache[w_rel]
                local_refs = wrapper_refs_cache[w_rel]
                # Follow reachable project-local Markdown guides (e.g. sibling guide.md) safely (Finding #4).
                for target_rel in sorted(local_refs):
                    if not target_rel.endswith(".md") or target_rel in all_wrapper_rels or target_rel in current_removed:
                        continue
                    try:
                        resolved_guide = resolve_safe_path(root, target_rel)
                    except PathSafetyError:
                        continue
                    if resolved_guide.is_file():
                        all_wrapper_rels.add(target_rel)
                        changed = True
                for cand in current_removed:
                    if cand in w_text or cand in local_refs:
                        _add_ref(cand, w_rel)
                        pkg = _package_for_path(cand)
                        if pkg and pkg not in blocked_packages:
                            blocked_packages.add(pkg)
                            changed = True

            # C. Antislop core requirement by canonical skill name across all active discovery roots
            retained_cores = [
                rel
                for rel in current_retained_rels
                if skill_name_by_path.get(rel) == "antislop"
            ]
            if not retained_cores:
                removed_cores = [
                    cand for cand in current_removed if skill_name_by_path.get(cand) == "antislop"
                ]
                if removed_cores:
                    for ret_rel in current_retained_rels:
                        if skill_name_by_path.get(ret_rel, "").startswith("antislop-"):
                            for core_rel in removed_cores:
                                _add_ref(core_rel, ret_rel)
                                core_pkg = _package_for_path(core_rel)
                                if core_pkg and core_pkg not in blocked_packages:
                                    blocked_packages.add(core_pkg)
                                    changed = True

            if not changed:
                break

    # Emit conflict entries for inaccessible skill dirs, unreadable retained skills,
    # declared package dependencies, and referenced files; leave blocked packages intact.
    if planned_removal_set or targets:
        for err_rel, err_msg in scan_dir_errors:
            plan.entries.append(
                PlanEntry(
                    rel_path=err_rel,
                    action="conflict",
                    reason=f"Cannot enumerate skill directory '{err_rel}' ({err_msg}); removal cancelled safely.",
                    owner="packages-remove",
                )
            )
    for w_rel, err in sorted(unreadable_wrappers.items()):
        plan.entries.append(
            PlanEntry(
                rel_path=w_rel,
                action="conflict",
                reason=f"Cannot inspect retained skill/agent '{w_rel}' ({err}); removal cancelled safely.",
                owner="packages-remove",
            )
        )
    for dep_pkg, (dep_owner, reason) in sorted(declared_dep_conflicts.items()):
        plan.entries.append(
            PlanEntry(
                rel_path=CONFIG_REL_PATH,
                action="conflict",
                reason=reason,
                owner=dep_owner,
            )
        )

    for entry in candidate_removals:
        pkg = _package_for_path(entry.rel_path)
        if pkg in blocked_packages:
            if entry.rel_path in referenced_by_retained:
                refs_list = ", ".join(referenced_by_retained[entry.rel_path][:3])
                plan.entries.append(
                    PlanEntry(
                        rel_path=entry.rel_path,
                        action="preserve_local",
                        reason=f"Source preserved because retained wrapper(s) still reference it: {refs_list}",
                        owner=entry.owner,
                        base_hash=entry.base_hash,
                    )
                )
                plan.entries.append(
                    PlanEntry(
                        rel_path=entry.rel_path,
                        action="conflict",
                        reason=f"Cannot cleanly remove '{entry.rel_path}' while retained wrapper(s) reference it: {refs_list}",
                        owner=entry.owner,
                    )
                )
            continue
        plan.entries.append(entry)
        next_state.remove_file(entry.rel_path)

    for entry in candidate_preserved:
        if _package_for_path(entry.rel_path) not in blocked_packages:
            plan.entries.append(entry)

    for rel_path in sorted(removed_from_state):
        if _package_for_path(rel_path) not in blocked_packages:
            next_state.remove_file(rel_path)

    effective_targets = targets - blocked_packages
    if not effective_targets:
        return ApplyReport(plan=plan, dry_run=dry_run)

    for pid in sorted(effective_targets):
        next_state.packages.pop(pid, None)
        spec = pkg_reg.get(pid)
        if pid in ("ag-kit", "antislop-ai") or (spec and spec.default_installed):
            if pid not in config.excluded_packages:
                config.excluded_packages.append(pid)
        if pid in config.enabled_integrations:
            config.enabled_integrations.remove(pid)

    post_ag_kit_enabled = "ag-kit" not in config.excluded_packages and (
        "ag-kit" in next_state.packages or (root / ".agents" / "agent").is_dir()
    )
    post_impeccable_enabled = "impeccable" not in config.excluded_packages and (
        "impeccable" in next_state.packages or (root / ".agents" / "skills" / "impeccable").is_dir()
    )

    # Reconcile instruction blocks (AGENTS.md / GEMINI.md) inside the same ChangePlan
    extra_blocks_by_file: Dict[str, List[Tuple[str, str, str]]] = {}
    for rt in config.runtimes:
        adapter = get_adapter(rt)
        proj = adapter.project(
            root,
            staged_agents_files={},
            selected_workflows=config.effective_workflows(),
            known_workflows=next_state.known_workflows,
            impeccable_enabled=post_impeccable_enabled,
            ag_kit_enabled=post_ag_kit_enabled,
            codex_hooks=config.codex_hooks,
            codex_mcp=config.codex_mcp,
        )
        for md_rel, block_tuple in proj.instruction_blocks.items():
            extra_blocks_by_file.setdefault(md_rel, []).append(block_tuple)

    rule_registry = RuleRegistry(project_dir=root if root.exists() else None)
    agents_md_path = resolve_safe_path(root, "AGENTS.md")
    if agents_md_path.is_file():
        existing_agents_md = agents_md_path.read_text(encoding="utf-8")
        active_rules = _select_active_rules(rule_registry, config, only_installed_in=existing_agents_md)
        rendered_agents_md, _ = build_merged_markdown(
            existing_agents_md,
            active_rules,
            config=config,
            ag_kit_enabled=post_ag_kit_enabled,
            impeccable_enabled=post_impeccable_enabled,
            extra_blocks=extra_blocks_by_file.get("AGENTS.md"),
            remove_rule_ids=config.excluded_rules,
        )
        if "antislop-ai" in targets or "antislop-ai" not in next_state.packages:
            planned_removed_set = {e.rel_path for e in plan.entries if e.action == "remove"}
            rendered_agents_md, as_warns = _reconcile_antislop_pointer_block(
                rendered_agents_md, root, removed_paths=planned_removed_set
            )
            plan.warnings.extend(as_warns)
        if rendered_agents_md != existing_agents_md:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="update",
                    reason="Reconciled rules & runtime guidance after package removal",
                    owner="ag-init-rules",
                    content=rendered_agents_md.encode("utf-8"),
                )
            )

    for md_rel, blocks in sorted(extra_blocks_by_file.items()):
        if md_rel == "AGENTS.md":
            continue
        md_path = resolve_safe_path(root, md_rel)
        if md_path.is_file():
            existing_md = md_path.read_text(encoding="utf-8")
            rendered_md, _ = build_merged_markdown(
                existing_md,
                [],
                config=config,
                ag_kit_enabled=post_ag_kit_enabled,
                impeccable_enabled=post_impeccable_enabled,
                extra_blocks=blocks,
            )
            if rendered_md != existing_md:
                plan.entries.append(
                    PlanEntry(
                        rel_path=md_rel,
                        action="update",
                        reason=f"Reconciled {md_rel} after package removal",
                        owner="ag-init-runtime",
                        content=rendered_md.encode("utf-8"),
                    )
                )

    plan.entries.append(
        PlanEntry(
            rel_path=CONFIG_REL_PATH,
            action="update" if (root / CONFIG_REL_PATH).is_file() else "add",
            reason="Record removed/excluded packages",
            owner="ag-init",
            content=config.to_yaml().encode("utf-8"),
        )
    )
    next_state.touch()
    plan.entries.append(
        PlanEntry(
            rel_path=STATE_REL_PATH,
            action="update" if (root / STATE_REL_PATH).is_file() else "add",
            reason="Update generated state after package removal",
            owner="ag-init",
            content=next_state.to_json().encode("utf-8"),
        )
    )
    return apply_plan(plan, dry_run=dry_run)
