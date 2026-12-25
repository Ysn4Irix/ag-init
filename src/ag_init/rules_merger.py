"""Rule parsing, validation, unified dynamic rendering, and idempotent merging into AGENTS.md / GEMINI.md."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from ag_init.config import ProjectConfig, ProjectProfileConfig
from ag_init.fs_ops import (
    MarkerValidationError,
    atomic_write_text,
    create_backup_snapshot,
    resolve_safe_path,
)

_MARKER_RE = re.compile(
    r"^\s*<!--\s*(ag-init:(?:rule|runtime):[a-zA-Z0-9_-]+|antislop|ag-kit:codex):(start|end)\s*-->\s*$"
)
_INLINE_MARKER_RE = re.compile(
    r"<!--\s*(ag-init:(?:rule|runtime):[a-zA-Z0-9_-]+|antislop|ag-kit:codex):(start|end)\s*-->"
)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass
class Rule:
    """Represents a workspace rule template."""

    id: str
    name: str
    category: str = "general"
    default: bool = True
    description: str = ""
    content: str = ""
    source: str = "builtin"


@dataclass
class MergeResult:
    """Summary of operations computed or performed on a Markdown instruction file."""

    rules_added: List[str] = field(default_factory=list)
    rules_updated: List[str] = field(default_factory=list)
    rules_unchanged: List[str] = field(default_factory=list)
    backup_path: Optional[Path] = None
    backup_id: Optional[str] = None
    target_path: Optional[Path] = None
    changed: bool = False


class RuleRegistry:
    """Discovers rules across built-in, project-scoped, and custom paths (excluding global user profile)."""

    def __init__(
        self,
        project_dir: Optional[Path] = None,
        custom_rules_dir: Optional[Path] = None,
    ):
        self.project_dir = project_dir
        self.custom_rules_dir = custom_rules_dir
        self.rules: Dict[str, Rule] = {}
        self.reload()

    def reload(self) -> None:
        """Scan project-scoped tiers and reload the registry (global profile excluded)."""
        self.rules.clear()
        builtin_dir = Path(__file__).parent / "templates" / "rules"
        if builtin_dir.is_dir():
            self._scan_directory(builtin_dir, source="builtin")

        if self.project_dir and self.project_dir.is_dir():
            for sub_name in (".ag-init/rules", "rules"):
                candidate = self.project_dir / sub_name
                if candidate.is_dir():
                    self._scan_directory(candidate, source="project")

        if self.custom_rules_dir and self.custom_rules_dir.is_dir():
            self._scan_directory(self.custom_rules_dir, source="custom")

    @classmethod
    def get_global_config_dir(cls) -> Path:
        """Return cross-platform configuration directory."""
        if os.name == "nt":
            appdata = os.environ.get("APPDATA")
            if appdata:
                return Path(appdata) / "ag-init"
        return Path.home() / ".config" / "ag-init"

    @classmethod
    def ensure_global_rules_dir(cls) -> Path:
        """Ensure global user rules directory exists."""
        rules_dir = cls.get_global_config_dir() / "rules"
        try:
            rules_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return rules_dir

    def _scan_directory(self, directory: Path, source: str) -> None:
        for file in sorted(directory.glob("*.md")):
            if file.name.lower() in ("readme.md", "license.md"):
                continue
            try:
                rule = self.load_rule_from_file(file, default_source=source)
                self.rules[rule.id] = rule
            except Exception:
                continue

    @staticmethod
    def load_rule_from_file(file_path: Path, default_source: str = "custom") -> Rule:
        """Parse a markdown file with optional YAML frontmatter into a Rule."""
        text = file_path.read_text(encoding="utf-8")
        stem_id = file_path.stem.replace("_", "-")

        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                raw_meta = parts[1].strip()
                content = parts[2].strip()
                content = re.sub(r"^<!-- ag-init:rule:[^:]+:start -->\s*", "", content, flags=re.MULTILINE)
                content = re.sub(r"\s*<!-- ag-init:rule:[^:]+:end -->$", "", content, flags=re.MULTILINE).strip()
                meta = yaml.safe_load(raw_meta) or {}
                return Rule(
                    id=str(meta.get("id", stem_id)),
                    name=str(meta.get("name", stem_id.title())),
                    category=str(meta.get("category", "general")),
                    default=bool(meta.get("default", True)),
                    description=str(meta.get("description", "")),
                    content=content,
                    source=default_source,
                )

        content = text.strip()
        content = re.sub(r"^<!-- ag-init:rule:[^:]+:start -->\s*", "", content, flags=re.MULTILINE)
        content = re.sub(r"\s*<!-- ag-init:rule:[^:]+:end -->$", "", content, flags=re.MULTILINE).strip()
        return Rule(
            id=stem_id,
            name=stem_id.title(),
            category="custom",
            default=True,
            description="",
            content=content,
            source=default_source,
        )

    def get_rule(self, rule_id: str) -> Optional[Rule]:
        return self.rules.get(rule_id)

    def list_rules(self) -> List[Rule]:
        return sorted(self.rules.values(), key=lambda r: (r.category, r.id))


def get_rule_delimiters(rule_id: str) -> tuple[str, str]:
    """Return start and end delimiter tags for a given rule ID."""
    return f"<!-- ag-init:rule:{rule_id}:start -->", f"<!-- ag-init:rule:{rule_id}:end -->"


def validate_markers(content: str) -> List[str]:
    """Validate managed comment markers outside fenced code blocks.

    Raises MarkerValidationError on duplicate, unclosed, orphan, or overlapping markers.
    Returns the list of block names seen in document order.
    """
    seen_starts: set[str] = set()
    open_block: Optional[str] = None
    open_line: int = 0
    order: List[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0

    for lineno, line in enumerate(content.splitlines(), start=1):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            token = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = token[0]
                fence_len = len(token)
            elif token[0] == fence_char and len(token) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue

        matches = list(_INLINE_MARKER_RE.finditer(line))
        for m in matches:
            block_name, kind = m.group(1), m.group(2)
            if kind == "start":
                if open_block is not None:
                    raise MarkerValidationError(
                        f"Overlapping/nested marker '{block_name}:start' at line {lineno} "
                        f"while '{open_block}' (line {open_line}) is still open."
                    )
                if block_name in seen_starts:
                    raise MarkerValidationError(
                        f"Duplicate marker '{block_name}:start' at line {lineno}."
                    )
                seen_starts.add(block_name)
                open_block = block_name
                open_line = lineno
                order.append(block_name)
            else:
                if open_block is None:
                    raise MarkerValidationError(
                        f"Orphan end marker '{block_name}:end' at line {lineno} with no matching start."
                    )
                if open_block != block_name:
                    raise MarkerValidationError(
                        f"Mismatched end marker '{block_name}:end' at line {lineno}; "
                        f"expected '{open_block}:end'."
                    )
                open_block = None

    if open_block is not None:
        raise MarkerValidationError(
            f"Unclosed start marker '{open_block}:start' opened at line {open_line}."
        )
    return order


def _format_lang(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return "English"
    return cleaned.capitalize() if cleaned.islower() else cleaned


def build_render_context(
    *,
    config: Optional[ProjectConfig] = None,
    context: Optional[Dict[str, Any]] = None,
    ag_kit_enabled: bool = True,
    impeccable_enabled: bool = True,
) -> Dict[str, str]:
    """Build deterministic template substitution context honoring config, flags, and exclusions."""
    ctx = dict(context or {})
    cfg = config or ProjectConfig()

    lang_in = str(ctx.get("language_in") or cfg.language_in or "english")
    lang_out = str(ctx.get("language_out") or cfg.language_out or "english")
    badges_allowed = bool(ctx["badges"]) if "badges" in ctx else bool(cfg.badges)
    git_policy = str(ctx.get("git_policy") or cfg.git_policy or "preserve")
    profile = cfg.project_profile if isinstance(cfg.project_profile, ProjectProfileConfig) else ProjectProfileConfig()

    if badges_allowed:
        badges_directive = (
            "Decorative badges, pills, and chips are allowed when they improve clarity and fit the project's design direction."
        )
    else:
        badges_directive = (
            "Do not use decorative badges, pills, or chips for static metadata, tech names, or descriptions; "
            "use plain or secondary text. Reserve badges for dynamic status, alerts, or counts."
        )

    if git_policy == "main-only":
        git_policy_directive = (
            "Work directly on `main` without creating new dedicated branches unless explicitly requested."
        )
    elif git_policy == "branching":
        git_policy_directive = (
            "Use feature/fix branches for major changes (`feature/<slug>`, `fix/<slug>`) and merge cleanly into `main`."
        )
    else:
        git_policy_directive = (
            "Follow the repository's existing branch policy; do not rewrite custom Git conventions."
        )

    rendered_ctx: Dict[str, str] = {
        "language_in": _format_lang(lang_in),
        "language_out": _format_lang(lang_out),
        "badges_directive": badges_directive,
        "git_policy_directive": git_policy_directive,
        "profile_purpose": profile.purpose,
        "profile_stack": profile.stack,
        "profile_package_manager": profile.package_manager,
        "profile_commands": profile.commands,
        "profile_environment": profile.environment,
        "profile_key_directories": profile.key_directories,
        "profile_deployment_target": profile.deployment_target,
        "profile_dev_os_shell": profile.dev_os_shell,
    }
    for k, v in ctx.items():
        if k not in rendered_ctx:
            rendered_ctx[k] = str(v)

    # Flag availability metadata for toolkit-integration trimming
    rendered_ctx["_ag_kit_enabled"] = "1" if ag_kit_enabled else "0"
    rendered_ctx["_impeccable_enabled"] = "1" if impeccable_enabled else "0"
    return rendered_ctx


def render_rule_body(
    rule: Rule,
    *,
    config: Optional[ProjectConfig] = None,
    context: Optional[Dict[str, Any]] = None,
    ag_kit_enabled: bool = True,
    impeccable_enabled: bool = True,
    codex: bool = False,
) -> str:
    """Render a single rule body using the shared dynamic renderer."""
    rctx = build_render_context(
        config=config,
        context=context,
        ag_kit_enabled=ag_kit_enabled,
        impeccable_enabled=impeccable_enabled,
    )

    body = rule.content
    for key, value in rctx.items():
        if key.startswith("_"):
            continue
        body = body.replace(f"{{{key}}}", str(value))

    # Avoid leaving instructions that require excluded packages
    if rule.id == "toolkit-integration":
        extra_notes: List[str] = []
        if ag_kit_enabled:
            extra_notes.append("- AG Kit resources: `.agents/` (load relevant role, workflow, rule, or memory files on demand).")
        if impeccable_enabled:
            extra_notes.append("- Impeccable design skill: `.agents/skills/impeccable/SKILL.md` (load on demand for UI, UX, audit, and polish).")
        if not ag_kit_enabled and not impeccable_enabled:
            extra_notes.append("- No external toolkit packages are enabled; follow `AGENTS.md` directly.")
        if extra_notes:
            body = body.rstrip() + "\n\n### Installed Tooling\n" + "\n".join(extra_notes)

    if rule.id == "engineering-standards":
        refs: List[str] = []
        if impeccable_enabled:
            refs.append("Apply the installed `impeccable` skill for UI design, UX critique, audit, and polish.")
        if ag_kit_enabled:
            refs.append("Consult `.agents/memory/MEMORY.md` when starting substantial tasks.")
        refs.append("Extended checklists live on demand in `docs/engineering-reference.md` when installed.")
        body = body.rstrip() + "\n- **References:** " + " ".join(refs)

    # Preserve non-Codex shared .agents/ paths when codex uses the modern shared layout.
    # Only rewrite .agents/ to .codex/ when explicitly asked by legacy callers.
    if codex:
        from ag_init.runner import rewrite_codex_references

        body = rewrite_codex_references(body)

    return body.strip()


def upsert_marked_block_text(
    content: str,
    start_marker: str,
    end_marker: str,
    block: str,
    *,
    append: bool = True,
) -> Tuple[str, bool]:
    """Pure in-memory upsert of a validated single-owner marked block."""
    pattern = re.compile(rf"{re.escape(start_marker)}.*?{re.escape(end_marker)}", re.DOTALL)
    match = pattern.search(content)
    if match:
        if match.group(0) == block:
            return content, False
        return content[:match.start()] + block + content[match.end():], True
    if append:
        base = content.rstrip()
        updated = f"{base}\n\n{block}\n" if base else f"{block}\n"
    else:
        updated = block + "\n\n" + content.lstrip() if content.strip() else f"{block}\n"
    return updated, True


def remove_marked_block_text(content: str, start_marker: str, end_marker: str) -> Tuple[str, bool]:
    """Remove a managed marked block cleanly if present."""
    pattern = re.compile(
        rf"(?:\r?\n)*{re.escape(start_marker)}.*?{re.escape(end_marker)}(?:\r?\n)*",
        re.DOTALL,
    )
    if not pattern.search(content):
        return content, False
    cleaned = pattern.sub("\n\n", content).strip()
    return (cleaned + "\n" if cleaned else ""), True


def build_merged_markdown(
    existing_content: str,
    rules: List[Rule],
    *,
    config: Optional[ProjectConfig] = None,
    context: Optional[Dict[str, Any]] = None,
    ag_kit_enabled: bool = True,
    impeccable_enabled: bool = True,
    extra_blocks: Optional[List[Tuple[str, str, str]]] = None,
    remove_rule_ids: Optional[Sequence[str]] = None,
    codex: bool = False,
) -> Tuple[str, MergeResult]:
    """Pure function: validate markers, merge rules & runtime blocks, report exact diff status."""
    if existing_content:
        validate_markers(existing_content)

    result = MergeResult()
    working = existing_content

    # Legacy untagged migrations (never modify unrelated custom user sections)
    legacy_replacements = [
        (
            "language",
            re.compile(r"(?:\r?\n)?INPUT_LANGUAGE is [^\r\n]+\r?\nOUTPUT_LANGUAGE is [^\r\n]+", re.MULTILINE),
        ),
        (
            "engineering-standards",
            re.compile(
                r"(?:\r?\n)?(?:<!-- ag-init:rule:no-badges:start -->.*?<!-- ag-init:rule:no-badges:end -->|## UI Rule: Prohibit Decorative Badges and Pills.*?(?=\r?\n## |\Z))",
                re.DOTALL,
            ),
        ),
        (
            "github-cicd",
            re.compile(r"(?:\r?\n)?## GitHub CI/CD (?:& Releases|& Release Management).*?(?=\r?\n## |\Z)", re.DOTALL),
        ),
    ]

    if any(getattr(r, "id", None) == "engineering-standards" for r in rules if r):
        working, _ = remove_marked_block_text(
            working,
            "<!-- ag-init:rule:no-badges:start -->",
            "<!-- ag-init:rule:no-badges:end -->",
        )

    for rule in rules:
        if not rule or not getattr(rule, "id", None):
            continue
        start_tag, end_tag = get_rule_delimiters(rule.id)
        rendered_body = render_rule_body(
            rule,
            config=config,
            context=context,
            ag_kit_enabled=ag_kit_enabled,
            impeccable_enabled=impeccable_enabled,
            codex=codex,
        )
        tagged_block = f"{start_tag}\n{rendered_body}\n{end_tag}"
        tagged_regex = re.compile(rf"{re.escape(start_tag)}.*?{re.escape(end_tag)}", re.DOTALL)
        existing_match = tagged_regex.search(working)

        if existing_match:
            if existing_match.group(0) == tagged_block:
                result.rules_unchanged.append(rule.id)
            else:
                working = working[:existing_match.start()] + tagged_block + working[existing_match.end():]
                result.rules_updated.append(rule.id)
        else:
            replaced_legacy = False
            for legacy_id, legacy_rx in legacy_replacements:
                if legacy_id == rule.id and legacy_rx.search(working):
                    working = legacy_rx.sub(f"\n\n{tagged_block}", working, count=1)
                    result.rules_updated.append(rule.id)
                    replaced_legacy = True
                    break
            if not replaced_legacy:
                if working.strip():
                    working = working.rstrip() + f"\n\n{tagged_block}\n"
                else:
                    working = f"{tagged_block}\n"
                result.rules_added.append(rule.id)

    for rem_id in (remove_rule_ids or ()):
        s_tag, e_tag = get_rule_delimiters(rem_id)
        working, removed = remove_marked_block_text(working, s_tag, e_tag)
        if removed:
            result.changed = True

    for start_marker, end_marker, block_text in (extra_blocks or ()):
        working, block_changed = upsert_marked_block_text(
            working, start_marker, end_marker, block_text, append=True
        )
        if block_changed:
            result.changed = True

    final_content = (working.strip() + "\n") if working.strip() else ""
    result.changed = final_content != existing_content
    return final_content, result


def merge_rules_into_agents_md(
    agents_md_path: Path,
    rules: List[Rule],
    context: Optional[Dict[str, Any]] = None,
    create_backup: bool = True,
    dry_run: bool = False,
    codex: bool = False,
    config: Optional[ProjectConfig] = None,
    ag_kit_enabled: bool = True,
    impeccable_enabled: bool = True,
) -> MergeResult:
    """Merge rules into AGENTS.md idempotently with marker validation, atomic writes, and unique backups."""
    root = agents_md_path.parent
    rel_name = agents_md_path.name
    safe_target = resolve_safe_path(root, rel_name)

    existing_content = ""
    if safe_target.exists():
        existing_content = safe_target.read_text(encoding="utf-8")

    final_content, result = build_merged_markdown(
        existing_content,
        rules,
        config=config,
        context=context,
        ag_kit_enabled=ag_kit_enabled,
        impeccable_enabled=impeccable_enabled,
        codex=codex,
    )
    result.target_path = safe_target

    if dry_run or not result.changed:
        return result

    if create_backup and existing_content.strip():
        snap = create_backup_snapshot(root, [rel_name], reason="rules-merge")
        result.backup_id = snap.id
        entry_file = snap.path / "files" / rel_name
        result.backup_path = entry_file if entry_file.is_file() else snap.path

    atomic_write_text(safe_target, final_content)
    return result
