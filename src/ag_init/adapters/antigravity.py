"""Antigravity runtime adapter and native workspace hook merge helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ag_init.adapters.base import RuntimeProjection

ANTIGRAVITY_HOOKS_REL = ".agents/hooks.json"
ANTIGRAVITY_GUARD_GROUP_NAME = "ag-init-guard"
ANTIGRAVITY_GUARD_WRAPPER_REL = ".agents/hooks/ag-init-guard.mjs"
ANTIGRAVITY_VALIDATOR_REL = ".agents/hooks/validate-tool-call.mjs"
ANTIGRAVITY_GUARD_COMMAND = f"node {ANTIGRAVITY_GUARD_WRAPPER_REL}"
ANTIGRAVITY_LEGACY_GUARD_COMMAND = f"node {ANTIGRAVITY_VALIDATOR_REL}"
ANTIGRAVITY_REVIEW_HOOK_NAME = "ag-init-review"
ANTIGRAVITY_FLAT_STOP_MATCHER = "*"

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
        projection = RuntimeProjection(runtime=self.name)
        if ag_kit_enabled and ANTIGRAVITY_VALIDATOR_REL in staged_agents_files:
            projection.files[ANTIGRAVITY_GUARD_WRAPPER_REL] = get_antigravity_guard_wrapper_bytes()
            projection.owners[ANTIGRAVITY_GUARD_WRAPPER_REL] = "antigravity-adapter"
        return projection
