"""Read-only status, doctor, measure, and session handoff diagnostics."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from ag_init import _toml
from ag_init.adapters.codex import LEGACY_CODEX_START
from ag_init.config import (
    CONFIG_REL_PATH,
    LOCAL_REGISTRY_REL_PATH,
    STATE_REL_PATH,
    ConfigError,
    load_project_config,
    load_project_state,
)
from ag_init.fs_ops import (
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_VALIDATION,
    MarkerValidationError,
    list_backups,
    resolve_safe_path,
    sha256_bytes,
)
from ag_init.registry import PackageRegistry, RegistryError, detect_skill_collisions, scan_skill_inventory
from ag_init.rules_merger import validate_markers
from ag_init.runner import check_prerequisites, run_command

_UNRESOLVED_PLACEHOLDER_RE = re.compile(
    r"\{(?:language_in|language_out|badges_directive|git_policy_directive|profile_[a-z_]+)\}"
)
_REF_PATH_RE = re.compile(r"`((?:\.agents|\.codex|\.gemini|docs)/[A-Za-z0-9_./-]+)`")


@dataclass
class DoctorFinding:
    severity: str  # "error" | "warning" | "info"
    code: str
    message: str
    path: str = ""
    fix: str = ""


def _compute_drift(root: Path, state_files: Dict[str, Any]) -> Dict[str, List[str]]:
    modified: List[str] = []
    deleted: List[str] = []
    for rel_path, meta in sorted(state_files.items()):
        try:
            target = resolve_safe_path(root, rel_path)
        except ValueError:
            modified.append(rel_path)
            continue
        if not target.is_file():
            deleted.append(rel_path)
        elif sha256_bytes(target.read_bytes()) != meta.sha256:
            modified.append(rel_path)
    return {"modified": modified, "deleted": deleted}


def collect_status(project_dir: Path) -> Dict[str, Any]:
    """Collect read-only workspace status dictionary."""
    root = project_dir.resolve()
    config_error: Optional[str] = None
    cfg = None
    try:
        cfg = load_project_config(root)
    except ConfigError as exc:
        config_error = str(exc)

    state_error: Optional[str] = None
    state = None
    try:
        state = load_project_state(root)
    except ConfigError as exc:
        state_error = str(exc)

    backups = list_backups(root) if root.is_dir() else []
    drift = _compute_drift(root, state.managed_files) if state else {"modified": [], "deleted": []}

    packages_summary = []
    if state:
        for pid, pkg in sorted(state.packages.items()):
            packages_summary.append(
                {
                    "id": pid,
                    "version": pkg.version,
                    "source": pkg.source,
                    "integrity": pkg.integrity,
                    "destination": pkg.destination,
                    "skills_count": len(pkg.skills),
                }
            )

    return {
        "project_dir": str(root),
        "initialized": cfg is not None or (root / "AGENTS.md").is_file(),
        "config_present": cfg is not None,
        "config_error": config_error,
        "state_error": state_error,
        "runtimes": cfg.runtimes if cfg else [],
        "profile": cfg.profile if cfg else "unknown",
        "language_in": cfg.language_in if cfg else None,
        "language_out": cfg.language_out if cfg else None,
        "badges": cfg.badges if cfg else None,
        "git_policy": cfg.git_policy if cfg else None,
        "t3code": bool(cfg.t3code) if cfg else False,
        "review": {
            "enabled": bool(cfg.review.enabled) if cfg else False,
            "mode": cfg.review.mode if cfg else "t3code",
            "model": cfg.review.model if cfg else "gpt-6.3-astra",
            "fallback": cfg.review.fallback if cfg else "disabled",
        },
        "excluded_packages": cfg.excluded_packages if cfg else [],
        "packages": packages_summary,
        "drift": drift,
        "backups": {
            "count": len(backups),
            "latest_id": backups[0].id if backups else None,
            "restorable_count": sum(1 for b in backups if b.restorable),
        },
        "known_workflows": state.known_workflows if state else [],
    }


def _check_toml_file(path: Path, rel: str, findings: List[DoctorFinding]) -> None:
    try:
        _toml.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        findings.append(
            DoctorFinding(
                severity="error",
                code="invalid_toml",
                message=f"Invalid TOML syntax: {exc}",
                path=rel,
                fix="Regenerate with `ag-init update` or fix the syntax manually.",
            )
        )


def _check_yaml_file(path: Path, rel: str, findings: List[DoctorFinding]) -> None:
    try:
        yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        findings.append(
            DoctorFinding(
                severity="error",
                code="invalid_yaml",
                message=f"Invalid YAML syntax: {exc}",
                path=rel,
                fix="Fix the YAML syntax or restore a prior backup via `ag-init backups list`.",
            )
        )


def _check_json_file(path: Path, rel: str, findings: List[DoctorFinding]) -> None:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        findings.append(
            DoctorFinding(
                severity="error",
                code="invalid_json",
                message=f"Invalid JSON syntax: {exc}",
                path=rel,
                fix="Fix the JSON syntax or restore a prior backup via `ag-init backups list`.",
            )
        )


def run_doctor(project_dir: Path) -> Dict[str, Any]:
    """Run read-only workspace health checks with actionable fixes and documented exit codes."""
    root = project_dir.resolve()
    findings: List[DoctorFinding] = []

    # 1. System prerequisites
    prereqs = check_prerequisites()
    if not prereqs.node_available or not prereqs.npx_available:
        findings.append(
            DoctorFinding(
                severity="info",
                code="missing_node",
                message="Node.js/npx not found on PATH; offline fallback or GitHub archives will be used.",
                fix="Install Node.js LTS only if you want live npm updates.",
            )
        )

    # 2. Config / state / local registry validation
    cfg = None
    cfg_path = root / CONFIG_REL_PATH
    if cfg_path.is_file():
        _check_yaml_file(cfg_path, CONFIG_REL_PATH, findings)
        try:
            cfg = load_project_config(root)
        except ConfigError as exc:
            findings.append(
                DoctorFinding(
                    severity="error",
                    code="invalid_config",
                    message=str(exc),
                    path=CONFIG_REL_PATH,
                    fix=f"Fix {CONFIG_REL_PATH} or restore from `.ag-init-backups/`.",
                )
            )
    else:
        findings.append(
            DoctorFinding(
                severity="warning",
                code="missing_config",
                message=f"{CONFIG_REL_PATH} not found (legacy or uninitialized workspace).",
                path=CONFIG_REL_PATH,
                fix="Run `ag-init migrate --dry-run` or `ag-init --skip-upstream` to create it.",
            )
        )

    state_path = root / STATE_REL_PATH
    if state_path.is_file():
        _check_json_file(state_path, STATE_REL_PATH, findings)

    local_reg_path = root / LOCAL_REGISTRY_REL_PATH
    if local_reg_path.is_file():
        _check_yaml_file(local_reg_path, LOCAL_REGISTRY_REL_PATH, findings)

    try:
        pkg_reg = PackageRegistry(project_dir=root if root.is_dir() else None)
        if cfg:
            for pkg_id in cfg.enabled_integrations:
                spec = pkg_reg.get(pkg_id)
                if not spec:
                    findings.append(
                        DoctorFinding(
                            severity="error",
                            code="missing_package",
                            message=f"Enabled package '{pkg_id}' is not in registry.",
                            path=CONFIG_REL_PATH,
                            fix=f"Declare '{pkg_id}' in {LOCAL_REGISTRY_REL_PATH} or remove it from config.",
                        )
                    )
                else:
                    for rt in cfg.runtimes:
                        if rt not in spec.runtimes:
                            findings.append(
                                DoctorFinding(
                                    severity="error",
                                    code="incompatible_runtime",
                                    message=f"Package '{pkg_id}' does not support runtime '{rt}'.",
                                    path=CONFIG_REL_PATH,
                                    fix=f"Remove '{pkg_id}' or change configured runtimes.",
                                )
                            )
            state_for_deps = None
            if state_path.is_file():
                try:
                    state_for_deps = load_project_state(root)
                except Exception:
                    state_for_deps = None
            active_pkgs = set(cfg.enabled_integrations) | (
                set(state_for_deps.packages.keys()) if state_for_deps else set()
            )
            for dep_owner, dep_pkg, dep_reason in pkg_reg.check_dependency_issues(
                active_pkgs,
                excluded_packages=cfg.excluded_packages,
                installed_ids=state_for_deps.packages.keys() if state_for_deps is not None else None,
            ):
                is_uninstalled = "is not installed" in dep_reason
                findings.append(
                    DoctorFinding(
                        severity="error",
                        code="missing_dependency" if is_uninstalled else "broken_dependency",
                        message=dep_reason,
                        path=CONFIG_REL_PATH,
                        fix=(
                            f"Restore the source for '{dep_pkg}' and run `ag-init update --skip-upstream`, "
                            f"or remove '{dep_owner}'."
                            if is_uninstalled
                            else f"Re-enable '{dep_pkg}' (remove from excluded_packages) or remove '{dep_owner}'."
                        ),
                    )
                )
    except RegistryError as exc:
        findings.append(
            DoctorFinding(
                severity="error",
                code="invalid_registry",
                message=str(exc),
                path=LOCAL_REGISTRY_REL_PATH,
                fix=f"Fix YAML/schema errors in {LOCAL_REGISTRY_REL_PATH}.",
            )
        )

    # 3. Validate instruction files (markers, placeholders, legacy blocks, broken paths)
    for md_name in ("AGENTS.md", "GEMINI.md"):
        md_path = root / md_name
        if not md_path.is_file():
            continue
        text = md_path.read_text(encoding="utf-8", errors="replace")
        try:
            validate_markers(text)
        except MarkerValidationError as exc:
            findings.append(
                DoctorFinding(
                    severity="error",
                    code="invalid_markers",
                    message=str(exc),
                    path=md_name,
                    fix=f"Fix unbalanced/duplicate markers in {md_name} before running update.",
                )
            )
        if LEGACY_CODEX_START in text:
            findings.append(
                DoctorFinding(
                    severity="warning",
                    code="legacy_marker",
                    message="Legacy `ag-kit:codex` marker found.",
                    path=md_name,
                    fix="Run `ag-init migrate --dry-run` to preview migration to `ag-init:runtime:codex`.",
                )
            )
        for ph in sorted(set(_UNRESOLVED_PLACEHOLDER_RE.findall(text))):
            findings.append(
                DoctorFinding(
                    severity="error",
                    code="unresolved_placeholder",
                    message=f"Unresolved template placeholder {ph}.",
                    path=md_name,
                    fix="Run `ag-init rules sync` to re-render with current configuration.",
                )
            )
        for ref in sorted(set(_REF_PATH_RE.findall(text))):
            if "*" in ref or "<" in ref or "{" in ref or ref.endswith("/"):
                continue
            if not (root / ref).exists():
                # Skip optional docs/ or memory/ refs when excluded
                if ref == ".agents/memory/MEMORY.md" and cfg and "ag-kit" in cfg.excluded_packages:
                    continue
                if ref == "docs/engineering-reference.md":
                    continue
                findings.append(
                    DoctorFinding(
                        severity="warning",
                        code="broken_path_reference",
                        message=f"Referenced path `{ref}` does not exist.",
                        path=md_name,
                        fix="Run `ag-init update` or remove the stale reference.",
                    )
                )

    # 4. Duplicate skills across runtime directories
    skill_roots = {
        label: root / label
        for label in (".agents/skills", ".codex/skills", ".gemini/skills")
        if (root / label).is_dir()
    }
    collisions = detect_skill_collisions(skill_roots)
    for col in collisions:
        findings.append(
            DoctorFinding(
                severity="warning",
                code="duplicate_skill",
                message=f"Duplicate skill '{col['skill']}' found in: {', '.join(col['locations'])}.",
                path=col["locations"][0],
                fix="Run `ag-init migrate --dry-run` to consolidate skills into `.agents/skills/`.",
            )
        )

    # 5. Codex TOML / JSON / adapter checks
    codex_agents_dir = root / ".codex" / "agents"
    if codex_agents_dir.is_dir():
        for toml_file in sorted(codex_agents_dir.glob("*.toml")):
            rel = toml_file.relative_to(root).as_posix()
            _check_toml_file(toml_file, rel, findings)

    codex_cfg = root / ".codex" / "config.toml"
    if codex_cfg.is_file():
        _check_toml_file(codex_cfg, ".codex/config.toml", findings)

    codex_hooks = root / ".codex" / "hooks.json"
    from ag_init.adapters.codex import CODEX_HOOK_SCRIPT_REL, find_guard_script_references

    guard_script = root / Path(*CODEX_HOOK_SCRIPT_REL.split("/"))
    guard_exists = guard_script.is_file()
    hooks_refs: Optional[Dict[str, Any]] = None
    if codex_hooks.is_file():
        _check_json_file(codex_hooks, ".codex/hooks.json", findings)
        try:
            raw_hooks_text = codex_hooks.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_hooks_text = ""
        if raw_hooks_text:
            hooks_refs = find_guard_script_references(raw_hooks_text, project_dir=root)
            if hooks_refs["valid"] and hooks_refs["guard_refs"]:
                if not guard_exists:
                    findings.append(
                        DoctorFinding(
                            severity="error",
                            code="dangling_codex_hook",
                            message=(
                                f"Codex `.codex/hooks.json` registers `{CODEX_HOOK_SCRIPT_REL}`, "
                                f"but `{CODEX_HOOK_SCRIPT_REL}` is missing."
                            ),
                            path=".codex/hooks.json",
                            fix=(
                                f"Restore `{CODEX_HOOK_SCRIPT_REL}` from `.ag-init-backups/` "
                                "or remove the stale hook entry from `.codex/hooks.json`."
                            ),
                        )
                    )
                elif cfg and not cfg.codex_hooks:
                    findings.append(
                        DoctorFinding(
                            severity="warning",
                            code="codex_hook_still_registered",
                            message=(
                                "Codex hooks are disabled in config, but `.codex/hooks.json` "
                                f"still registers `{CODEX_HOOK_SCRIPT_REL}`."
                            ),
                            path=".codex/hooks.json",
                            fix=(
                                f"Verify ownership and remove the `{CODEX_HOOK_SCRIPT_REL}` "
                                "hook entry from `.codex/hooks.json` if unintended."
                            ),
                        )
                    )
            elif hooks_refs["valid"] and hooks_refs.get("ambiguous_refs"):
                findings.append(
                    DoctorFinding(
                        severity="info",
                        code="ambiguous_codex_hook_ref",
                        message=(
                            "Codex `.codex/hooks.json` contains an unresolved variable reference to "
                            "`ag_init_guard.py`; target could not be verified statically."
                        ),
                        path=".codex/hooks.json",
                        fix="Confirm the referenced script path exists if you rely on that hook.",
                    )
                )

    if cfg and "codex" in cfg.runtimes and cfg.codex_hooks:
        if not codex_hooks.is_file():
            findings.append(
                DoctorFinding(
                    severity="warning",
                    code="missing_codex_hook_registration",
                    message="Codex hooks are enabled in config, but `.codex/hooks.json` is missing.",
                    path=".codex/hooks.json",
                    fix=(
                        "Restore `.codex/hooks.json` from `.ag-init-backups/` "
                        "(or disable hooks with `ag-init update --no-codex-hooks`)."
                    ),
                )
            )
        elif hooks_refs is not None and hooks_refs["valid"] and not hooks_refs["has_managed_pre_tool_use"]:
            findings.append(
                DoctorFinding(
                    severity="warning",
                    code="missing_codex_hook_registration",
                    message=(
                        "Codex hooks are enabled in config, but `.codex/hooks.json` "
                        f"is missing the managed PreToolUse registration for `{CODEX_HOOK_SCRIPT_REL}`."
                    ),
                    path=".codex/hooks.json",
                    fix=(
                        "Restore the managed PreToolUse hook registration in `.codex/hooks.json` from `.ag-init-backups/` "
                        "(or disable hooks with `ag-init update --no-codex-hooks`)."
                    ),
                )
            )

    for openai_yaml in sorted((root / ".agents" / "skills").glob("*/agents/openai.yaml")) if (root / ".agents" / "skills").is_dir() else []:
        rel = openai_yaml.relative_to(root).as_posix()
        _check_yaml_file(openai_yaml, rel, findings)

    # 6. Check missing runtime adapters
    if cfg:
        if "gemini" in cfg.runtimes and not (root / "GEMINI.md").is_file():
            findings.append(
                DoctorFinding(
                    severity="warning",
                    code="missing_adapter",
                    message="Gemini runtime configured but GEMINI.md is missing.",
                    path="GEMINI.md",
                    fix="Run `ag-init update` to generate GEMINI.md.",
                )
            )
        if "codex" in cfg.runtimes and "ag-kit" not in cfg.excluded_packages:
            if not codex_agents_dir.is_dir() or not list(codex_agents_dir.glob("*.toml")):
                findings.append(
                    DoctorFinding(
                        severity="warning",
                        code="missing_adapter",
                        message="Codex runtime configured but native `.codex/agents/*.toml` files are missing.",
                        path=".codex/agents",
                        fix="Run `ag-init update` (or `ag-init migrate`) to generate native Codex agent TOMLs.",
                    )
                )

    # 7. T3 Code actions, native/T3 review triggers, and optional provider discovery (never fails offline)
    t3_json = root / "t3.json"
    if t3_json.is_file():
        _check_json_file(t3_json, "t3.json", findings)

    from ag_init.adapters.antigravity import (
        ANTIGRAVITY_GUARD_WRAPPER_REL,
        ANTIGRAVITY_VALIDATOR_REL,
        antigravity_hooks_has_review,
        inspect_antigravity_hooks,
    )

    ag_hooks = root / ".agents" / "hooks.json"
    ag_hooks_has_review = False
    ag_hooks_info: Optional[Dict[str, Any]] = None
    if ag_hooks.is_file():
        _check_json_file(ag_hooks, ".agents/hooks.json", findings)
        try:
            ag_data = json.loads(ag_hooks.read_text(encoding="utf-8", errors="replace"))
            ag_hooks_has_review = antigravity_hooks_has_review(ag_data)
            ag_hooks_info = inspect_antigravity_hooks(ag_data)
        except (json.JSONDecodeError, OSError):
            pass

        if ag_hooks_info is not None:
            layout = ag_hooks_info["layout"]
            if layout == "legacy_flat":
                findings.append(
                    DoctorFinding(
                        severity="warning",
                        code="legacy_antigravity_hooks",
                        message=(
                            "`.agents/hooks.json` uses the legacy flat AG Kit schema, which does not match "
                            "Antigravity's native named-group hook format; command guard protection may fail open."
                        ),
                        path=".agents/hooks.json",
                        fix="Run `ag-init update` to project the native `ag-init-guard` group and wrapper.",
                    )
                )
            elif layout == "mixed":
                findings.append(
                    DoctorFinding(
                        severity="warning",
                        code="mixed_antigravity_hooks",
                        message=(
                            "`.agents/hooks.json` mixes flat keys with custom or named hook groups; "
                            "automatic migration is paused to preserve your edits."
                        ),
                        path=".agents/hooks.json",
                        fix="Convert custom entries into native named groups (`enabled`, `PreToolUse[]`/`Stop[]` with nested `hooks[]`).",
                    )
                )
            if ag_hooks_info["has_guard"]:
                if not ag_hooks_info["guard_enabled"]:
                    findings.append(
                        DoctorFinding(
                            severity="info",
                            code="antigravity_guard_disabled",
                            message="Antigravity command guard `ag-init-guard` is present but disabled (`enabled: false`).",
                            path=".agents/hooks.json",
                            fix="Set `ag-init-guard.enabled` to `true` only if you want command-guard checks active.",
                        )
                    )
                else:
                    if not prereqs.node_available:
                        findings.append(
                            DoctorFinding(
                                severity="warning",
                                code="antigravity_guard_missing_node",
                                message=(
                                    "Antigravity `ag-init-guard` requires Node.js, which is not on PATH; "
                                    "workspace hooks that fail to launch can fail open."
                                ),
                                path=".agents/hooks.json",
                                fix="Install Node.js LTS or verify `node` is on PATH in the Antigravity host.",
                            )
                        )
                    wrapper_path = root / Path(*ANTIGRAVITY_GUARD_WRAPPER_REL.split("/"))
                    validator_path = root / Path(*ANTIGRAVITY_VALIDATOR_REL.split("/"))
                    if layout == "native_named" and not wrapper_path.is_file():
                        findings.append(
                            DoctorFinding(
                                severity="warning",
                                code="antigravity_guard_missing_wrapper",
                                message=(
                                    f"Antigravity `ag-init-guard` wrapper `{ANTIGRAVITY_GUARD_WRAPPER_REL}` is missing; "
                                    "a hook failing to launch can fail open."
                                ),
                                path=ANTIGRAVITY_GUARD_WRAPPER_REL,
                                fix="Run `ag-init update` to regenerate the guard wrapper.",
                            )
                        )
                    if not validator_path.is_file():
                        findings.append(
                            DoctorFinding(
                                severity="warning",
                                code="antigravity_guard_missing_evaluator",
                                message=(
                                    f"AG Kit evaluator `{ANTIGRAVITY_VALIDATOR_REL}` is missing; "
                                    "command guard enforcement is degraded."
                                ),
                                path=ANTIGRAVITY_VALIDATOR_REL,
                                fix="Run `ag-init update` to restore the evaluator.",
                            )
                        )
                    findings.append(
                        DoctorFinding(
                            severity="info",
                            code="antigravity_guard_unverified_live",
                            message=(
                                "Static hook JSON and script checks passed, but valid JSON does not prove "
                                "runtime enforcement (timeouts/launch errors can fail open); verify denial in a live session."
                            ),
                            path=".agents/hooks.json",
                            fix="Run a sentinel denial check inside a disposable trusted Antigravity workspace.",
                        )
                    )

    if cfg:
        if cfg.review.enabled:
            from ag_init.review import derive_review_status, resolve_codex_binary

            if cfg.review.mode == "t3code":
                if ag_hooks_has_review:
                    findings.append(
                        DoctorFinding(
                            severity="warning",
                            code="duplicate_review_trigger",
                            message="Native Stop hook `ag-init-review` is active in `.agents/hooks.json` while `review.mode` is `t3code`.",
                            path=".agents/hooks.json",
                            fix="Run `ag-init update` so only one review trigger remains active.",
                        )
                    )
                if cfg.review.transport == "t3-cli":
                    from ag_init.review_adapters.t3_cli import probe_t3_capabilities, resolve_t3_binary

                    t3_bin = resolve_t3_binary()
                    if not t3_bin:
                        findings.append(
                            DoctorFinding(
                                severity="warning",
                                code="t3_binary_missing",
                                message="T3 CLI (`t3`) not found on PATH or AG_INIT_T3_BIN; `t3-cli` reviews cannot run.",
                                path=CONFIG_REL_PATH,
                                fix="Install T3 Code CLI or set AG_INIT_T3_BIN.",
                            )
                        )
                    else:
                        caps = probe_t3_capabilities(t3_bin)
                        if not caps.has_output_schema or not caps.has_provider or not caps.has_model or not caps.has_json:
                            findings.append(
                                DoctorFinding(
                                    severity="warning",
                                    code="t3_flags_unsupported",
                                    message=f"Installed T3 CLI ({caps.version}) is missing required structured review flags.",
                                    path=CONFIG_REL_PATH,
                                    fix="Upgrade T3 Code CLI or switch to `review.mode: native`.",
                                )
                            )
                        if cfg.review.read_only and not caps.has_read_only and cfg.review.fallback == "disabled":
                            findings.append(
                                DoctorFinding(
                                    severity="info",
                                    code="t3_read_only_unverified",
                                    message=(
                                        f"T3 CLI ({caps.version}) exposes no enforced read-only sandbox flag; "
                                        "default `read_only: true` reviews will return BLOCKED."
                                    ),
                                    path=CONFIG_REL_PATH,
                                    fix="Enable `review.fallback: native` or explicitly pass `--allow-writable` (`review.read_only: false`).",
                                )
                            )
                    if not cfg.review.t3_provider_instance:
                        findings.append(
                            DoctorFinding(
                                severity="warning",
                                code="t3_provider_instance_missing",
                                message="`review.transport` is `t3-cli` but `review.t3_provider_instance` is empty.",
                                path=CONFIG_REL_PATH,
                                fix="Run `ag-init review enable --mode t3code --transport t3-cli --provider-instance <id>`.",
                            )
                        )
                else:
                    findings.append(
                        DoctorFinding(
                            severity="info",
                            code="t3_transport_legacy",
                            message="T3 review mode uses legacy advisory `delegate_task` + `review record` transport (never auto-dispatches paid CLI calls).",
                            path=CONFIG_REL_PATH,
                            fix="Explicitly opt into `ag-init review enable --mode t3code --transport t3-cli --provider-instance <id>` for external T3 CLI dispatch.",
                        )
                    )
                    if cfg.review.read_only and cfg.review.fallback == "disabled":
                        findings.append(
                            DoctorFinding(
                                severity="info",
                                code="t3_read_only_unverified",
                                message=(
                                    "T3 Code `delegate_task` narrow runtime modes pause for approval rather than "
                                    "enforcing a read-only sandbox; instruction-driven triggers can also be skipped."
                                ),
                                path=CONFIG_REL_PATH,
                                fix="Enable `review.fallback: native` to run `codex exec -s read-only`, or review limitations explicitly.",
                            )
                        )
            elif cfg.review.mode == "native":
                if not ag_hooks_has_review:
                    findings.append(
                        DoctorFinding(
                            severity="warning",
                            code="missing_native_review_hook",
                            message="Native review mode is enabled, but `ag-init-review` Stop hook is missing from `.agents/hooks.json`.",
                            path=".agents/hooks.json",
                            fix="Run `ag-init update` (or `ag-init review enable --mode native`) to register the Stop hook.",
                        )
                    )
                if not resolve_codex_binary():
                    findings.append(
                        DoctorFinding(
                            severity="info",
                            code="missing_codex_cli",
                            message="Codex CLI (`codex`) not found on PATH; native read-only reviews cannot run offline.",
                            fix="Install and authenticate Codex CLI only if you want live native reviews.",
                        )
                    )

            r_status = derive_review_status(root, cfg)
            if r_status.get("pending_status") in ("awaiting_input", "unknown_remote"):
                findings.append(
                    DoctorFinding(
                        severity="warning",
                        code="t3_pending_uncertain",
                        message=(
                            f"Pending review '{r_status.get('review_id')}' is in state "
                            f"'{r_status['pending_status']}'."
                        ),
                        path=".ag-review/state.json",
                        fix="Run `ag-init review reconcile --json` or `ag-init review cancel` before retrying.",
                    )
                )
            if r_status["status"] != "APPROVED":
                findings.append(
                    DoctorFinding(
                        severity="info",
                        code=f"review_{r_status['status'].lower()}",
                        message=f"Review status is {r_status['status']}: {r_status['blocker_summary']}",
                        path=".ag-review/state.json",
                        fix="Run `ag-init review status --json` to inspect evidence paths and blockers.",
                    )
                )
        elif ag_hooks_has_review:
            findings.append(
                DoctorFinding(
                    severity="warning",
                    code="stale_review_trigger",
                    message="Reviews are disabled in config, but `ag-init-review` Stop hook remains in `.agents/hooks.json`.",
                    path=".agents/hooks.json",
                    fix="Run `ag-init review disable` or `ag-init update` to remove the managed Stop hook.",
                )
            )

    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]
    if errors:
        exit_code = EXIT_VALIDATION
    elif any(f.code in ("duplicate_skill", "legacy_marker") for f in warnings):
        exit_code = EXIT_CONFLICT
    else:
        exit_code = EXIT_OK

    return {
        "project_dir": str(root),
        "healthy": len(errors) == 0 and len(warnings) == 0,
        "static_status": "errors" if errors else ("conflicts" if warnings else "pass"),
        "live_status": "not_run",
        "exit_code": exit_code,
        "summary": {
            "errors": len(errors),
            "warnings": len(warnings),
            "info": sum(1 for f in findings if f.severity == "info"),
        },
        "findings": [asdict(f) for f in findings],
    }


def measure_context(project_dir: Path) -> Dict[str, Any]:
    """Measure instruction bytes, skill counts, duplicates, and labeled token estimates."""
    root = project_dir.resolve()
    cfg = None
    try:
        cfg = load_project_config(root)
    except ConfigError:
        pass

    agents_md = root / "AGENTS.md"
    gemini_md = root / "GEMINI.md"
    agents_bytes = len(agents_md.read_bytes()) if agents_md.is_file() else 0
    gemini_bytes = len(gemini_md.read_bytes()) if gemini_md.is_file() else 0
    always_loaded_bytes = agents_bytes + gemini_bytes

    skill_roots = {
        label: root / label
        for label in (".agents/skills", ".codex/skills", ".gemini/skills")
        if (root / label).is_dir()
    }
    inventory = scan_skill_inventory(skill_roots)
    skills_by_dir = inventory["by_directory"]
    total_discovered = inventory["discovered_entries"]
    unique_count = inventory["unique_names"]
    collisions = inventory["duplicates"]
    codex_agents = list((root / ".codex" / "agents").glob("*.toml")) if (root / ".codex" / "agents").is_dir() else []
    codex_agents_bytes = sum(len(f.read_bytes()) for f in codex_agents)

    return {
        "project_dir": str(root),
        "profile": cfg.profile if cfg else "unknown",
        "runtimes": cfg.runtimes if cfg else [],
        "always_loaded": {
            "AGENTS.md_bytes": agents_bytes,
            "GEMINI.md_bytes": gemini_bytes,
            "total_bytes": always_loaded_bytes,
            "estimated_tokens": round(always_loaded_bytes / 4),
            "estimate_method": "bytes / 4 (rough estimate only; actual tokenizer counts vary)",
        },
        "skills": {
            "by_directory": skills_by_dir,
            "discovered_entries": total_discovered,
            "unique_names": unique_count,
            "duplicate_count": len(collisions),
            "duplicates": collisions,
        },
        "codex_agents": {
            "count": len(codex_agents),
            "total_bytes": codex_agents_bytes,
        },
    }


def generate_handoff(
    project_dir: Path,
    *,
    objective: str = "",
    decisions: Optional[List[str]] = None,
    risks: Optional[List[str]] = None,
    next_step: str = "",
) -> str:
    """Produce a concise, evidence-grounded Markdown session handoff."""
    root = project_dir.resolve()
    status = collect_status(root)
    doctor = run_doctor(root)

    changed_paths: List[str] = []
    if (root / ".git").exists():
        ret, out, _ = run_command(["git", "status", "--short"], cwd=root, timeout=10)
        if ret == 0 and out.strip():
            changed_paths = [line.strip() for line in out.splitlines()[:25]]

    memory_snippet = ""
    mem_path = root / ".agents" / "memory" / "MEMORY.md"
    if mem_path.is_file():
        lines = [ln.strip() for ln in mem_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("-")]
        if lines:
            memory_snippet = "\n".join(lines[:5])

    out_lines = [
        "# Session Handoff",
        "",
        f"- **Objective:** {objective or 'TBD (specify via --objective)'}",
        f"- **Runtimes / Profile:** {', '.join(status['runtimes']) or 'uninitialized'} / {status['profile']}",
        f"- **Backups:** {status['backups']['count']} snapshot(s) (latest: `{status['backups']['latest_id'] or 'none'}`)",
        "",
        "## Decisions",
    ]
    if decisions:
        out_lines.extend(f"- {d}" for d in decisions)
    elif memory_snippet:
        out_lines.append(memory_snippet)
    else:
        out_lines.append("- None recorded.")

    out_lines.extend(["", "## Changed Paths"])
    if changed_paths:
        out_lines.extend(f"- `{p}`" for p in changed_paths)
    elif status["drift"]["modified"] or status["drift"]["deleted"]:
        for p in status["drift"]["modified"][:15]:
            out_lines.append(f"- modified: `{p}`")
        for p in status["drift"]["deleted"][:15]:
            out_lines.append(f"- deleted: `{p}`")
    else:
        out_lines.append("- No uncommitted or drifted managed paths detected.")

    out_lines.extend([
        "",
        "## Verification Evidence",
        f"- `ag-init doctor`: {doctor['summary']['errors']} error(s), {doctor['summary']['warnings']} warning(s) (exit {doctor['exit_code']})",
        "",
        "## Unresolved Risks",
    ])
    if risks:
        out_lines.extend(f"- {r}" for r in risks)
    elif doctor["findings"]:
        for f in [x for x in doctor["findings"] if x["severity"] in ("error", "warning")][:5]:
            out_lines.append(f"- [{f['severity']}] {f['code']}: {f['message']}")
    else:
        out_lines.append("- None reported by doctor.")

    out_lines.extend([
        "",
        "## Next Step",
        f"- {next_step or 'Review doctor findings (if any) and proceed with the next task.'}",
        "",
    ])
    return "\n".join(out_lines)
