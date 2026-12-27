"""Previewable migration engine for legacy 0.5.0 Codex layouts, mixed forks, and legacy markers.

Safety invariants:
1. Respect explicit existing .ag-init/config.yaml runtime selections (never activate Codex from an empty .codex/ dir).
2. Check AGENTS.md legacy marker conflicts BEFORE moving referenced Antislop files so preserved links stay intact.
3. Stage legacy .codex/{agents,workflows,memory,rules,scripts,schemas,hooks} into shared .agents/* and translate
   recognized .codex/* references in moved text files against the planned filesystem.
4. Build ONE unified prospective skill inventory (on-disk - removals + moves + reserved) BEFORE invoking
   CodexAdapter and validate canonical paths + frontmatter names before returning exit 0.
5. Record .ag-init/state.json baselines inside the same ChangePlan for generated artifacts and recognized
   historical 0.5.0 bundled files (never adopting unknown local edits).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import yaml

from ag_init.adapters.codex import (
    CODEX_RUNTIME_END,
    CODEX_RUNTIME_START,
    LEGACY_CODEX_END,
    LEGACY_CODEX_START,
    CodexAdapter,
)
from ag_init.config import (
    CONFIG_REL_PATH,
    STATE_REL_PATH,
    InstalledPackageState,
    ProjectConfig,
    ProjectState,
    detect_legacy_runtimes,
    extract_profile_from_agents_md,
    infer_project_profile,
    load_project_config,
    load_project_state,
    recover_codex_hook_ownership,
)
from ag_init.fs_ops import (
    ApplyReport,
    ChangePlan,
    PlanEntry,
    apply_plan,
    is_link_or_junction,
    load_backup_created_paths,
    resolve_safe_path,
    sha256_bytes,
)
from ag_init.registry import scan_skill_inventory
from ag_init.runner import (
    ANTISLOP_POINTER_END,
    ANTISLOP_POINTER_START,
    get_bundled_agents_dir,
    rewrite_codex_references,
)

# Historical SHA-256 hashes (raw/LF-normalized) for legacy antislop-ai skills
# so migrating <=0.5.0 workspaces preserves ownership tracking without shipping antislop files.
_LEGACY_ANTISLOP_HASHES: Dict[str, Set[str]] = {
    ".agents/skills/antislop/SKILL.md": {"64a1ff70bafbfb7a105083cdff0026a6f09baf7e19d3aa1bc3e880cf7233f90c"},
    ".agents/skills/antislop/VERSION": {"849bb24c350da9619a368892a29aba02c699dd6c1dc087da2b649aafad978b78"},
    ".agents/skills/antislop-code/SKILL.md": {"004933009d352710dcbea7817101d5c188474a442e3ece26a6e0c18d3223898f"},
    ".agents/skills/antislop-copywriting/SKILL.md": {"2434a6fb0603dea1e62d4c1968382def47af779bd0e43b2130edd49df41ba444"},
    ".agents/skills/antislop-human/contrast-check.py": {"393e6433d120632aa11184792a16cd7b325924dbc9993477825d9aa67fdbfe6e"},
    ".agents/skills/antislop-human/contrast-mcp.py": {"185bea237eb28968908915aae32e9c1f043bc9cae5c7a157eec4651bee1fc3e9"},
    ".agents/skills/antislop-human/SKILL.md": {"cfa37d69600e08d37561163d8b794019204f1db1ccb6127bd2a6da23036401b6"},
    ".agents/skills/antislop-layoutmobile/SKILL.md": {"8613395a5109f637837f5c24f0ce5e58a96df1c2567a9f7666fcaecc47ff39cd"},
    ".agents/skills/antislop-ui/SKILL.md": {"47d9892771253f544f7eb2e40af35fd5c31407dcd8c048183bbd1de5a00a4bbe"},
}

_TEXT_SUFFIXES = {".md", ".txt", ".py", ".sh", ".ps1", ".json", ".toml", ".yaml", ".yml"}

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

_LEGACY_DIR_MAP: Tuple[Tuple[str, str], ...] = (
    (".codex/agents", ".agents/agent"),
    (".codex/workflows", ".agents/workflows"),
    (".codex/memory", ".agents/memory"),
    (".codex/rules", ".agents/rules"),
    (".codex/scripts", ".agents/scripts"),
    (".codex/schemas", ".agents/schemas"),
    (".codex/hooks", ".agents/hooks"),
)


def _normalize_block_lines(block_body: str) -> Tuple[str, ...]:
    return tuple(
        re.sub(r"[ \t]+", " ", line.strip())
        for line in block_body.replace("\r\n", "\n").splitlines()
        if line.strip()
    )


def _is_standard_legacy_codex_block(block_body: str) -> bool:
    """Match ONLY complete known historical boilerplate templates (whitespace-normalized)."""
    return _normalize_block_lines(block_body) in _EXACT_HISTORICAL_CODEX_BLOCKS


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


def _parse_skill_name_bytes(raw_bytes: bytes, fallback: str) -> str:
    text = raw_bytes.decode("utf-8", errors="replace")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1])
                if isinstance(meta, dict) and meta.get("name"):
                    parsed = str(meta["name"]).strip()
                    if parsed:
                        return parsed
            except yaml.YAMLError:
                pass
    return fallback


def _referenced_antislop_skills_in_block(md_text: str) -> Set[str]:
    """Return antislop skill dir names referenced as .codex/skills/<name>/SKILL.md in AGENTS.md."""
    pattern = re.compile(
        rf"{re.escape(ANTISLOP_POINTER_START)}(.*?){re.escape(ANTISLOP_POINTER_END)}",
        re.DOTALL,
    )
    match = pattern.search(md_text)
    if not match:
        return set()
    return set(re.findall(r"\.codex/skills/(antislop[a-zA-Z0-9_.-]*)/SKILL\.md", match.group(1)))


def _rewrite_antislop_pointer_paths(
    md_text: str,
    planned_paths: Set[str],
    root: Path,
) -> Tuple[str, List[str], List[str]]:
    """Rewrite stale .codex/skills/antislop* paths inside <!-- antislop:start/end -->."""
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
        rel_suffix = m.group(1)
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
    return md_text[:match.start(2)] + new_body + md_text[match.end(2):], rewritten, unresolved


def _load_known_historical_hashes() -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Return accepted SHA-256 sets for exact bundled historical 0.5.0/0.6.x files.

    Matches raw bundled bytes AND legacy .codex/-rewritten bytes (and CRLF/LF variants)
    so only verified unmodified toolkit files receive a baseline in state.json.
    """
    ag_kit_hashes: Dict[str, Set[str]] = {}
    bundled_agents = get_bundled_agents_dir()
    if bundled_agents.is_dir():
        for dirpath, _dirnames, filenames in os.walk(bundled_agents):
            for fname in filenames:
                src = Path(dirpath) / fname
                rel = f".agents/{src.relative_to(bundled_agents).as_posix()}"
                raw = src.read_bytes()
                candidates = {sha256_bytes(raw)}
                if src.suffix.lower() in _TEXT_SUFFIXES:
                    try:
                        txt = raw.decode("utf-8")
                        candidates.add(sha256_bytes(txt.replace("\r\n", "\n").encode("utf-8")))
                        rw = rewrite_codex_references(txt)
                        rw_lf = rw.replace("\r\n", "\n")
                        candidates.add(sha256_bytes(rw_lf.encode("utf-8")))
                        candidates.add(sha256_bytes(_rewrite_legacy_refs_to_shared(rw_lf).encode("utf-8")))
                        # Also match partial rewrites where only existing script/skill paths were translated
                        def _only_real_refs(s: str, base_root: Path) -> str:
                            def _rep(m: re.Match[str]) -> str:
                                new_r = _rewrite_legacy_refs_to_shared(m.group(0))
                                rel_sub = new_r.removeprefix(".agents/")
                                return new_r if (base_root / Path(*rel_sub.split("/"))).exists() else m.group(0)
                            return re.sub(
                                r"\.codex/(?:skills|scripts|agents|workflows|rules|memory|schemas|hooks)/[A-Za-z0-9_./-]+",
                                _rep,
                                s,
                            )
                        candidates.add(sha256_bytes(_only_real_refs(rw_lf, bundled_agents).encode("utf-8")))
                    except UnicodeDecodeError:
                        pass
                ag_kit_hashes[rel] = candidates

    antislop_hashes: Dict[str, Set[str]] = {
        rel: set(vals) for rel, vals in _LEGACY_ANTISLOP_HASHES.items()
    }

    return ag_kit_hashes, antislop_hashes


