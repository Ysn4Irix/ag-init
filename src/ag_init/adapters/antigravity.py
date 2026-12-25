"""Antigravity runtime adapter and native workspace hook merge helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from ag_init.adapters.base import RuntimeProjection
from ag_init.kit_catalog import AgentRoleEntry, build_kit_catalog, collect_effective_agents_files

ANTIGRAVITY_HOOKS_REL = ".agents/hooks.json"
ANTIGRAVITY_GUARD_GROUP_NAME = "ag-init-guard"
ANTIGRAVITY_GUARD_WRAPPER_REL = ".agents/hooks/ag-init-guard.mjs"
ANTIGRAVITY_VALIDATOR_REL = ".agents/hooks/validate-tool-call.mjs"
ANTIGRAVITY_GUARD_COMMAND = f"node {ANTIGRAVITY_GUARD_WRAPPER_REL}"
ANTIGRAVITY_LEGACY_GUARD_COMMAND = f"node {ANTIGRAVITY_VALIDATOR_REL}"
ANTIGRAVITY_REVIEW_HOOK_NAME = "ag-init-review"
ANTIGRAVITY_FLAT_STOP_MATCHER = "*"
ANTIGRAVITY_AGENTS_DIR_REL = ".agents/agents"

# Verified native Antigravity tool mappings. Unverified search tools (`Glob`, `Grep`,
# `FindByName`, `ViewCodeItem`) are NEVER substituted with shell (`run_command`), and
# recursive delegation (`Agent`) is NOT granted by default.
TOOL_CAPABILITY_MAP: Dict[str, Optional[str]] = {
    "Read": "read_file",
    "Edit": "edit_file",
    "Write": "write_file",
    "Bash": "run_command",
    "Glob": None,
    "Grep": None,
    "FindByName": None,
    "ViewCodeItem": None,
    "Agent": None,
}

_FLAT_SCHEMA_KEYS = {"$schema", "enabled", "PreToolUse", "PostToolUse", "PreInvocation", "PostInvocation", "Stop"}


def get_antigravity_guard_wrapper_bytes() -> bytes:
    """Return packaged native Antigravity PreToolUse guard wrapper script bytes."""
    tpl = Path(__file__).resolve().parent.parent / "templates" / "antigravity" / "ag-init-guard.mjs"
    return tpl.read_bytes()


def _review_hook_command() -> str:
    return "ag-init review hook"


def build_antigravity_guard_group(*, enabled: bool = True) -> Dict[str, Any]:
    """Return the native Antigravity named-group PreToolUse guard (`ag-init-guard`)."""
    return {
        "enabled": bool(enabled),
        "PreToolUse": [
            {
                "matcher": "run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": ANTIGRAVITY_GUARD_COMMAND,
                        "timeout": 10,
                    }
                ],
            }
        ],
    }


def build_antigravity_review_hook_entry() -> Dict[str, Any]:
    """Return the documented Antigravity workspace Stop hook entry (named-hook schema)."""
    return {
        "enabled": True,
        "Stop": [
            {
                "type": "command",
                "command": _review_hook_command(),
                "timeout": 300,
            }
        ],
    }


def _command_is_review_hook(cmd: str) -> bool:
    return "ag_init.review_hook" in cmd or "ag-init review hook" in cmd


def _is_flat_hooks_schema(data: Dict[str, Any]) -> bool:
    schema = str(data.get("$schema") or "")
    if schema.endswith("antigravity-hooks.schema.json"):
        return True
    if "enabled" in data and isinstance(data["enabled"], bool):
        return True
    return False


def _has_named_groups(data: Dict[str, Any]) -> bool:
    return any(isinstance(v, dict) for k, v in data.items() if k not in _FLAT_SCHEMA_KEYS)


def _is_exact_legacy_flat_guard_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return (
        item.get("matcher") == "run_command"
        and item.get("command") == ANTIGRAVITY_LEGACY_GUARD_COMMAND
        and set(item.keys()).issubset({"matcher", "command", "timeout"})
    )


def _is_exact_legacy_flat_review_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return (
        item.get("matcher") == ANTIGRAVITY_FLAT_STOP_MATCHER
        and _command_is_review_hook(str(item.get("command") or ""))
        and set(item.keys()).issubset({"matcher", "command", "timeout"})
    )


def _classify_flat_layout(data: Dict[str, Any]) -> Tuple[str, bool, bool]:
    """Classify a flat `.agents/hooks.json` dict.

    Returns `(kind, guard_enabled, has_managed_review)` where `kind` is:
    - `"migratable"`: pure unmodified AG Kit flat layout (safe to convert to named groups)
    - `"mixed"`: mixes flat top-level keys with named groups or custom flat events/commands
    """
    if _has_named_groups(data):
        return "mixed", False, False
    extra_keys = set(data.keys()) - _FLAT_SCHEMA_KEYS
    if extra_keys:
        return "mixed", False, False
    for unsupported_ev in ("PostToolUse", "PreInvocation", "PostInvocation"):
        if unsupported_ev in data:
            return "mixed", False, False

    pre_list = data.get("PreToolUse")
    if pre_list is not None:
        if not isinstance(pre_list, list) or len(pre_list) != 1 or not _is_exact_legacy_flat_guard_item(pre_list[0]):
            return "mixed", False, False

    has_review = False
    stop_list = data.get("Stop")
    if stop_list is not None:
        if not isinstance(stop_list, list):
            return "mixed", False, False
        if len(stop_list) == 1 and _is_exact_legacy_flat_review_item(stop_list[0]):
            has_review = True
        elif len(stop_list) > 0:
            return "mixed", False, False

    guard_enabled = bool(data.get("enabled", True))
    return "migratable", guard_enabled, has_review


def inspect_antigravity_hooks(data: Any) -> Dict[str, Any]:
    """Inspect `.agents/hooks.json` structure for diagnostics without mutating anything."""
    if not isinstance(data, dict):
        return {
            "layout": "invalid",
            "has_guard": False,
            "guard_enabled": False,
            "has_review": False,
            "review_enabled": False,
        }
    if _is_flat_hooks_schema(data):
        kind, guard_enabled, has_review = _classify_flat_layout(data)
        has_guard = isinstance(data.get("PreToolUse"), list) and any(
            isinstance(i, dict) and "validate-tool-call.mjs" in str(i.get("command") or "")
            for i in data.get("PreToolUse") or []
        )
        return {
            "layout": "legacy_flat" if kind == "migratable" else "mixed",
            "has_guard": has_guard,
            "guard_enabled": has_guard and guard_enabled,
            "has_review": has_review or antigravity_hooks_has_review(data),
            "review_enabled": (has_review or antigravity_hooks_has_review(data)) and guard_enabled,
        }

    guard_group = data.get(ANTIGRAVITY_GUARD_GROUP_NAME)
    has_guard = isinstance(guard_group, dict)
    guard_enabled = has_guard and bool(guard_group.get("enabled", True))
    review_group = data.get(ANTIGRAVITY_REVIEW_HOOK_NAME)
    has_review = isinstance(review_group, dict)
    review_enabled = has_review and bool(review_group.get("enabled", True))
    return {
        "layout": "native_named",
        "has_guard": has_guard,
        "guard_enabled": guard_enabled,
        "has_review": has_review,
        "review_enabled": review_enabled,
    }


def antigravity_hooks_has_review(data: Any) -> bool:
    """Return True if `.agents/hooks.json` contains a managed review Stop hook in either supported schema."""
    if not isinstance(data, dict):
        return False
    if ANTIGRAVITY_REVIEW_HOOK_NAME in data:
        return True
    stop_list = data.get("Stop")
    if isinstance(stop_list, list):
        for item in stop_list:
            if isinstance(item, dict) and _command_is_review_hook(str(item.get("command") or "")):
                return True
    return False


def merge_antigravity_hooks_json(
    existing_text: Optional[str],
    *,
    enable_review_hook: bool,
    enable_guard_hook: bool = False,
) -> Tuple[Optional[str], bool, List[str], bool]:
    """Reconcile managed `ag-init-guard` and `ag-init-review` groups in `.agents/hooks.json`.

    Always emits native named-group schema (never flat top-level `$schema` or `enabled`).
    Migrates only pure, unmodified legacy AG Kit flat layouts (preserving `enabled: false`).
    Refuses mixed or ambiguous flat configurations with a warning and preserves the file untouched.
    Returns `(updated_json_or_none_if_blocked, changed, warnings, owns_review_entry)`.
    """
    warnings: List[str] = []
    data: Dict[str, Any] = {}
    migrated_from_flat = False
    flat_guard_enabled = True

    if existing_text is not None and existing_text.strip():
        try:
            loaded = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            return None, False, [f"Existing {ANTIGRAVITY_HOOKS_REL} is invalid JSON ({exc}); preserved untouched."], False
        if not isinstance(loaded, dict):
            return None, False, [f"Existing {ANTIGRAVITY_HOOKS_REL} is not a JSON object; preserved untouched."], False

        if _is_flat_hooks_schema(loaded):
            kind, flat_guard_enabled, flat_has_review = _classify_flat_layout(loaded)
            if kind == "mixed":
                return (
                    None,
                    False,
                    [
                        f"Existing {ANTIGRAVITY_HOOKS_REL} mixes flat and custom/named hook entries; "
                        "automatic migration cancelled. Migrate manually to native named groups "
                        "(e.g. `ag-init-guard` and `ag-init-review`)."
                    ],
                    False,
                )
            migrated_from_flat = True
            # Convert pure legacy flat layout to native named-group schema (preserving disabled state)
            data = {}
            if loaded.get("PreToolUse") is not None:
                data[ANTIGRAVITY_GUARD_GROUP_NAME] = build_antigravity_guard_group(enabled=flat_guard_enabled)
                if flat_guard_enabled:
                    warnings.append(
                        f"Migrated legacy flat {ANTIGRAVITY_HOOKS_REL} to native named-group format; "
                        "this activates the previously ineffective PreToolUse command guard."
                    )
            if flat_has_review and enable_review_hook:
                data[ANTIGRAVITY_REVIEW_HOOK_NAME] = build_antigravity_review_hook_entry()
        else:
            data = dict(loaded)

    changed = migrated_from_flat
    owns_review_entry = False

    # 1. Reconcile `ag-init-guard` named group (PreToolUse)
    if enable_guard_hook:
        existing_guard = data.get(ANTIGRAVITY_GUARD_GROUP_NAME)
        if existing_guard is None:
            data[ANTIGRAVITY_GUARD_GROUP_NAME] = build_antigravity_guard_group(enabled=flat_guard_enabled)
            changed = True
        elif isinstance(existing_guard, dict):
            # Preserve user's disabled state on an existing guard group
            g_enabled = bool(existing_guard.get("enabled", True))
            desired_guard = build_antigravity_guard_group(enabled=g_enabled)
            if existing_guard != desired_guard:
                # Only update if it is missing the wrapper or using legacy validator; preserve custom hooks
                pre_list = existing_guard.get("PreToolUse")
                if (
                    isinstance(pre_list, list)
                    and len(pre_list) == 1
                    and isinstance(pre_list[0], dict)
                    and set(existing_guard.keys()).issubset({"enabled", "PreToolUse"})
                    and (
                        _is_exact_legacy_flat_guard_item(pre_list[0])
                        or (
                            pre_list[0].get("matcher") == "run_command"
                            and isinstance(pre_list[0].get("hooks"), list)
                            and len(pre_list[0]["hooks"]) == 1
                            and isinstance(pre_list[0]["hooks"][0], dict)
                            and "validate-tool-call.mjs" in str(pre_list[0]["hooks"][0].get("command") or "")
                        )
                    )
                ):
                    data[ANTIGRAVITY_GUARD_GROUP_NAME] = desired_guard
                    changed = True
                else:
                    warnings.append(
                        f"Existing '{ANTIGRAVITY_GUARD_GROUP_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                        "was modified locally and preserved untouched."
                    )
        else:
            warnings.append(
                f"Existing '{ANTIGRAVITY_GUARD_GROUP_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                "is not an object and was preserved untouched."
            )
    elif migrated_from_flat and ANTIGRAVITY_GUARD_GROUP_NAME in data:
        # Remove migrated flat guard only when guard is no longer requested
        data.pop(ANTIGRAVITY_GUARD_GROUP_NAME, None)
        changed = True

    # 2. Reconcile `ag-init-review` named group (Stop)
    desired_review = build_antigravity_review_hook_entry()
    if enable_review_hook:
        existing_review = data.get(ANTIGRAVITY_REVIEW_HOOK_NAME)
        if existing_review is None:
            data[ANTIGRAVITY_REVIEW_HOOK_NAME] = desired_review
            changed = True
            owns_review_entry = True
        elif existing_review == desired_review:
            owns_review_entry = True
        else:
            warnings.append(
                f"Existing '{ANTIGRAVITY_REVIEW_HOOK_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                "was modified locally and preserved untouched."
            )
    else:
        if ANTIGRAVITY_REVIEW_HOOK_NAME in data:
            if data[ANTIGRAVITY_REVIEW_HOOK_NAME] == desired_review:
                data.pop(ANTIGRAVITY_REVIEW_HOOK_NAME)
                changed = True
            else:
                warnings.append(
                    f"Modified '{ANTIGRAVITY_REVIEW_HOOK_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                    "preserved for manual review."
                )

    if not changed and existing_text is not None:
        return existing_text, False, warnings, owns_review_entry
    if not data:
        return "", changed, warnings, False
    return json.dumps(data, indent=2) + "\n", changed, warnings, owns_review_entry


def map_antigravity_tools(raw_tools: Sequence[str]) -> Tuple[List[str], List[str], List[str]]:
    """Map AG Kit tool labels to verified Antigravity tools without escalating privileges.

    Returns `(mapped_tools, unverified_omitted, unknown_labels)`.
    """
    mapped: List[str] = []
    omitted: List[str] = []
    unknown: List[str] = []
    for label in raw_tools:
        if label in TOOL_CAPABILITY_MAP:
            target = TOOL_CAPABILITY_MAP[label]
            if target is not None:
                if target not in mapped:
                    mapped.append(target)
            else:
                omitted.append(label)
        else:
            unknown.append(label)
    return mapped, omitted, unknown


def build_antigravity_agent_md(
    role: AgentRoleEntry,
    *,
    available_skills: set[str],
) -> Tuple[Optional[str], str, List[str]]:
    """Render a native `.agents/agents/<role>.md` specialist file.

    Returns `(markdown_or_none_if_blocked, status, warnings)` where `status` is
    `'generated'`, `'degraded'`, or `'blocked'`.
    """
    warnings: List[str] = []
    mapped_tools, omitted_tools, unknown_tools = map_antigravity_tools(role.tools)
    if unknown_tools:
        warnings.append(
            f"Role '{role.slug}' ({role.rel_path}) declares unknown tool(s) {unknown_tools}; "
            "omitted without substituting shell access."
        )
    if omitted_tools:
        warnings.append(
            f"Role '{role.slug}' ({role.rel_path}) omits unverified/non-default tool(s) {omitted_tools} "
            "(documented tool preferences are not enforced restrictions)."
        )
    if role.tools and not mapped_tools:
        return None, "blocked", warnings + [
            f"Role '{role.slug}' blocked because none of its declared tools translated safely."
        ]

    resolved_skills = [
        f"//.agents/skills/{sk}" for sk in role.skills if sk in available_skills
    ]
    missing_skills = [sk for sk in role.skills if sk not in available_skills]
    if missing_skills:
        warnings.append(
            f"Role '{role.slug}' ({role.rel_path}) references unavailable skill(s): {', '.join(missing_skills)}."
        )

    frontmatter: Dict[str, Any] = {
        "name": role.slug,
        "description": role.description,
        "subagent": True,
        "mainAgent": False,
        "model": role.model or "inherit",
    }
    if mapped_tools:
        frontmatter["tools"] = mapped_tools
    if resolved_skills:
        frontmatter["skills"] = resolved_skills

    body_lines = [
        f"# {role.slug.replace('-', ' ').title()}",
        "",
        f"Native Antigravity specialist generated from `{role.rel_path}`.",
        f"Read `{role.rel_path}` before acting for full domain guidance.",
        "Load only task-relevant skills from `.agents/skills/`.",
        "Follow `AGENTS.md` precedence, authorization rules, and verification requirements.",
        "Tool entries above reflect documented preferences, not enforced sandbox restrictions; do not delegate recursively unless explicitly asked.",
        "",
    ]
    if omitted_tools or unknown_tools:
        note_list = ", ".join(omitted_tools + unknown_tools)
        body_lines.append(f"Note: Unmapped upstream tool label(s) omitted: {note_list}.")
        body_lines.append("")

    rendered = "---\n" + yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip() + "\n---\n\n" + "\n".join(body_lines)
    status = "degraded" if (omitted_tools or unknown_tools or missing_skills) else "generated"
    return rendered, status, warnings


class AntigravityAdapter:
    """Antigravity natively discovers .agents/, .agents/agents/, and AGENTS.md with shared .agents/skills/."""

    name = "antigravity"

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
        projection = RuntimeProjection(runtime=self.name)
        if ag_kit_enabled and ANTIGRAVITY_VALIDATOR_REL in staged_agents_files:
            projection.files[ANTIGRAVITY_GUARD_WRAPPER_REL] = get_antigravity_guard_wrapper_bytes()
            projection.owners[ANTIGRAVITY_GUARD_WRAPPER_REL] = "antigravity-adapter"

        if ag_kit_enabled:
            effective_files = collect_effective_agents_files(
                project_dir, staged_agents_files, ag_kit_enabled=True
            )
            catalog = build_kit_catalog(project_dir, effective_files)
            projection.warnings.extend(catalog.errors)
            for role in catalog.agents:
                dest = f"{ANTIGRAVITY_AGENTS_DIR_REL}/{role.slug}.md"
                rendered, status, r_warnings = build_antigravity_agent_md(
                    role, available_skills=catalog.skill_names
                )
                projection.warnings.extend(r_warnings)
                if rendered is None or status == "blocked":
                    continue
                projection.files[dest] = rendered.encode("utf-8")
                projection.owners[dest] = "antigravity-adapter"
                projection.generated_agents.append(role.slug)
        return projection
