"""Antigravity runtime adapter and native workspace Stop hook merge helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ag_init.adapters.base import RuntimeProjection

ANTIGRAVITY_HOOKS_REL = ".agents/hooks.json"
ANTIGRAVITY_REVIEW_HOOK_NAME = "ag-init-review"
ANTIGRAVITY_FLAT_STOP_MATCHER = "*"


def _review_hook_command() -> str:
    return "ag-init review hook"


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


def build_flat_antigravity_review_hook_item() -> Dict[str, Any]:
    """Return the AG Kit flat-schema Stop hook item (`hooks/antigravity-hooks.schema.json`)."""
    return {
        "matcher": ANTIGRAVITY_FLAT_STOP_MATCHER,
        "command": _review_hook_command(),
        "timeout": 300,
    }


def _is_flat_hooks_schema(data: Dict[str, Any]) -> bool:
    schema = str(data.get("$schema") or "")
    if schema.endswith("antigravity-hooks.schema.json"):
        return True
    if "enabled" in data and isinstance(data["enabled"], bool):
        return True
    return False


def _command_is_review_hook(cmd: str) -> bool:
    return "ag_init.review_hook" in cmd or "ag-init review hook" in cmd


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
) -> Tuple[Optional[str], bool, List[str], bool]:
    """Additively merge or remove ONLY the managed review Stop hook in `.agents/hooks.json`.

    Supports both the official Antigravity named-hook schema and AG Kit's flat
    `antigravity-hooks.schema.json`. Preserves all user-defined hooks untouched.
    Returns `(updated_json_or_none_if_invalid, changed, warnings, owns_entry)`.
    """
    warnings: List[str] = []
    data: Dict[str, Any] = {}
    if existing_text is not None and existing_text.strip():
        try:
            loaded = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            return None, False, [f"Existing {ANTIGRAVITY_HOOKS_REL} is invalid JSON ({exc}); preserved untouched."], False
        if not isinstance(loaded, dict):
            return None, False, [f"Existing {ANTIGRAVITY_HOOKS_REL} is not a JSON object; preserved untouched."], False
        data = dict(loaded)

    changed = False
    owns_entry = False

    if data and _is_flat_hooks_schema(data):
        desired_item = build_flat_antigravity_review_hook_item()
        raw_stop = data.get("Stop")
        if raw_stop is None:
            stop_list: List[Any] = []
        elif isinstance(raw_stop, list):
            stop_list = list(raw_stop)
        else:
            return None, False, [f"Existing 'Stop' key in {ANTIGRAVITY_HOOKS_REL} is not a list; preserved untouched."], False

        if enable_review_hook:
            if desired_item in stop_list:
                owns_entry = True
            elif any(isinstance(i, dict) and _command_is_review_hook(str(i.get("command") or "")) for i in stop_list):
                warnings.append(
                    f"Existing review hook entry in {ANTIGRAVITY_HOOKS_REL} was modified locally and preserved untouched."
                )
            else:
                stop_list.append(desired_item)
                data["Stop"] = stop_list
                changed = True
                owns_entry = True
        else:
            new_stop: List[Any] = []
            for item in stop_list:
                if item == desired_item:
                    changed = True
                    continue
                if isinstance(item, dict) and _command_is_review_hook(str(item.get("command") or "")):
                    warnings.append(
                        f"Modified review hook entry in {ANTIGRAVITY_HOOKS_REL} preserved for manual review."
                    )
                new_stop.append(item)
            if changed:
                if new_stop:
                    data["Stop"] = new_stop
                else:
                    data.pop("Stop", None)
    else:
        desired_entry = build_antigravity_review_hook_entry()
        if enable_review_hook:
            existing_entry = data.get(ANTIGRAVITY_REVIEW_HOOK_NAME)
            if existing_entry is None:
                data[ANTIGRAVITY_REVIEW_HOOK_NAME] = desired_entry
                changed = True
                owns_entry = True
            elif existing_entry == desired_entry:
                owns_entry = True
            else:
                warnings.append(
                    f"Existing '{ANTIGRAVITY_REVIEW_HOOK_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                    "was modified locally and preserved untouched."
                )
        else:
            if ANTIGRAVITY_REVIEW_HOOK_NAME in data:
                if data[ANTIGRAVITY_REVIEW_HOOK_NAME] == desired_entry:
                    data.pop(ANTIGRAVITY_REVIEW_HOOK_NAME)
                    changed = True
                else:
                    warnings.append(
                        f"Modified '{ANTIGRAVITY_REVIEW_HOOK_NAME}' entry in {ANTIGRAVITY_HOOKS_REL} "
                        "preserved for manual review."
                    )

    if not changed and existing_text is not None:
        return existing_text, False, warnings, owns_entry
    if not data:
        return "", changed, warnings, False
    return json.dumps(data, indent=2) + "\n", changed, warnings, owns_entry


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