def _has_concrete_legacy_codex_files(root: Path) -> bool:
    for rel in (".codex/skills", ".codex/agents", ".codex/workflows", ".codex/rules", ".codex/memory", ".codex/scripts"):
        p = root / Path(*rel.split("/"))
        if p.is_dir() and any(p.rglob("*")):
            return True
    return False


def _strip_state_timestamps(d: Dict) -> Dict:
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


def _stage_legacy_codex_sources(
    root: Path,
    *,
    skip_targets: Optional[Set[str]] = None,
    stage_legacy_copies: bool = True,
) -> Tuple[Dict[str, bytes], Dict[str, bytes]]:
    """Read existing .agents/* and (when allowed) missing legacy 0.5.0 .codex/* trees.

    Skips any target path in `skip_targets` (previously imported paths that may have been
    intentionally deleted locally) and skips legacy staging entirely when `stage_legacy_copies`
    is False (e.g. `ag-kit` is excluded/removed).
    """
    staged: Dict[str, bytes] = {}
    to_copy_to_agents: Dict[str, bytes] = {}
    skipped = skip_targets or set()

    for _old_sub, new_sub in _LEGACY_DIR_MAP:
        src_dir = root / Path(*new_sub.split("/"))
        if src_dir.is_dir() and not is_link_or_junction(src_dir):
            for dirpath, dirnames, filenames in os.walk(src_dir, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = sorted(d for d in dirnames if not is_link_or_junction(cur / d))
                for fname in sorted(filenames):
                    fpath = cur / fname
                    if is_link_or_junction(fpath) or not fpath.is_file():
                        continue
                    rel = f"{new_sub}/{fpath.relative_to(src_dir).as_posix()}"
                    staged[rel] = fpath.read_bytes()

    if not stage_legacy_copies:
        return staged, to_copy_to_agents

    for old_sub, new_sub in _LEGACY_DIR_MAP:
        old_dir = root / Path(*old_sub.split("/"))
        if not old_dir.is_dir() or is_link_or_junction(old_dir):
            continue
        for dirpath, dirnames, filenames in os.walk(old_dir, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not is_link_or_junction(cur / d))
            for fname in sorted(filenames):
                # Never copy native generated .codex/agents/*.toml into .agents/agent/
                if old_sub == ".codex/agents" and fname.lower().endswith(".toml"):
                    continue
                if old_sub in (".codex/agents", ".codex/workflows", ".codex/memory") and not fname.lower().endswith(".md"):
                    continue
                fpath = cur / fname
                if is_link_or_junction(fpath) or not fpath.is_file():
                    continue
                target_rel = f"{new_sub}/{fpath.relative_to(old_dir).as_posix()}"
                if target_rel in staged or target_rel in skipped:
                    continue
                raw_bytes = fpath.read_bytes()
                if fpath.suffix.lower() in _TEXT_SUFFIXES:
                    try:
                        txt = raw_bytes.decode("utf-8")
                        translated = _rewrite_legacy_refs_to_shared(txt).encode("utf-8")
                        staged[target_rel] = translated
                        to_copy_to_agents[target_rel] = translated
                        continue
                    except UnicodeDecodeError:
                        pass
                staged[target_rel] = raw_bytes
                to_copy_to_agents[target_rel] = raw_bytes

    return staged, to_copy_to_agents


def _translate_moved_file_refs(
    rel_path: str,
    raw_bytes: bytes,
    all_planned_files: Set[str],
    root: Path,
) -> bytes:
    """Translate recognized .codex/* refs inside moved skill/doc text files when targets exist."""
    suffix = Path(rel_path).suffix.lower()
    if suffix not in _TEXT_SUFFIXES:
        return raw_bytes
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes

    def _replace_match(m: re.Match[str]) -> str:
        old_ref = m.group(0)
        new_ref = _rewrite_legacy_refs_to_shared(old_ref)
        if new_ref != old_ref and (new_ref in all_planned_files or (root / new_ref).exists()):
            return new_ref
        return old_ref

    updated = re.sub(
        r"\.codex/(?:skills|scripts|agents|workflows|rules|memory|schemas|hooks)/[A-Za-z0-9_./-]+",
        _replace_match,
        text,
    )
    return updated.encode("utf-8") if updated != text else raw_bytes


def build_migration_plan(project_dir: Path) -> ChangePlan:
    """Inspect a legacy or mixed-fork project and build a safe, previewable migration ChangePlan."""
    root = project_dir.resolve()
    plan = ChangePlan(root=root, reason="migrate-legacy")

    agents_md_path = root / "AGENTS.md"
    existing_md = agents_md_path.read_text(encoding="utf-8") if agents_md_path.is_file() else ""

    existing_cfg = load_project_config(root)
    existing_state = load_project_state(root)
    next_state = ProjectState.from_dict(existing_state.to_dict())

    if existing_cfg is not None:
        # Finding #6: Respect explicit existing runtime selection — never activate Codex from an empty .codex/ dir.
        cfg = existing_cfg
        codex_active = "codex" in cfg.runtimes
    else:
        detected = detect_legacy_runtimes(root)
        if "codex" not in detected and (
            _has_concrete_legacy_codex_files(root) or LEGACY_CODEX_START in existing_md
        ):
            detected.append("codex")
        cfg = ProjectConfig(runtimes=detected)
        codex_active = "codex" in cfg.runtimes

    # Pre-check AGENTS.md legacy marker conflict BEFORE moving referenced Antislop skills (Finding #4)
    agents_md_conflict: Optional[str] = None
    legacy_block_match: Optional[re.Match[str]] = None
    if existing_md and LEGACY_CODEX_START in existing_md:
        pattern = re.compile(
            rf"{re.escape(LEGACY_CODEX_START)}(.*?){re.escape(LEGACY_CODEX_END)}",
            re.DOTALL,
        )
        legacy_block_match = pattern.search(existing_md)
        if legacy_block_match:
            if not _is_standard_legacy_codex_block(legacy_block_match.group(1)):
                agents_md_conflict = (
                    "Legacy ag-kit:codex block does not match a known historical template; "
                    "preserved byte-for-byte for manual review."
                )
        else:
            agents_md_conflict = "Malformed legacy ag-kit:codex start marker without matching end marker."

    defer_antislop_skills: Set[str] = set()
    referenced_as_skills = _referenced_antislop_skills_in_block(existing_md)
    unresolved_precheck = [
        f".codex/skills/{s}/SKILL.md"
        for s in sorted(referenced_as_skills)
        if not (root / ".codex" / "skills" / s / "SKILL.md").is_file()
        and not (root / ".agents" / "skills" / s / "SKILL.md").is_file()
    ]
    if agents_md_conflict is not None or unresolved_precheck:
        # Defer moving ALL Antislop skills referenced by the block so zero working links break on conflict.
        defer_antislop_skills = set(referenced_as_skills)
        if defer_antislop_skills:
            reason_why = (
                "legacy marker conflict"
                if agents_md_conflict is not None
                else f"missing referenced skill(s): {', '.join(unresolved_precheck)}"
            )
            plan.warnings.append(
                f"Deferred moving Antislop skill(s) referenced by preserved AGENTS.md ({reason_why}): "
                + ", ".join(sorted(defer_antislop_skills))
            )

    if not codex_active:
        if existing_cfg is None:
            extracted = extract_profile_from_agents_md(agents_md_path)
            if extracted is not None:
                cfg.project_profile.merge_missing_from(extracted)
            cfg.project_profile.merge_missing_from(infer_project_profile(root))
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

    ag_kit_excluded = "ag-kit" in cfg.excluded_packages
    antislop_excluded = "antislop-ai" in cfg.excluded_packages
    previously_imported = set(existing_state.imported_legacy_paths)
    # Finding #5: Respect intentional local deletions of previously managed files even on older 0.6.2 state
    # schemas that lack `imported_legacy_paths`.
    intentionally_deleted: Set[str] = {
        rel for rel, meta in existing_state.managed_files.items() if meta.managed and not (root / rel).exists()
    }
    skip_legacy_targets = previously_imported | intentionally_deleted

    # Findings #1, #3, #4, #5: Use validated, chronological backup-manifest provenance (`reason == "migrate-legacy"`)
    # to recover files created by an earlier migration without reclaiming removed/reinstalled files or crashing on
    # malformed manifests (e.g. `[]`).
    manifest_migrated_paths = load_backup_created_paths(
        root,
        reasons=("migrate-legacy",),
        warnings=plan.warnings,
    )
    is_manifest_recovery = bool(manifest_migrated_paths)

    planned_add_bytes: Dict[str, bytes] = {}
    planned_remove_paths: Set[str] = set()
    moved_skill_files: List[Tuple[str, str, bytes]] = []  # (src_rel, dest_rel, raw_bytes)
    migration_origin_paths: Set[str] = set()

    # 1. Stage legacy 0.5.0 .codex/{agents,workflows,memory,rules,scripts,schemas,hooks} -> .agents/*
    # Respect package exclusions and previously imported / intentionally deleted paths.
    staged_sources, missing_shared_copies = _stage_legacy_codex_sources(
        root,
        skip_targets=skip_legacy_targets,
        stage_legacy_copies=not ag_kit_excluded,
    )
    for rel_path, data in sorted(missing_shared_copies.items()):
        dest = resolve_safe_path(root, rel_path)
        if not dest.exists():
            planned_add_bytes[rel_path] = data
            migration_origin_paths.add(rel_path)

    # 2. Collect legacy .codex/skills/ -> shared .agents/skills/ moves grouped atomically by top-level skill
    legacy_codex_skills = root / ".codex" / "skills"
    if legacy_codex_skills.is_dir() and not is_link_or_junction(legacy_codex_skills):
        files_by_skill: Dict[str, List[Tuple[str, str, Path, Path]]] = {}
        for dirpath, dirnames, filenames in os.walk(legacy_codex_skills, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not is_link_or_junction(cur / d))
            for fname in sorted(filenames):
                src_file = cur / fname
                if is_link_or_junction(src_file) or not src_file.is_file():
                    continue
                rel_inside = src_file.relative_to(legacy_codex_skills).as_posix()
                top_skill = rel_inside.split("/")[0]
                src_rel = f".codex/skills/{rel_inside}"
                dest_rel = f".agents/skills/{rel_inside}"
                dest_file = resolve_safe_path(root, dest_rel)
                files_by_skill.setdefault(top_skill, []).append((src_rel, dest_rel, src_file, dest_file))

        for top_skill, entries in sorted(files_by_skill.items()):
            if top_skill in defer_antislop_skills:
                continue
            if antislop_excluded and top_skill.startswith("antislop"):
                continue

            # Check whole skill unit first: if ANY file differs from .agents/skills/<top_skill>/,
            # defer moving ALL sibling files (e.g. references/local.md) so the retained skill stays intact!
            conflicting_entries = []
            for src_rel, dest_rel, src_file, dest_file in entries:
                if dest_file.exists():
                    if sha256_bytes(src_file.read_bytes()) != sha256_bytes(dest_file.read_bytes()):
                        conflicting_entries.append((src_rel, dest_rel))

            if conflicting_entries:
                for src_rel, dest_rel in conflicting_entries:
                    plan.entries.append(
                        PlanEntry(
                            rel_path=src_rel,
                            action="conflict",
                            reason=(
                                f"Differs from shared {dest_rel}; entire '{top_skill}' legacy skill "
                                "and its supporting files preserved for manual review."
                            ),
                            owner="migrate",
                        )
                    )
                continue

            for src_rel, dest_rel, src_file, dest_file in entries:
                if dest_rel in skip_legacy_targets and not dest_file.exists():
                    # Previously imported or managed and intentionally deleted locally — do not resurrect!
                    continue
                src_bytes = src_file.read_bytes()
                if not dest_file.exists():
                    moved_skill_files.append((src_rel, dest_rel, src_bytes))
                    planned_add_bytes[dest_rel] = src_bytes
                    migration_origin_paths.add(dest_rel)
                    planned_remove_paths.add(src_rel)
                else:
                    # Exact duplicate (already verified identical above)
                    planned_remove_paths.add(src_rel)
                    plan.entries.append(
                        PlanEntry(
                            rel_path=src_rel,
                            action="remove",
                            reason=f"Exact duplicate of shared {dest_rel}",
                            owner="migrate",
                        )
                    )

    # Translate recognized .codex/* script/skill references inside moved skill files using full planned filesystem
    all_planned_files = set(planned_add_bytes.keys())
    if (root / ".agents").is_dir():
        for dirpath, dirnames, filenames in os.walk(root / ".agents", followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = [d for d in dirnames if not is_link_or_junction(cur / d)]
            for fname in filenames:
                fp = cur / fname
                if not is_link_or_junction(fp) and fp.is_file():
                    all_planned_files.add(fp.relative_to(root).as_posix())

    for src_rel, dest_rel, raw_bytes in moved_skill_files:
        translated = _translate_moved_file_refs(dest_rel, raw_bytes, all_planned_files, root)
        planned_add_bytes[dest_rel] = translated
        plan.entries.append(
            PlanEntry(
                rel_path=dest_rel,
                action="add",
                reason=f"Move legacy skill file from {src_rel} to shared .agents/skills/",
                owner="migrate",
                content=translated,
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

    for rel_path, data in sorted(missing_shared_copies.items()):
        dest = resolve_safe_path(root, rel_path)
        if not dest.exists():
            plan.entries.append(
                PlanEntry(
                    rel_path=rel_path,
                    action="add",
                    reason="Stage legacy 0.5.0 resource into shared .agents/ layout",
                    owner="migrate",
                    content=data,
                )
            )

    # 3. Build prospective skill inventory BEFORE invoking CodexAdapter (Findings #1 & #5)
    prospective_skill_locs: Dict[str, List[str]] = {}
    skill_roots = {
        label: root / label
        for label in (".agents/skills", ".codex/skills", ".gemini/skills")
        if (root / label).is_dir()
    }
    if skill_roots:
        for item in scan_skill_inventory(skill_roots)["entries"]:
            if item["skill_md"] in planned_remove_paths:
                continue
            prospective_skill_locs.setdefault(item["name"], []).append(item["location"])

    for dest_rel, data in sorted(planned_add_bytes.items()):
        if dest_rel.startswith(".agents/skills/") and dest_rel.endswith("/SKILL.md"):
            loc = dest_rel[: -len("/SKILL.md")]
            name = _parse_skill_name_bytes(data, Path(loc).name)
            locs = prospective_skill_locs.setdefault(name, [])
            if loc not in locs:
                locs.append(loc)

    # 4. Generate native Codex TOMLs & explicit workflow skills respecting reserved paths & prospective inventory
    if existing_cfg is None:
        extracted = extract_profile_from_agents_md(agents_md_path)
        if extracted is not None:
            cfg.project_profile.merge_missing_from(extracted)
        cfg.project_profile.merge_missing_from(infer_project_profile(root))

    adapter_staged = dict(staged_sources)
    for rel_k, rel_v in planned_add_bytes.items():
        if rel_k.startswith(".agents/skills/") and rel_k.endswith("/SKILL.md") and rel_k not in adapter_staged:
            adapter_staged[rel_k] = rel_v

    adapter = CodexAdapter()
    impeccable_present = (
        "impeccable" not in cfg.excluded_packages
        and (
            "impeccable" in existing_state.packages
            or (root / ".agents" / "skills" / "impeccable").is_dir()
        )
    )
    proj = adapter.project(
        root,
        staged_agents_files=adapter_staged,
        selected_workflows=cfg.effective_workflows(),
        known_workflows=existing_state.known_workflows,
        impeccable_enabled=impeccable_present,
        ag_kit_enabled="ag-kit" not in cfg.excluded_packages,
        codex_hooks=cfg.codex_hooks,
        codex_mcp=cfg.codex_mcp,
        reserved_skill_locations=prospective_skill_locs,
        reserved_paths=set(planned_add_bytes.keys()),
    )
    plan.warnings.extend(proj.warnings)

    # Finding #1: If a custom/moved skill reserved an ag-<workflow> slot so the default wrapper was skipped,
    # flag an explicit conflict when ownership cannot be resolved automatically.
    moved_skill_mds = {d for _, d, _ in moved_skill_files if d.endswith("/SKILL.md")}
    for wf_warning in proj.warnings:
        if wf_warning.startswith("Skipped generating `.agents/skills/ag-"):
            m_wf = re.search(r"Skipped generating `(\.agents/skills/ag-[^/`]+)/?`", wf_warning)
            if m_wf:
                target_skill_md = f"{m_wf.group(1)}/SKILL.md"
                if target_skill_md in moved_skill_mds or (root / target_skill_md).is_file():
                    plan.entries.append(
                        PlanEntry(
                            rel_path=target_skill_md,
                            action="conflict",
                            reason=wf_warning,
                            owner="migrate",
                        )
                    )

    now_iso = datetime.now(timezone.utc).isoformat()
    generated_workflow_names: List[str] = []
    for rel_path, data in sorted(proj.files.items()):
        if rel_path.startswith(".agents/skills/ag-") and rel_path.endswith("/SKILL.md"):
            skill_name = rel_path.split("/")[2]
            loc = f".agents/skills/{skill_name}"
            locs = prospective_skill_locs.setdefault(skill_name, [])
            if loc not in locs:
                locs.append(loc)
            generated_workflow_names.append(skill_name.removeprefix("ag-"))

        dest = resolve_safe_path(root, rel_path)
        is_shared_wf_skill = rel_path.startswith(".agents/skills/ag-") and rel_path.endswith("/SKILL.md")
        owner = "ag-init-workflows" if is_shared_wf_skill else proj.owners.get(rel_path, "codex-adapter")
        src_pkg = "ag-init:workflows" if is_shared_wf_skill else "runtime:codex"
        if rel_path in intentionally_deleted:
            # Respect intentional local deletion of a previously managed generated file (Finding #5)
            continue
        if dest.is_file():
            if sha256_bytes(dest.read_bytes()) == sha256_bytes(data):
                plan.entries.append(PlanEntry(rel_path=rel_path, action="noop", reason="Up to date"))
                # Finding #1 & #4: Record baseline ONLY if a migrate-legacy backup manifest proves
                # an earlier migration actually created this generated wrapper (never adopt pre-existing files!).
                if rel_path in manifest_migrated_paths and rel_path not in next_state.managed_files:
                    next_state.record_file(
                        rel_path, sha256_bytes(data), owner=owner, source_package=src_pkg, managed=True
                    )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path=rel_path,
                        action="preserve_legacy",
                        reason="Existing file differs; preserved during migration",
                    )
                )
        elif rel_path not in planned_add_bytes:
            plan.entries.append(
                PlanEntry(
                    rel_path=rel_path,
                    action="add",
                    reason="Generated native Codex artifact",
                    owner=owner,
                    content=data,
                )
            )
            planned_add_bytes[rel_path] = data
            all_planned_files.add(rel_path)
            next_state.record_file(rel_path, sha256_bytes(data), owner=owner, source_package=src_pkg, managed=True)

    # Finding #2 & #3: Persist hook registration ownership ONLY when migration actually inserts a hook
    # (or when state.json did not explicitly record False and shared backup-manifest provenance proves creation).
    recovered_hook_owned, _hook_flag_explicit, hook_ownership_ambiguous = recover_codex_hook_ownership(
        root,
        existing_state,
        warnings=plan.warnings,
    )
    if proj.hook_registration_inserted or recovered_hook_owned:
        next_state.codex_hook_registration_owned = True
    elif hook_ownership_ambiguous and not cfg.codex_hooks:
        plan.warnings.append(
            "Hook registration in .codex/hooks.json could not be proven ag-init-owned; "
            "it was left unchanged for manual review."
        )

    codex_block: Optional[str] = None
    if "AGENTS.md" in proj.instruction_blocks:
        _, _, codex_block = proj.instruction_blocks["AGENTS.md"]

    # 5. Update AGENTS.md safely (strict historical marker check + Antislop path rewrite)
    if existing_md:
        working_md = existing_md
        agents_md_reasons: List[str] = []

        if legacy_block_match is not None and agents_md_conflict is None and codex_block is not None:
            if CODEX_RUNTIME_START in working_md:
                working_md = (working_md[:legacy_block_match.start()] + working_md[legacy_block_match.end():]).strip() + "\n"
                agents_md_reasons.append("Removed duplicate historical ag-kit:codex block")
            else:
                working_md = (
                    working_md[:legacy_block_match.start()] + codex_block + working_md[legacy_block_match.end():]
                ).strip() + "\n"
                agents_md_reasons.append("Migrated historical ag-kit:codex block to ag-init:runtime:codex")

        if agents_md_conflict is not None:
            plan.entries.append(
                PlanEntry(
                    rel_path="AGENTS.md",
                    action="conflict",
                    reason=agents_md_conflict,
                    owner="migrate",
                )
            )
        else:
            working_md, rewritten_as, unresolved_as = _rewrite_antislop_pointer_paths(
                working_md, all_planned_files, root
            )
            if rewritten_as:
                agents_md_reasons.append(f"Updated {len(rewritten_as)} Antislop pointer path(s) to .agents/skills/")
            if unresolved_as:
                plan.entries.append(
                    PlanEntry(
                        rel_path="AGENTS.md",
                        action="conflict",
                        reason="Unresolved Antislop pointer reference(s) after migration: " + ", ".join(unresolved_as),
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

    # 6. Validate final prospective inventory for duplicate frontmatter skill names (Finding #5)
    for skill_name, locs in sorted(prospective_skill_locs.items()):
        unique_locs = sorted(set(locs))
        if len(unique_locs) > 1:
            already_flagged = any(
                e.is_conflict and any(e.rel_path.startswith(loc + "/") for loc in unique_locs)
                for e in plan.entries
            )
            if not already_flagged:
                plan.entries.append(
                    PlanEntry(
                        rel_path=f"{unique_locs[0]}/SKILL.md",
                        action="conflict",
                        reason=f"Duplicate skill '{skill_name}' in prospective layout: {', '.join(unique_locs)}.",
                        owner="migrate",
                    )
                )

    # 7. Record verified historical 0.5.0 baselines ONLY for paths actually moved/staged by this migration
    # (or under the narrow 0.6.1 recovery path when config.yaml exists with codex but state.json is absent).
    ag_kit_known, antislop_known = _load_known_historical_hashes()
    ag_kit_version = "unknown"
    antislop_version = "unknown"
    ag_kit_recorded = 0
    antislop_recorded = 0

    baseline_candidates = set(migration_origin_paths)
    if is_manifest_recovery:
        # Per-file recovery strictly for files evidenced by an earlier `migrate-legacy` backup manifest.
        evidenced_existing = manifest_migrated_paths & all_planned_files
        baseline_candidates |= evidenced_existing
        unresolved_recovery: List[str] = []
        for rel_path in sorted(evidenced_existing):
            fp = root / rel_path
            if rel_path in planned_add_bytes or not fp.is_file():
                continue
            raw_cur = fp.read_bytes()
            translated_cur = _translate_moved_file_refs(rel_path, raw_cur, all_planned_files, root)
            digest_cur = sha256_bytes(raw_cur)
            digest_cur_lf = sha256_bytes(raw_cur.replace(b"\r\n", b"\n"))
            known_set = ag_kit_known.get(rel_path) or antislop_known.get(rel_path)
            if known_set and (digest_cur in known_set or digest_cur_lf in known_set):
                if translated_cur != raw_cur:
                    plan.entries.append(
                        PlanEntry(
                            rel_path=rel_path,
                            action="update",
                            reason="Migration recovery: translated stale .codex/* reference to .agents/*",
                            owner="migrate",
                            content=translated_cur,
                        )
                    )
                    planned_add_bytes[rel_path] = translated_cur
            elif rel_path in ag_kit_known or rel_path in antislop_known:
                unresolved_recovery.append(rel_path)
        if unresolved_recovery:
            plan.warnings.append(
                f"Migration recovery left {len(unresolved_recovery)} modified/unrecognized file(s) unowned: "
                + ", ".join(unresolved_recovery[:5])
                + ("..." if len(unresolved_recovery) > 5 else "")
            )

    # Finding #5: When backup history is absent on a workspace that already looks migrated/configured for codex,
    # warn loudly about stale `.codex/*` refs even when partial state.json exists, without silently adopting files.
    if not is_manifest_recovery and existing_cfg is not None:
        stale_refs: List[str] = []
        for rel_path in sorted(all_planned_files):
            if not rel_path.endswith(".md"):
                continue
            if rel_path in planned_add_bytes:
                raw_cur = planned_add_bytes[rel_path]
            else:
                fp = root / rel_path
                if not fp.is_file():
                    continue
                raw_cur = fp.read_bytes()
            translated_cur = _translate_moved_file_refs(rel_path, raw_cur, all_planned_files, root)
            if translated_cur != raw_cur:
                stale_refs.append(rel_path)
        if stale_refs:
            plan.warnings.append(
                f"Backup history unavailable; {len(stale_refs)} file(s) retain stale legacy `.codex/*` references "
                "and were left unowned for manual review: "
                + ", ".join(stale_refs[:5])
                + ("..." if len(stale_refs) > 5 else "")
            )

    for rel_path in sorted(baseline_candidates):
        if rel_path in next_state.managed_files:
            continue
        if rel_path in planned_add_bytes:
            raw = planned_add_bytes[rel_path]
        else:
            fp = root / rel_path
            if not fp.is_file():
                continue
            raw = fp.read_bytes()
        digest = sha256_bytes(raw)
        digest_lf = sha256_bytes(raw.replace(b"\r\n", b"\n"))
        if not ag_kit_excluded and rel_path in ag_kit_known and (digest in ag_kit_known[rel_path] or digest_lf in ag_kit_known[rel_path]):
            next_state.record_file(rel_path, digest, owner="ag-kit", source_package="ag-kit", managed=True)
            ag_kit_recorded += 1
        elif not antislop_excluded and rel_path in antislop_known and (digest in antislop_known[rel_path] or digest_lf in antislop_known[rel_path]):
            # Record historical ownership strictly for safe retirement via update/remove;
            # never register retired 'antislop-ai' as an active entry in next_state.packages (R16).
            next_state.record_file(rel_path, digest, owner="antislop-ai", source_package="antislop-ai", managed=True)
            antislop_recorded += 1

    # Record completed legacy imports so deleted files are never resurrected on repeat migrate (Finding #4)
    if migration_origin_paths:
        next_state.imported_legacy_paths = sorted(
            set(next_state.imported_legacy_paths) | set(migration_origin_paths)
        )

    # Derive versions truthfully from resulting .agents/ OR legacy .codex/ source (Finding #5)
    for ver_candidate in (".agents/VERSION", ".codex/VERSION"):
        if ver_candidate in planned_add_bytes:
            ag_kit_version = planned_add_bytes[ver_candidate].decode("utf-8", errors="replace").strip() or ag_kit_version
            break
        vp = root / Path(*ver_candidate.split("/"))
        if vp.is_file():
            ag_kit_version = vp.read_text(encoding="utf-8", errors="replace").strip() or ag_kit_version
            break

    for as_ver_candidate in (
        ".agents/skills/antislop/VERSION",
        ".codex/skills/antislop/VERSION",
    ):
        if as_ver_candidate in planned_add_bytes:
            antislop_version = planned_add_bytes[as_ver_candidate].decode("utf-8", errors="replace").strip() or antislop_version
            break
        vp = root / Path(*as_ver_candidate.split("/"))
        if vp.is_file():
            antislop_version = vp.read_text(encoding="utf-8", errors="replace").strip() or antislop_version
            break

    # Derive installed Antislop skill list strictly from verified SKILL.md files present in resulting workspace!
    actual_antislop_skills: Set[str] = set()
    for rel_p in all_planned_files:
        parts = rel_p.split("/")
        if len(parts) == 4 and parts[0] == ".agents" and parts[1] == "skills" and parts[2].startswith("antislop") and parts[3] == "SKILL.md":
            actual_antislop_skills.add(parts[2])
    if (root / ".codex" / "skills").is_dir():
        for smd in (root / ".codex" / "skills").glob("antislop*/SKILL.md"):
            rel_s = smd.relative_to(root).as_posix()
            if rel_s not in planned_remove_paths:
                actual_antislop_skills.add(smd.parent.name)

    if not ag_kit_excluded and ag_kit_recorded > 0 and "ag-kit" not in next_state.packages:
        next_state.packages["ag-kit"] = InstalledPackageState(
            id="ag-kit",
            version=ag_kit_version,
            source="migrated-legacy",
            installed_at=now_iso,
            destination=".agents",
            skills=[],
        )
    if antislop_recorded > 0 or actual_antislop_skills:
        plan.warnings.append(
            "Detected legacy retired 'antislop-ai' skill files; 'antislop-ai' was not re-registered as an active package. "
            "Run `ag-init update` to replace and retire them in favor of 'impeccable'."
        )
    if generated_workflow_names:
        next_state.known_workflows = sorted(set(next_state.known_workflows) | set(generated_workflow_names))
    next_state.runtime_status["codex"] = {
        "configured_at": now_iso,
        "agents_generated": len(proj.generated_agents),
        "workflow_skills_generated": len(proj.generated_workflow_skills),
    }

    # 8. Persist .ag-init/config.yaml (when missing) & .ag-init/state.json (when changed)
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

    state_path = resolve_safe_path(root, STATE_REL_PATH)
    if not state_path.is_file() or _strip_state_timestamps(existing_state.to_dict()) != _strip_state_timestamps(next_state.to_dict()):
        next_state.touch()
        plan.entries.append(
            PlanEntry(
                rel_path=STATE_REL_PATH,
                action="update" if state_path.is_file() else "add",
                reason="Persist verified migration baseline and generated artifact ownership",
                owner="migrate",
                content=next_state.to_json().encode("utf-8"),
            )
        )

    return plan


def run_migration(project_dir: Path, *, dry_run: bool = False) -> ApplyReport:
    """Preview or apply legacy workspace migration via the shared plan-and-apply path."""
    plan = build_migration_plan(project_dir)
    return apply_plan(plan, dry_run=dry_run)
