"""T3 Code project integration: t3.json action merges, managed instruction block, and review skill."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ag_init.config import ProjectConfig

T3_SCHEMA_URL = "https://t3.codes/schema/t3.json"
T3_MAX_SCRIPTS = 50
T3_REVIEW_START = "<!-- ag-init:runtime:t3code-review:start -->"
T3_REVIEW_END = "<!-- ag-init:runtime:t3code-review:end -->"
T3_REVIEW_SKILL_REL = ".agents/skills/ag-t3-review/SKILL.md"
T3_REVIEW_BRIEF_REL = ".agents/skills/ag-t3-review/CODEX_REVIEW.md"
T3_REVIEW_SCHEMA_REL = ".agents/skills/ag-t3-review/verdict_schema.json"

MANAGED_T3_DOCTOR_ACTION: Dict[str, Any] = {
    "name": "Doctor",
    "command": "ag-init doctor",
    "icon": "configure",
}
MANAGED_T3_REVIEW_STATUS_ACTION: Dict[str, Any] = {
    "name": "Review status",
    "command": "ag-init review status --json",
    "icon": "build",
}
MANAGED_T3_REVIEW_HISTORY_ACTION: Dict[str, Any] = {
    "name": "Review history",
    "command": "ag-init review history",
    "icon": "build",
}

_ALL_MANAGED_REVIEW_ACTIONS = (
    MANAGED_T3_REVIEW_STATUS_ACTION,
    MANAGED_T3_REVIEW_HISTORY_ACTION,
)


def _slugify_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")


def get_t3_review_skill_files() -> Dict[str, bytes]:
    """Return packaged T3 review skill and supporting reference files."""
    tpl_root = Path(__file__).resolve().parent / "templates" / "review"
    out: Dict[str, bytes] = {}
    mapping = {
        T3_REVIEW_SKILL_REL: tpl_root / "ag-t3-review" / "SKILL.md",
        T3_REVIEW_BRIEF_REL: tpl_root / "CODEX_REVIEW.md",
        T3_REVIEW_SCHEMA_REL: tpl_root / "verdict_schema.json",
    }
    for rel, src in mapping.items():
        if src.is_file():
            out[rel] = src.read_bytes()
    return out


def render_t3_review_block(config: ProjectConfig) -> Tuple[str, str, str]:
    """Render concise single-owner AGENTS.md block for T3 Code automatic review mode."""
    rcfg = config.review
    fallback_note = (
        "If read-only host enforcement is unavailable, fall back explicitly to `ag-init review` (`codex exec -s read-only`)."
        if rcfg.fallback == "native"
        else "If read-only host enforcement is unavailable, stop and report `BLOCKED` (never silently switch provider, model, or permissions)."
    )
    if rcfg.transport == "t3-cli":
        how_to_run = (
            f"Load `{T3_REVIEW_SKILL_REL}`, finish a clean checkpoint commit, and run "
            '`ag-init review --task "<scope>" --base <commit-sha> --tests-passed --json` once '
            f"(provider instance: `{rcfg.t3_provider_instance or '<unset>'}`). "
            "Read `.ag-review/<review-id>/review.md` and proposed test files without copy/paste. "
            "If `awaiting_input` or `unknown_remote`, answer/check in T3 Code and run `ag-init review reconcile` instead of starting a duplicate review."
        )
        boundary_note = f"T3 CLI currently exposes no enforced read-only sandbox flag. {fallback_note}"
    else:
        how_to_run = (
            f"Load `{T3_REVIEW_SKILL_REL}` (legacy advisory transport; `review record` cannot approve). "
            "To enable external T3 CLI dispatch from standalone Antigravity, run "
            "`ag-init review enable --mode t3code --transport t3-cli --provider-instance <id>`."
        )
        boundary_note = f"T3 `delegate_task` narrow runtime modes pause for approval rather than enforcing read-only. {fallback_note}"
    body = "\n".join(
        [
            T3_REVIEW_START,
            "## T3 Code Independent Review",
            "",
            f"- **Mode / Transport:** `t3code` / `{rcfg.transport}` (implementer: `{rcfg.implementer}`, reviewer: `{rcfg.reviewer}`, model: `{rcfg.model}`, effort: `{rcfg.reasoning_effort}`)",
            f"- **Policy:** read-only `{str(rcfg.read_only).lower()}`, max fix rounds `{rcfg.max_fix_rounds}`, fallback `{rcfg.fallback}`, timeout `{rcfg.timeout_seconds}s`",
            "- **When to trigger:** After finishing a coherent implementation change and running approved checks (skip planning, status checks, and unchanged code).",
            f"- **How to run:** {how_to_run}",
            f"- **Read-only boundary:** {boundary_note}",
            "- **Completion check:** Confirm `ag-init review status --json` exits `0` (`APPROVED`) before claiming done. Never instruct the reviewer to delegate another review.",
            T3_REVIEW_END,
        ]
    )
    return T3_REVIEW_START, T3_REVIEW_END, body


def merge_t3_json(
    existing_text: Optional[str],
    *,
    include_doctor: bool,
    include_review_actions: bool,
    owned_action_names: Optional[List[str]] = None,
) -> Tuple[Optional[str], bool, List[str], List[str], List[str]]:
    """Additively merge ag-init project actions into root `t3.json` without losing user edits.

    Returns `(updated_json_or_none_if_invalid, changed, warnings, conflicts, now_owned_names)`.
    Detects name/slug collisions before writing and never overwrites a user-defined script.
    """
    warnings: List[str] = []
    conflicts: List[str] = []
    prev_owned = set(owned_action_names or [])
    now_owned: set[str] = set()

    if existing_text is not None and existing_text.strip():
        try:
            data = json.loads(existing_text)
        except json.JSONDecodeError as exc:
            return None, False, [f"Existing t3.json is invalid JSON ({exc}); preserved untouched."], ["t3.json: invalid JSON"], sorted(prev_owned)
        if not isinstance(data, dict):
            return None, False, ["Existing t3.json is not a JSON object; preserved untouched."], ["t3.json: root must be a JSON object"], sorted(prev_owned)
    else:
        data = {"$schema": T3_SCHEMA_URL}

    scripts = data.get("scripts")
    if scripts is None:
        scripts_list: List[Any] = []
    elif isinstance(scripts, list):
        scripts_list = list(scripts)
    else:
        return None, False, ["Existing 'scripts' in t3.json is not a list; preserved untouched."], ["t3.json: 'scripts' must be a list"], sorted(prev_owned)

    desired: List[Dict[str, Any]] = []
    if include_doctor:
        desired.append(dict(MANAGED_T3_DOCTOR_ACTION))
    if include_review_actions:
        desired.extend(dict(a) for a in _ALL_MANAGED_REVIEW_ACTIONS)

    managed_exact_by_name = {
        MANAGED_T3_DOCTOR_ACTION["name"]: MANAGED_T3_DOCTOR_ACTION,
        MANAGED_T3_REVIEW_STATUS_ACTION["name"]: MANAGED_T3_REVIEW_STATUS_ACTION,
        MANAGED_T3_REVIEW_HISTORY_ACTION["name"]: MANAGED_T3_REVIEW_HISTORY_ACTION,
    }
    desired_names = {a["name"] for a in desired}

    # Remove only exact ag-init-owned actions that are no longer desired
    new_scripts: List[Any] = []
    changed = False
    for entry in scripts_list:
        if (
            isinstance(entry, dict)
            and entry.get("name") in prev_owned
            and entry.get("name") not in desired_names
            and entry == managed_exact_by_name.get(str(entry.get("name")))
        ):
            changed = True
            continue
        new_scripts.append(entry)

    existing_by_slug: Dict[str, Any] = {}
    for entry in new_scripts:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            existing_by_slug[_slugify_name(entry["name"])] = entry

    for action in desired:
        name = action["name"]
        slug = _slugify_name(name)
        if slug in existing_by_slug:
            existing_entry = existing_by_slug[slug]
            if existing_entry == action:
                if name in prev_owned:
                    now_owned.add(name)
                continue
            conflicts.append(
                f"t3.json action '{name}' collides with existing user script '{existing_entry.get('name')}'; existing script preserved."
            )
            continue
        if len(new_scripts) >= T3_MAX_SCRIPTS:
            conflicts.append(
                f"t3.json already has {T3_MAX_SCRIPTS} scripts; skipped adding '{name}'."
            )
            continue
        new_scripts.append(action)
        existing_by_slug[slug] = action
        now_owned.add(name)
        changed = True

    if not changed and existing_text is not None:
        return existing_text, False, warnings, conflicts, sorted(now_owned)
    if not changed and existing_text is None and not new_scripts:
        return None, False, warnings, conflicts, sorted(now_owned)

    out_data = dict(data)
    if "$schema" not in out_data:
        out_data["$schema"] = T3_SCHEMA_URL
    if new_scripts:
        out_data["scripts"] = new_scripts
    else:
        out_data.pop("scripts", None)

    # Preserve removal of file only when we owned everything and nothing else remains
    if not new_scripts and set(out_data.keys()).issubset({"$schema"}):
        return "", True, warnings, conflicts, []

    return json.dumps(out_data, indent=2) + "\n", True, warnings, conflicts, sorted(now_owned)
