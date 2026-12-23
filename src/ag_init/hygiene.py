"""Workspace hygiene: .gitignore management, directory setup, and git sanity."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

from ag_init.fs_ops import atomic_write_text, resolve_safe_path
from ag_init.runner import run_command

BACKUP_DIR_NAMES = (".ag-init-backups", ".ag-kit-backups")
REQUIRED_GITIGNORE_ENTRIES = [".ag-init-backups/", ".ag-kit-backups/"]
REVIEW_GITIGNORE_ENTRY = ".ag-review/"


def cleanup_backup_directories(target_dir: Path, dry_run: bool = False) -> List[str]:
    """Deprecated non-destructive no-op.

    Backups in .ag-init-backups/ and .ag-kit-backups/ are never deleted automatically.
    Use ``ag-init backups list|preview|restore`` to manage snapshots explicitly.
    """
    return []


def compute_gitignore_update(
    target_dir: Path,
    *,
    remove_agents_ignore: bool = True,
    include_review_ignore: bool = False,
) -> Tuple[bool, List[str], Optional[str]]:
    """Compute desired .gitignore content without mutating disk."""
    gitignore_path = resolve_safe_path(target_dir, ".gitignore")
    added_entries: List[str] = []

    existing_lines: List[str] = []
    if gitignore_path.exists():
        existing_lines = gitignore_path.read_text(encoding="utf-8").splitlines()

    cleaned_lines: List[str] = []
    removed_any = False
    for line in existing_lines:
        if remove_agents_ignore and line.strip() in (".agents", ".agents/"):
            removed_any = True
            continue
        cleaned_lines.append(line)

    normalized_existing = {
        line.strip().rstrip("/")
        for line in cleaned_lines
        if line.strip() and not line.strip().startswith("#")
    }

    required = list(REQUIRED_GITIGNORE_ENTRIES)
    if include_review_ignore:
        required.append(REVIEW_GITIGNORE_ENTRY)
    for entry in required:
        key = entry.rstrip("/")
        if key not in normalized_existing:
            added_entries.append(entry)

    modified = removed_any or bool(added_entries)
    if not modified:
        return False, [], None

    final_lines = list(cleaned_lines)
    if added_entries:
        if final_lines and final_lines[-1].strip():
            final_lines.append("")
        final_lines.append("# Antigravity Backups")
        final_lines.extend(added_entries)

    content = "\n".join(final_lines).rstrip() + "\n"
    return True, added_entries, content


def setup_gitignore(target_dir: Path, dry_run: bool = False) -> Tuple[bool, List[str]]:
    """Ensure backup directories are ignored and .agents/ is NOT ignored in .gitignore."""
    modified, added_entries, content = compute_gitignore_update(target_dir)
    if modified and not dry_run and content is not None:
        gitignore_path = resolve_safe_path(target_dir, ".gitignore")
        atomic_write_text(gitignore_path, content)
    return modified, added_entries


def setup_docs_directory(target_dir: Path, dry_run: bool = False) -> bool:
    """Ensure the standard docs/ directory exists."""
    docs_dir = resolve_safe_path(target_dir, "docs")
    if not docs_dir.exists():
        if not dry_run:
            docs_dir.mkdir(parents=True, exist_ok=True)
        return True
    return False


def initialize_git_if_requested(target_dir: Path, git_init: bool = False, dry_run: bool = False) -> bool:
    """Initialize a git repository if requested and not already present."""
    if not git_init:
        return False

    git_dir = resolve_safe_path(target_dir, ".git")
    if not git_dir.exists():
        if not dry_run:
            run_command(["git", "init"], cwd=target_dir)
        return True
    return False
