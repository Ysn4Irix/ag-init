"""Offline compatibility check, repair preview/sync, and independent verification."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ag_init import _toml
from ag_init.adapters.antigravity import (
    ANTIGRAVITY_AGENTS_DIR_REL,
    ANTIGRAVITY_GUARD_WRAPPER_REL,
    ANTIGRAVITY_HOOKS_REL,
    ANTIGRAVITY_VALIDATOR_REL,
    antigravity_hooks_has_review,
    inspect_antigravity_hooks,
)
from ag_init.config import (
    CONFIG_REL_PATH,
    ConfigError,
    ProjectConfig,
    detect_legacy_runtimes,
    load_project_config,
)
from ag_init.fs_ops import (
    BackupError,
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_VALIDATION,
    MarkerValidationError,
    PathSafetyError,
    PlanApplyError,
    resolve_safe_path,
)
from ag_init.kit_catalog import build_kit_catalog, collect_effective_agents_files
from ag_init.registry import scan_skill_inventory
from ag_init.runner import check_prerequisites
from ag_init.workflow_skills import select_workflows
from ag_init.workspace import WorkspaceOperationResult, execute_workspace_operation


@dataclass
class CompatibilityFinding:
    code: str
    runtime: str
    path: str
    severity: str  # "error" | "warning" | "info"
    observed: str
    expected: str
    remedy: str


def _exit_code_for_findings(findings: List[CompatibilityFinding]) -> Tuple[int, str]:
    has_err = any(f.severity == "error" for f in findings)
    has_warn = any(f.severity == "warning" for f in findings)
    if has_err:
        return EXIT_VALIDATION, "errors"
    if has_warn:
        return EXIT_CONFLICT, "conflicts"
    return EXIT_OK, "pass"


def check_compatibility(project_dir: Path, *, verify_files: bool = False) -> Dict[str, Any]:
    """Run read-only offline compatibility checks comparing workspace against config."""
    root = project_dir.resolve()
    findings: List[CompatibilityFinding] = []
    cfg: Optional[ProjectConfig] = None
    inferred_runtimes: List[str] = []

    cfg_path = root / CONFIG_REL_PATH
    if cfg_path.is_file():
        try:
            cfg = load_project_config(root)
        except ConfigError as exc:
            findings.append(
                CompatibilityFinding(
                    code="invalid_config",
                    runtime="shared",
                    path=CONFIG_REL_PATH,
                    severity="error",
                    observed=str(exc),
                    expected="Valid .ag-init/config.yaml",
                    remedy="Fix YAML syntax or schema errors in .ag-init/config.yaml.",
                )
            )
    else:
        inferred_runtimes = detect_legacy_runtimes(root)
        findings.append(
            CompatibilityFinding(
                code="missing_config",
                runtime="shared",
                path=CONFIG_REL_PATH,
                severity="warning",
                observed=f"No config file; inferred runtimes={','.join(inferred_runtimes)}",
                expected="Persisted .ag-init/config.yaml",
                remedy="Run `ag-init init --runtime <runtimes> --skip-upstream` explicitly before compatibility sync.",
            )
        )

    runtimes = cfg.runtimes if cfg else inferred_runtimes
    ag_kit_enabled = True if cfg is None else ("ag-kit" not in cfg.excluded_packages)
    prereqs = check_prerequisites()

    # 1. Competing skill directories (never execute hooks)
    skill_roots = {
        label: root / label
        for label in (".agents/skills", ".codex/skills", ".gemini/skills", ".agent/skills")
        if (root / label).is_dir()
    }
    inv = scan_skill_inventory(skill_roots)
    for scan_err in inv.get("scan_errors", []):
        findings.append(
            CompatibilityFinding(
                code="skill_scan_error",
                runtime="shared",
                path=str(scan_err.get("path", "")),
                severity="error",
                observed=str(scan_err.get("error", "unreadable skill directory")),
                expected="Readable skill directory within workspace",
                remedy="Fix directory permissions or remove the broken path.",
            )
        )
    for dup in inv["duplicates"]:
        findings.append(
            CompatibilityFinding(
                code="duplicate_skill",
                runtime="shared",
                path=", ".join(dup["locations"]),
                severity="warning",
                observed=f"Duplicate skill '{dup['skill']}' across {len(dup['locations'])} locations",
                expected="One canonical copy in `.agents/skills/`",
                remedy="Run `ag-init migrate --dry-run` or remove the duplicate copy.",
            )
        )

    # 2. Catalog, specialist generation, and workflow skill coverage
    eff_files = collect_effective_agents_files(root, {}, ag_kit_enabled=ag_kit_enabled)
    catalog = build_kit_catalog(root, eff_files) if ag_kit_enabled else None
    if catalog is not None:
        for err in catalog.errors:
            findings.append(
                CompatibilityFinding(
                    code="catalog_error",
                    runtime="shared",
                    path=".agents",
                    severity="error",
                    observed=err,
                    expected="Unique valid AG Kit role/workflow files",
                    remedy="Fix duplicate or unsafe files reported in the message.",
                )
            )
        for warn in catalog.warnings:
            findings.append(
                CompatibilityFinding(
                    code="unresolved_dependency",
                    runtime="shared",
                    path=".agents",
                    severity="warning",
                    observed=warn,
                    expected="All declared skills/agents exist in the checkout",
                    remedy="Install the missing skill/agent or remove the stale reference.",
                )
            )

        selected_wfs = cfg.effective_workflows() if cfg else []
        chosen_wfs, _, _ = select_workflows(
            catalog,
            selected_workflows=selected_wfs,
            known_workflows=[],
        )

        # Antigravity specialists & shared workflows
        if "antigravity" in runtimes:
            for role in catalog.agents:
                ag_rel = f"{ANTIGRAVITY_AGENTS_DIR_REL}/{role.slug}.md"
                try:
                    ag_role_path = resolve_safe_path(root, ag_rel)
                except PathSafetyError as exc:
                    findings.append(
                        CompatibilityFinding(
                            code="unsafe_path",
                            runtime="antigravity",
                            path=ag_rel,
                            severity="error",
                            observed=str(exc),
                            expected="Regular file contained in workspace",
                            remedy="Replace symlink/junction with a regular file inside the workspace.",
                        )
                    )
                    continue
                if not ag_role_path.is_file():
                    findings.append(
                        CompatibilityFinding(
                            code="missing_antigravity_agent",
                            runtime="antigravity",
                            path=ag_rel,
                            severity="warning",
                            observed="Missing",
                            expected="Generated native Antigravity specialist",
                            remedy="Run `ag-init compatibility sync`.",
                        )
                    )
                elif verify_files:
                    try:
                        text = ag_role_path.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        findings.append(
                            CompatibilityFinding(
                                code="invalid_antigravity_agent",
                                runtime="antigravity",
                                path=ag_rel,
                                severity="error",
                                observed=f"Unreadable file ({exc})",
                                expected="Readable UTF-8 Markdown with YAML frontmatter",
                                remedy="Fix file encoding/permissions or regenerate with `ag-init compatibility sync`.",
                            )
                        )
                        continue
                    if not text.startswith("---"):
                        findings.append(
                            CompatibilityFinding(
                                code="invalid_antigravity_agent",
                                runtime="antigravity",
                                path=ag_rel,
                                severity="error",
                                observed="Missing YAML frontmatter",
                                expected="Valid YAML frontmatter",
                                remedy="Regenerate with `ag-init compatibility sync`.",
                            )
                        )
                    else:
                        try:
                            meta = yaml.safe_load(text.split("---", 2)[1])
                            if not isinstance(meta, dict) or not meta.get("name"):
                                raise ValueError("missing name")
                        except (yaml.YAMLError, ValueError, IndexError) as exc:
                            findings.append(
                                CompatibilityFinding(
                                    code="invalid_antigravity_agent",
                                    runtime="antigravity",
                                    path=ag_rel,
                                    severity="error",
                                    observed=f"Invalid frontmatter ({exc})",
                                    expected="Valid YAML frontmatter with name",
                                    remedy="Fix frontmatter or regenerate with `ag-init compatibility sync`.",
                                )
                            )

        # Codex specialists & invocation policies
        if "codex" in runtimes:
            for role in catalog.agents:
                cx_rel = f".codex/agents/{role.slug}.toml"
                try:
                    cx_role_path = resolve_safe_path(root, cx_rel)
                except PathSafetyError as exc:
                    findings.append(
                        CompatibilityFinding(
                            code="unsafe_path",
                            runtime="codex",
                            path=cx_rel,
                            severity="error",
                            observed=str(exc),
                            expected="Regular file contained in workspace",
                            remedy="Replace symlink/junction with a regular file inside the workspace.",
                        )
                    )
                    continue
                if not cx_role_path.is_file():
                    findings.append(
                        CompatibilityFinding(
                            code="missing_codex_agent",
                            runtime="codex",
                            path=cx_rel,
                            severity="warning",
                            observed="Missing",
                            expected="Generated native Codex TOML role",
                            remedy="Run `ag-init compatibility sync`.",
                        )
                    )
                elif verify_files:
                    try:
                        _toml.loads(cx_role_path.read_text(encoding="utf-8"))
                    except Exception as exc:
                        findings.append(
                            CompatibilityFinding(
                                code="invalid_codex_agent",
                                runtime="codex",
                                path=cx_rel,
                                severity="error",
                                observed=f"Invalid TOML ({exc})",
                                expected="Valid TOML agent definition",
                                remedy="Fix TOML syntax or regenerate with `ag-init compatibility sync`.",
                            )
                        )

        if "antigravity" in runtimes or "codex" in runtimes:
            for wf in chosen_wfs:
                wf_md = root / ".agents" / "skills" / f"ag-{wf.slug}" / "SKILL.md"
                if not wf_md.is_file():
                    findings.append(
                        CompatibilityFinding(
                            code="missing_workflow_skill",
                            runtime="shared",
                            path=f".agents/skills/ag-{wf.slug}/SKILL.md",
                            severity="warning",
                            observed="Missing",
                            expected="Shared workflow SKILL.md",
                            remedy="Run `ag-init compatibility sync`.",
                        )
                    )
                if "codex" in runtimes:
                    wf_yaml = root / ".agents" / "skills" / f"ag-{wf.slug}" / "agents" / "openai.yaml"
                    if not wf_yaml.is_file():
                        findings.append(
                            CompatibilityFinding(
                                code="missing_codex_workflow_policy",
                                runtime="codex",
                                path=f".agents/skills/ag-{wf.slug}/agents/openai.yaml",
                                severity="warning",
                                observed="Missing",
                                expected="Codex invocation policy YAML",
                                remedy="Run `ag-init compatibility sync`.",
                            )
                        )

    # 3. Hook wiring & review trigger consistency
    try:
        hooks_path = resolve_safe_path(root, ANTIGRAVITY_HOOKS_REL)
    except PathSafetyError as exc:
        findings.append(
            CompatibilityFinding(
                code="unsafe_path",
                runtime="antigravity",
                path=ANTIGRAVITY_HOOKS_REL,
                severity="error",
                observed=str(exc),
                expected="Regular file contained in workspace",
                remedy="Replace symlink/junction with a regular file inside the workspace.",
            )
        )
        hooks_path = None
    if hooks_path is not None and hooks_path.is_file():
        try:
            hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            findings.append(
                CompatibilityFinding(
                    code="invalid_hooks_json",
                    runtime="antigravity",
                    path=ANTIGRAVITY_HOOKS_REL,
                    severity="error",
                    observed=f"Invalid JSON ({exc})",
                    expected="Valid JSON native named-group hook file",
                    remedy="Fix JSON syntax or restore from `.ag-init-backups/`.",
                )
            )
        else:
            info = inspect_antigravity_hooks(hooks_data)
            if info["layout"] == "invalid":
                findings.append(
                    CompatibilityFinding(
                        code="invalid_hooks_json",
                        runtime="antigravity",
                        path=ANTIGRAVITY_HOOKS_REL,
                        severity="error",
                        observed="Root JSON value is not an object",
                        expected="Valid JSON object with native named-group entries",
                        remedy="Fix JSON structure or restore from `.ag-init-backups/`.",
                    )
                )
            elif info["layout"] == "legacy_flat":
                findings.append(
                    CompatibilityFinding(
                        code="legacy_antigravity_hooks",
                        runtime="antigravity",
                        path=ANTIGRAVITY_HOOKS_REL,
                        severity="warning",
                        observed="legacy_flat schema",
                        expected="native_named schema with ag-init-guard",
                        remedy="Run `ag-init compatibility sync`.",
                    )
                )
            elif info["layout"] == "mixed":
                findings.append(
                    CompatibilityFinding(
                        code="mixed_antigravity_hooks",
                        runtime="antigravity",
                        path=ANTIGRAVITY_HOOKS_REL,
                        severity="warning",
                        observed="mixed flat/named schema",
                        expected="native_named schema",
                        remedy="Convert custom entries to named groups manually.",
                    )
                )
            if info["has_guard"] and info["guard_enabled"]:
                if not prereqs.node_available:
                    findings.append(
                        CompatibilityFinding(
                            code="missing_node",
                            runtime="antigravity",
                            path=ANTIGRAVITY_HOOKS_REL,
                            severity="warning",
                            observed="node not found on PATH",
                            expected="node available to launch ag-init-guard",
                            remedy="Install Node.js LTS or verify host PATH.",
                        )
                    )
                if not (root / ANTIGRAVITY_GUARD_WRAPPER_REL).is_file():
                    findings.append(
                        CompatibilityFinding(
                            code="missing_guard_wrapper",
                            runtime="antigravity",
                            path=ANTIGRAVITY_GUARD_WRAPPER_REL,
                            severity="warning",
                            observed="Missing",
                            expected="Packaged ag-init-guard.mjs wrapper",
                            remedy="Run `ag-init compatibility sync`.",
                        )
                    )
                if not (root / ANTIGRAVITY_VALIDATOR_REL).is_file():
                    findings.append(
                        CompatibilityFinding(
                            code="missing_guard_evaluator",
                            runtime="antigravity",
                            path=ANTIGRAVITY_VALIDATOR_REL,
                            severity="warning",
                            observed="Missing",
                            expected="AG Kit validate-tool-call.mjs evaluator",
                            remedy="Run `ag-init update` to restore the evaluator.",
                        )
                    )
            if cfg and cfg.review.enabled and cfg.review.mode == "t3code" and antigravity_hooks_has_review(hooks_data):
                findings.append(
                    CompatibilityFinding(
                        code="duplicate_review_trigger",
                        runtime="shared",
                        path=ANTIGRAVITY_HOOKS_REL,
                        severity="warning",
                        observed="Native Stop hook active while review.mode is t3code",
                        expected="At most one active review trigger",
                        remedy="Run `ag-init compatibility sync`.",
                    )
                )

    exit_code, static_status = _exit_code_for_findings(findings)
    return {
        "project_dir": str(root),
        "runtimes": runtimes,
        "profile": cfg.profile if cfg else "unknown",
        "static_status": static_status,
        "live_status": "not_run",
        "exit_code": exit_code,
        "summary": {
            "errors": sum(1 for f in findings if f.severity == "error"),
            "warnings": sum(1 for f in findings if f.severity == "warning"),
            "info": sum(1 for f in findings if f.severity == "info"),
            "skills_unique": inv["unique_names"],
        },
        "findings": [asdict(f) for f in findings],
    }


def sync_compatibility(
    project_dir: Path,
    *,
    dry_run: bool = False,
) -> Tuple[Optional[WorkspaceOperationResult], Optional[str], int]:
    """Repair compatibility projections via the shared ChangePlan without upgrading packages or running reviews."""
    root = project_dir.resolve()
    try:
        cfg = load_project_config(root)
    except (ConfigError, PathSafetyError) as exc:
        return None, str(exc), EXIT_VALIDATION
    if cfg is None:
        inferred = detect_legacy_runtimes(root)
        return (
            None,
            f"Missing {CONFIG_REL_PATH} (inferred runtimes: {', '.join(inferred)}). "
            "Run `ag-init init --runtime <runtimes> --skip-upstream` explicitly before compatibility sync.",
            EXIT_VALIDATION,
        )
    try:
        res = execute_workspace_operation(
            root,
            cfg,
            reason="compatibility-sync",
            skip_upstream=True,
            dry_run=dry_run,
            only_installed_rules=(root / "AGENTS.md").is_file(),
            restore_missing_owners={"antigravity-adapter", "codex-adapter", "ag-init-workflows"},
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, BackupError, PlanApplyError, ValueError) as exc:
        return None, str(exc), EXIT_VALIDATION
    return res, None, res.exit_code


def verify_compatibility(project_dir: Path) -> Dict[str, Any]:
    """Independently parse installed compatibility files and check wiring (offline, no provider launch)."""
    return check_compatibility(project_dir, verify_files=True)
