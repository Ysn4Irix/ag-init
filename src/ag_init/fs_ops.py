"""Safe filesystem operations, backup snapshots, 3-way merge, and plan-and-apply engine."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

# Documented CLI exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFLICT = 2
EXIT_VALIDATION = 3

BACKUP_DIR_NAME = ".ag-init-backups"
EXTERNAL_BACKUP_DIR_NAME = ".ag-kit-backups"
BACKUP_MANIFEST_NAME = "manifest.json"

_SNAPSHOT_SEQ = itertools.count(1)
_GENERATED_SNAPSHOT_ID_RE = re.compile(r"^\d{8}T\d{6}\d{6}Z-\d+-\d{4,}$")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


class PathSafetyError(ValueError):
    """Raised when a path escapes the target root or traverses a symlink/junction."""


class MarkerValidationError(ValueError):
    """Raised when managed comment markers are malformed, duplicated, or unbalanced."""


class BackupError(RuntimeError):
    """Raised when creating, inspecting, or restoring a backup snapshot fails."""


class PlanApplyError(RuntimeError):
    """Raised when applying a ChangePlan fails (after attempting full rollback)."""


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return lowercase hex SHA-256 digest of UTF-8 encoded text."""
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    """Return lowercase hex SHA-256 digest of a file's exact bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or Windows directory junction/reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(str(path)):
                return True
        except OSError:
            pass
    return False


def normalize_rel_path(rel_path: str | Path) -> str:
    """Normalize and validate a relative POSIX path string without root traversal."""
    raw = str(rel_path).replace("\\", "/")
    if "\x00" in raw:
        raise PathSafetyError(f"Unsafe path containing NUL byte: {raw!r}")
    if not raw or raw in (".", "./"):
        raise PathSafetyError(f"Empty or root relative path is not allowed: {raw!r}")
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        raise PathSafetyError(f"Absolute path is not allowed: {raw!r}")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts:
        raise PathSafetyError(f"Path resolves to root directory: {raw!r}")
    if any(p == ".." for p in parts):
        raise PathSafetyError(f"Path traversal ('..') is not allowed: {raw!r}")
    return "/".join(parts)


def resolve_safe_path(root: Path, rel_path: str | Path, *, allow_root: bool = False) -> Path:
    """Resolve rel_path strictly under root, rejecting traversal and symlinks/junctions."""
    root_resolved = root.resolve()
    if allow_root and str(rel_path).strip() in ("", "."):
        if root.exists() and is_link_or_junction(root):
            raise PathSafetyError(f"Target root is a symlink or junction: {root}")
        return root_resolved

    normalized = normalize_rel_path(rel_path)
    parts = normalized.split("/")

    # Check every existing ancestor component from root down to the leaf for links/junctions
    if root.exists() and is_link_or_junction(root):
        raise PathSafetyError(f"Target root is a symlink or junction: {root}")

    current = root
    for part in parts:
        current = current / part
        if is_link_or_junction(current):
            raise PathSafetyError(f"Refusing redirected path through symlink or junction: {normalized}")

    candidate = (root_resolved / Path(*parts)).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise PathSafetyError(f"Path escapes project root: {normalized}") from exc
    return candidate


def atomic_write_bytes(target_path: Path, data: bytes, *, mode: Optional[int] = None) -> None:
    """Write bytes to target_path atomically via a temporary file in the same directory."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".ag-init-tmp-",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        if os.name == "posix" and mode is not None:
            os.chmod(tmp_path, stat.S_IMODE(mode))
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_text(target_path: Path, text: str) -> None:
    """Write UTF-8 text atomically."""
    atomic_write_bytes(target_path, text.encode("utf-8"))


def classify_three_way(
    base_hash: Optional[str],
    current_bytes: Optional[bytes],
    incoming_bytes: Optional[bytes],
    *,
    strategy: str = "merge",
    is_managed: bool = False,
) -> Tuple[str, str]:
    """Classify a 3-way file update decision.

    Returns (action, reason) where action is one of:
      - noop: current already matches incoming (or both absent)
      - add: new file with no prior baseline
      - update: clean upstream update (current matches base_hash)
      - replace: explicit replace strategy on a managed path
      - remove: clean upstream removal (current matches base_hash)
      - preserve_local: local edits kept (incoming unchanged or upstream removed modified file)
      - preserve_deleted: intentional local deletion preserved
      - preserve_legacy: legacy file differs from incoming without baseline hash
      - conflict: both local and upstream changed since base_hash
    """
    current_hash = sha256_bytes(current_bytes) if current_bytes is not None else None
    incoming_hash = sha256_bytes(incoming_bytes) if incoming_bytes is not None else None

    if incoming_bytes is None:
        if current_bytes is None:
            return "noop", "Already absent"
        if strategy == "replace" and is_managed:
            return "remove", "Explicit replace strategy removed managed file"
        if base_hash is not None and current_hash == base_hash:
            return "remove", "Clean upstream removal of unmodified managed file"
        if base_hash is None:
            return "preserve_legacy", "Local file has no baseline; preserved instead of deleting"
        return "preserve_local", "Local modifications preserved despite upstream removal"

    if current_bytes is None:
        if base_hash is not None:
            if strategy == "replace" and is_managed:
                return "replace", "Restored deleted managed file (--strategy replace)"
            return "preserve_deleted", "Intentional local deletion preserved"
        return "add", "New file"

    if current_hash == incoming_hash:
        return "noop", "Up to date"

    if strategy == "replace" and is_managed:
        return "replace", "Overwritten via --strategy replace (backup created)"

    if base_hash is None:
        return "preserve_legacy", "Differs from incoming with no recorded baseline; manual resolution required"

    if current_hash == base_hash:
        return "update", "Clean upstream update"

    if incoming_hash == base_hash:
        return "preserve_local", "Local edits preserved (upstream unchanged)"

    return "conflict", "Both local file and upstream changed since last installed version"


@dataclass
class BackupManifestEntry:
    rel_path: str
    existed: bool
    sha256: Optional[str] = None
    backup_file: Optional[str] = None
    mode: Optional[int] = None


@dataclass
class BackupSnapshot:
    id: str
    path: Path
    created_at: str
    reason: str
    entries: List[BackupManifestEntry] = field(default_factory=list)


@dataclass
class BackupSummary:
    id: str
    source: str  # "ag-init" | "external"
    location: str
    created_at: str
    reason: str
    file_count: int
    restorable: bool


@dataclass
class PlanEntry:
    rel_path: str
    action: str  # add|update|replace|remove|noop|preserve_local|preserve_deleted|preserve_legacy|conflict
    reason: str = ""
    owner: str = "ag-init"
    content: Optional[bytes] = None
    base_hash: Optional[str] = None
    is_managed: bool = True
    current_hash: Optional[str] = None
    file_mode: Optional[int] = None

    @property
    def is_mutation(self) -> bool:
        return self.action in ("add", "update", "replace", "remove")

    @property
    def is_conflict(self) -> bool:
        return self.action in ("conflict", "preserve_legacy")


@dataclass
class ChangePlan:
    root: Path
    reason: str
    entries: List[PlanEntry] = field(default_factory=list)
    unknown_items: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def mutations(self) -> List[PlanEntry]:
        return [e for e in self.entries if e.is_mutation]

    def conflicts(self) -> List[PlanEntry]:
        return [e for e in self.entries if e.is_conflict]

    def preserved(self) -> List[PlanEntry]:
        return [e for e in self.entries if e.action in ("preserve_local", "preserve_deleted")]

    def has_conflicts(self) -> bool:
        return bool(self.conflicts())

    def to_summary_dict(self) -> dict:
        return {
            "reason": self.reason,
            "add": [e.rel_path for e in self.entries if e.action == "add"],
            "update": [e.rel_path for e in self.entries if e.action == "update"],
            "replace": [e.rel_path for e in self.entries if e.action == "replace"],
            "remove": [e.rel_path for e in self.entries if e.action == "remove"],
            "preserve_local": [e.rel_path for e in self.entries if e.action == "preserve_local"],
            "preserve_deleted": [e.rel_path for e in self.entries if e.action == "preserve_deleted"],
            "preserve_legacy": [e.rel_path for e in self.entries if e.action == "preserve_legacy"],
            "conflicts": [
                {"path": e.rel_path, "action": e.action, "reason": e.reason}
                for e in self.conflicts()
            ],
            "noop_count": sum(1 for e in self.entries if e.action == "noop"),
            "unknown": list(self.unknown_items),
            "warnings": list(self.warnings),
        }


@dataclass
class ApplyReport:
    plan: ChangePlan
    dry_run: bool
    applied: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    backup_id: Optional[str] = None
    backup_path: Optional[Path] = None
    rolled_back: bool = False
    rollback_failures: List[Dict[str, str]] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def has_conflicts(self) -> bool:
        return self.plan.has_conflicts()

    @property
    def exit_code(self) -> int:
        if self.error:
            return EXIT_ERROR
        if self.has_conflicts:
            return EXIT_CONFLICT
        return EXIT_OK


def _unique_snapshot_id(backups_root: Path) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    pid = os.getpid()
    while True:
        seq = next(_SNAPSHOT_SEQ)
        candidate = f"{timestamp}-{pid}-{seq:04d}"
        if not (backups_root / candidate).exists():
            return candidate


def _is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def _write_snapshot_manifest(
    snap_dir: Path,
    *,
    snap_id: str,
    created_at: str,
    reason: str,
    entries: List[BackupManifestEntry],
    status: str = "completed",
) -> None:
    manifest = {
        "schema_version": 1,
        "id": snap_id,
        "created_at": created_at,
        "reason": reason,
        "status": status,
        "entries": [
            {
                "rel_path": e.rel_path,
                "existed": e.existed,
                "sha256": e.sha256,
                "backup_file": e.backup_file,
                **({"mode": e.mode} if e.mode is not None else {}),
            }
            for e in entries
        ],
    }
    atomic_write_text(snap_dir / BACKUP_MANIFEST_NAME, json.dumps(manifest, indent=2) + "\n")


def create_backup_snapshot(
    root: Path,
    rel_paths: Iterable[str],
    reason: str,
    *,
    status: str = "completed",
) -> BackupSnapshot:
    """Create a unique backup snapshot preserving existing file bytes and recording new files."""
    backups_root = resolve_safe_path(root, BACKUP_DIR_NAME)
    backups_root.mkdir(parents=True, exist_ok=True)
    snap_id = _unique_snapshot_id(backups_root)
    snap_dir = backups_root / snap_id
    files_dir = snap_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=False)

    created_at = datetime.now(timezone.utc).isoformat()
    entries: List[BackupManifestEntry] = []
    seen: set[str] = set()

    for raw_rel in rel_paths:
        rel = normalize_rel_path(raw_rel)
        if rel in seen:
            continue
        seen.add(rel)
        target = resolve_safe_path(root, rel)
        if target.exists() and target.is_file():
            raw_bytes = target.read_bytes()
            digest = sha256_bytes(raw_bytes)
            dest = files_dir / Path(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw_bytes)
            raw_mode = stat.S_IMODE(target.stat().st_mode) if os.name == "posix" else None
            entries.append(
                BackupManifestEntry(
                    rel_path=rel,
                    existed=True,
                    sha256=digest,
                    backup_file=f"files/{rel}",
                    mode=raw_mode,
                )
            )
        else:
            entries.append(
                BackupManifestEntry(
                    rel_path=rel,
                    existed=False,
                    sha256=None,
                    backup_file=None,
                )
            )

    _write_snapshot_manifest(
        snap_dir,
        snap_id=snap_id,
        created_at=created_at,
        reason=reason,
        entries=entries,
        status=status,
    )
    return BackupSnapshot(id=snap_id, path=snap_dir, created_at=created_at, reason=reason, entries=entries)


def _mark_snapshot_status(snapshot: BackupSnapshot, status: str) -> None:
    _write_snapshot_manifest(
        snapshot.path,
        snap_id=snapshot.id,
        created_at=snapshot.created_at,
        reason=snapshot.reason,
        entries=snapshot.entries,
        status=status,
    )


def _parse_manifest_entries(
    data: object,
    *,
    backup_id: str,
    snap_dir: Optional[Path] = None,
) -> List[BackupManifestEntry]:
    """Validate a backup manifest object, cross-field consistency, and optional saved bytes."""
    if not isinstance(data, dict) or "entries" not in data or not isinstance(data["entries"], list):
        raise BackupError(
            f"Backup snapshot '{backup_id}' manifest must be a JSON object with an 'entries' list."
        )
    entries: List[BackupManifestEntry] = []
    for idx, item in enumerate(data["entries"]):
        if not isinstance(item, dict):
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} must be a JSON object."
            )
        rel_raw = item.get("rel_path")
        if not isinstance(rel_raw, str) or not rel_raw.strip():
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} is missing a valid string 'rel_path'."
            )
        try:
            rel_path = normalize_rel_path(rel_raw)
        except PathSafetyError as exc:
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} has unsafe 'rel_path' ({rel_raw!r}): {exc}"
            ) from exc
        existed = item.get("existed")
        if not isinstance(existed, bool):
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) must have a boolean 'existed' field."
            )
        sha = item.get("sha256")
        if sha is not None and not isinstance(sha, str):
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has non-string 'sha256'."
            )
        backup_file = item.get("backup_file")
        if backup_file is not None and not isinstance(backup_file, str):
            raise BackupError(
                f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has non-string 'backup_file'."
            )
        if not existed:
            if sha is not None or backup_file is not None:
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) contradicts existed=false "
                    "by specifying 'sha256' or 'backup_file'."
                )
            norm_backup_file = None
            norm_sha = None
        else:
            if not backup_file or not backup_file.strip():
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has existed=true without 'backup_file'."
                )
            try:
                norm_backup_file = normalize_rel_path(backup_file)
            except PathSafetyError as exc:
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has unsafe 'backup_file': {exc}"
                ) from exc
            if not norm_backup_file.startswith("files/"):
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) 'backup_file' must reside under 'files/'."
                )
            if not _is_sha256_hex(sha):
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has existed=true without a valid SHA-256 'sha256'."
                )
            norm_sha = sha.lower()
            if snap_dir is not None:
                try:
                    backup_path = resolve_safe_path(snap_dir, norm_backup_file)
                except PathSafetyError as exc:
                    raise BackupError(
                        f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has unsafe saved file path: {exc}"
                    ) from exc
                try:
                    if not backup_path.is_file():
                        raise BackupError(
                            f"Backup snapshot '{backup_id}' is missing saved file bytes for {rel_path}."
                        )
                    digest = sha256_file(backup_path)
                except OSError as exc:
                    raise BackupError(
                        f"Backup snapshot '{backup_id}' cannot read saved file for {rel_path}: {exc}"
                    ) from exc
                if digest != norm_sha:
                    raise BackupError(
                        f"Backup snapshot '{backup_id}' integrity check failed for {rel_path}."
                    )
        mode_val = item.get("mode")
        if mode_val is not None:
            if not isinstance(mode_val, int) or isinstance(mode_val, bool) or not (0 <= mode_val <= 0o7777):
                raise BackupError(
                    f"Backup snapshot '{backup_id}' entry #{idx} ({rel_path}) has invalid 'mode'."
                )
        entries.append(
            BackupManifestEntry(
                rel_path=rel_path,
                existed=existed,
                sha256=norm_sha,
                backup_file=norm_backup_file,
                mode=mode_val,
            )
        )
    return entries


def _load_snapshot(root: Path, backup_id: str) -> BackupSnapshot:
    if "/" in backup_id or "\\" in backup_id or ".." in backup_id or not backup_id.strip():
        raise BackupError(f"Invalid backup ID: {backup_id!r}")
    snap_dir = resolve_safe_path(root, f"{BACKUP_DIR_NAME}/{backup_id}")
    manifest_path = snap_dir / BACKUP_MANIFEST_NAME
    if not manifest_path.is_file():
        raise BackupError(f"Backup snapshot '{backup_id}' not found or has no manifest.")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"Backup snapshot '{backup_id}' has an invalid manifest: {exc}") from exc
    entries = _parse_manifest_entries(data, backup_id=backup_id, snap_dir=snap_dir)
    return BackupSnapshot(
        id=str(data.get("id", backup_id)),
        path=snap_dir,
        created_at=str(data.get("created_at", "")),
        reason=str(data.get("reason", "")),
        entries=entries,
    )


def load_backup_created_paths(
    root: Path,
    *,
    reasons: Optional[Iterable[str]] = None,
    warnings: Optional[List[str]] = None,
) -> set[str]:
    """Return normalized paths currently traceable to a completed creation without later removal/restore.

    Separates revocation parsing from ownership-granting validation:
    - Readable `restore:*` and `packages-remove:*` manifests always revoke prior claims on affected
      paths even if their saved payload bytes are missing or damaged.
    - Damaged or incomplete snapshots never grant creation claims.
    - If a manifest's structure/entries cannot be parsed at all, automatic recovery is suspended
      across the gap with a warning so older claims cannot silently survive an unreadable event.
    """
    allowed_reasons = set(reasons) if reasons is not None else None
    active_created: set[str] = set()
    backups_root = root / BACKUP_DIR_NAME
    if not backups_root.is_dir() or is_link_or_junction(backups_root):
        return active_created
    for child in sorted(backups_root.iterdir()):
        if is_link_or_junction(child) or not child.is_dir():
            continue
        manifest_path = child / BACKUP_MANIFEST_NAME
        if not manifest_path.is_file():
            if _GENERATED_SNAPSHOT_ID_RE.match(child.name):
                if warnings is not None:
                    warnings.append(
                        f"Suspended backup ownership recovery due to missing manifest in generated snapshot "
                        f"'{BACKUP_DIR_NAME}/{child.name}'."
                    )
                return set()
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            if warnings is not None:
                warnings.append(
                    f"Suspended backup ownership recovery due to unreadable manifest "
                    f"'{BACKUP_DIR_NAME}/{child.name}/{BACKUP_MANIFEST_NAME}': {exc}"
                )
            return set()
        try:
            entries = _parse_manifest_entries(data, backup_id=child.name, snap_dir=None)
        except BackupError as exc:
            if warnings is not None:
                warnings.append(
                    f"Suspended backup ownership recovery due to malformed manifest "
                    f"'{BACKUP_DIR_NAME}/{child.name}/{BACKUP_MANIFEST_NAME}': {exc}"
                )
            return set()
        status = data.get("status")
        if status in ("pending", "rolled_back", "failed"):
            continue
        reason = str(data.get("reason", ""))
        is_removal_op = reason.startswith("packages-remove:")
        is_restore_op = reason.startswith("restore:")
        is_allowed_create = allowed_reasons is None or reason in allowed_reasons

        # Always process revocation events before checking saved payload integrity.
        if is_restore_op or is_removal_op:
            for entry in entries:
                if is_restore_op or entry.existed is True:
                    active_created.discard(entry.rel_path)

        # Verify saved payload integrity before granting claims (and warn on damaged snapshots).
        if is_allowed_create and any(e.existed is False for e in entries):
            try:
                verified_entries = _parse_manifest_entries(data, backup_id=child.name, snap_dir=child)
            except BackupError as exc:
                if warnings is not None:
                    warnings.append(
                        f"Ignored damaged backup snapshot '{BACKUP_DIR_NAME}/{child.name}' for ownership claims: {exc}"
                    )
                continue
            for entry in verified_entries:
                if entry.existed is False:
                    active_created.add(entry.rel_path)
        elif (is_restore_op or is_removal_op) and warnings is not None:
            try:
                _parse_manifest_entries(data, backup_id=child.name, snap_dir=child)
            except BackupError as exc:
                warnings.append(
                    f"Revoked prior ownership from '{BACKUP_DIR_NAME}/{child.name}' despite damaged payload: {exc}"
                )
    return active_created


def list_backups(root: Path) -> List[BackupSummary]:
    """List ag-init backup snapshots and preserve/report external/legacy backups read-only."""
    summaries: List[BackupSummary] = []

    ag_init_backups = root / BACKUP_DIR_NAME
    if ag_init_backups.is_dir() and not is_link_or_junction(ag_init_backups):
        for child in sorted(ag_init_backups.iterdir(), reverse=True):
            if is_link_or_junction(child):
                continue
            if child.is_dir() and (child / BACKUP_MANIFEST_NAME).is_file():
                try:
                    snap = _load_snapshot(root, child.name)
                    summaries.append(
                        BackupSummary(
                            id=snap.id,
                            source="ag-init",
                            location=f"{BACKUP_DIR_NAME}/{child.name}",
                            created_at=snap.created_at,
                            reason=snap.reason,
                            file_count=len(snap.entries),
                            restorable=True,
                        )
                    )
                except BackupError:
                    summaries.append(
                        BackupSummary(
                            id=child.name,
                            source="external",
                            location=f"{BACKUP_DIR_NAME}/{child.name}",
                            created_at="",
                            reason="Unrecognized or damaged snapshot manifest",
                            file_count=0,
                            restorable=False,
                        )
                    )
            else:
                file_count = 1 if child.is_file() else sum(1 for p in child.rglob("*") if p.is_file())
                mtime = datetime.fromtimestamp(child.stat().st_mtime, timezone.utc).isoformat()
                summaries.append(
                    BackupSummary(
                        id=child.name,
                        source="external",
                        location=f"{BACKUP_DIR_NAME}/{child.name}",
                        created_at=mtime,
                        reason="Legacy/external backup preserved",
                        file_count=file_count,
                        restorable=False,
                    )
                )

    external_backups = root / EXTERNAL_BACKUP_DIR_NAME
    if external_backups.is_dir() and not is_link_or_junction(external_backups):
        for child in sorted(external_backups.iterdir(), reverse=True):
            if is_link_or_junction(child):
                continue
            file_count = 1 if child.is_file() else sum(1 for p in child.rglob("*") if p.is_file())
            mtime = datetime.fromtimestamp(child.stat().st_mtime, timezone.utc).isoformat()
            summaries.append(
                BackupSummary(
                    id=child.name,
                    source="external",
                    location=f"{EXTERNAL_BACKUP_DIR_NAME}/{child.name}",
                    created_at=mtime,
                    reason="External .ag-kit-backups entry preserved",
                    file_count=file_count,
                    restorable=False,
                )
            )

    return summaries


def build_restore_plan(root: Path, backup_id: str) -> ChangePlan:
    """Build a ChangePlan that restores a snapshot (removing files created by that operation)."""
    snap = _load_snapshot(root, backup_id)
    plan = ChangePlan(root=root, reason=f"restore:{backup_id}")

    for entry in snap.entries:
        target = resolve_safe_path(root, entry.rel_path)
        current_bytes = target.read_bytes() if target.is_file() else None
        if entry.existed:
            if not entry.backup_file:
                raise BackupError(f"Snapshot '{backup_id}' is missing backup_file for {entry.rel_path}")
            backup_path = resolve_safe_path(snap.path, entry.backup_file)
            if not backup_path.is_file():
                raise BackupError(f"Snapshot '{backup_id}' is missing file bytes for {entry.rel_path}")
            restored_bytes = backup_path.read_bytes()
            if entry.sha256 and sha256_bytes(restored_bytes) != entry.sha256:
                raise BackupError(f"Snapshot '{backup_id}' integrity check failed for {entry.rel_path}")
            if current_bytes is not None and sha256_bytes(current_bytes) == sha256_bytes(restored_bytes):
                mode_mismatch = False
                if os.name == "posix" and entry.mode is not None:
                    cur_mode = stat.S_IMODE(target.stat().st_mode)
                    mode_mismatch = bool(cur_mode & 0o100) != bool(entry.mode & 0o100)
                if mode_mismatch:
                    plan.entries.append(
                        PlanEntry(
                            rel_path=entry.rel_path,
                            action="update",
                            reason=f"Restore executable mode from {backup_id}",
                            content=restored_bytes,
                            file_mode=entry.mode,
                        )
                    )
                else:
                    plan.entries.append(
                        PlanEntry(rel_path=entry.rel_path, action="noop", reason="Matches snapshot bytes")
                    )
            elif current_bytes is None:
                plan.entries.append(
                    PlanEntry(
                        rel_path=entry.rel_path,
                        action="add",
                        reason=f"Restore deleted file from {backup_id}",
                        content=restored_bytes,
                        file_mode=entry.mode,
                    )
                )
            else:
                plan.entries.append(
                    PlanEntry(
                        rel_path=entry.rel_path,
                        action="update",
                        reason=f"Restore bytes from {backup_id}",
                        content=restored_bytes,
                        file_mode=entry.mode,
                    )
                )
        else:
            if current_bytes is not None:
                plan.entries.append(
                    PlanEntry(
                        rel_path=entry.rel_path,
                        action="remove",
                        reason=f"Remove file created after snapshot {backup_id}",
                    )
                )
            else:
                plan.entries.append(
                    PlanEntry(rel_path=entry.rel_path, action="noop", reason="Already absent")
                )

    return plan


def restore_backup(root: Path, backup_id: str, *, dry_run: bool = False) -> ApplyReport:
    """Restore a backup snapshot after preserving the current state in a new snapshot."""
    plan = build_restore_plan(root, backup_id)
    return apply_plan(plan, dry_run=dry_run)


def _prune_empty_dirs(start_dir: Path, stop_root: Path) -> None:
    """Remove empty parent directories created during an aborted plan."""
    current = start_dir
    stop_resolved = stop_root.resolve()
    while True:
        try:
            if current.resolve() == stop_resolved:
                return
            current.relative_to(stop_resolved)
        except ValueError:
            return
        if not current.exists() or not current.is_dir():
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def apply_plan(
    plan: ChangePlan,
    *,
    dry_run: bool = False,
    writer: Optional[Callable[[Path, bytes], None]] = None,
) -> ApplyReport:
    """Validate, back up, atomically apply, and roll back on partial failure."""
    write_fn = writer or atomic_write_bytes

    # 1. Validate every path in the plan and enforce at most one final mutation per normalized path.
    validated_entries: List[Tuple[PlanEntry, Path]] = []
    for entry in plan.entries:
        normalized = normalize_rel_path(entry.rel_path)
        entry.rel_path = normalized
        target = resolve_safe_path(plan.root, normalized)
        validated_entries.append((entry, target))

    deduped_mutations: List[Tuple[PlanEntry, Path]] = []
    seen_mutations: Dict[str, Tuple[PlanEntry, Path]] = {}
    collision_errors: List[str] = []
    for entry, target in validated_entries:
        if not entry.is_mutation:
            continue
        prev = seen_mutations.get(entry.rel_path)
        if prev is None:
            seen_mutations[entry.rel_path] = (entry, target)
            deduped_mutations.append((entry, target))
            continue
        prev_entry, _ = prev
        if prev_entry.action == "remove" and entry.action == "remove":
            continue
        if (
            prev_entry.action in ("add", "update", "replace")
            and entry.action in ("add", "update", "replace")
            and prev_entry.content is not None
            and entry.content is not None
            and sha256_bytes(prev_entry.content) == sha256_bytes(entry.content)
        ):
            continue
        collision_errors.append(
            (
                entry.rel_path,
                f"Conflicting mutations planned for '{entry.rel_path}' ({prev_entry.action} vs {entry.action})",
            )
        )

    if collision_errors:
        for rel_err, msg in collision_errors:
            plan.entries.append(PlanEntry(rel_path=rel_err, action="conflict", reason=msg))
        return ApplyReport(
            plan=plan,
            dry_run=dry_run,
            rolled_back=False,
            error=None,
        )

    mutations = deduped_mutations

    if dry_run:
        return ApplyReport(plan=plan, dry_run=True)

    # Zero mutations => zero backups, zero writes.
    if not mutations:
        return ApplyReport(plan=plan, dry_run=False)

    # 2. Capture snapshot of current state for every mutated path (recording existed=False for new files).
    snapshot = create_backup_snapshot(
        plan.root,
        [entry.rel_path for entry, _ in mutations],
        reason=plan.reason,
        status="pending",
    )
    backup_by_rel: Dict[str, BackupManifestEntry] = {e.rel_path: e for e in snapshot.entries}

    applied_entries: List[Tuple[PlanEntry, Path]] = []
    applied_paths: List[str] = []
    removed_paths: List[str] = []

    try:
        for entry, target in mutations:
            if entry.action in ("add", "update", "replace"):
                if entry.content is None:
                    raise PlanApplyError(f"Plan entry '{entry.rel_path}' missing content for {entry.action}")
                # Re-check parent chain right before writing
                resolve_safe_path(plan.root, entry.rel_path)
                if writer is None:
                    if entry.file_mode is not None:
                        atomic_write_bytes(target, entry.content, mode=entry.file_mode)
                    else:
                        atomic_write_bytes(target, entry.content)
                else:
                    write_fn(target, entry.content)
                applied_entries.append((entry, target))
                applied_paths.append(entry.rel_path)
            elif entry.action == "remove":
                resolve_safe_path(plan.root, entry.rel_path)
                if target.exists() and target.is_file():
                    target.unlink()
                    _prune_empty_dirs(target.parent, plan.root)
                applied_entries.append((entry, target))
                removed_paths.append(entry.rel_path)
        _mark_snapshot_status(snapshot, "completed")
    except Exception as exc:
        # 3. Roll back every mutation applied before failure, including newly created files.
        # Record per-path failures and verify original bytes / removal before claiming full recovery.
        rollback_failures: List[Dict[str, str]] = []
        for entry, target in reversed(applied_entries):
            meta = backup_by_rel.get(entry.rel_path)
            try:
                if meta is None or not meta.existed:
                    if target.exists() and target.is_file():
                        target.unlink()
                        _prune_empty_dirs(target.parent, plan.root)
                    if target.exists():
                        rollback_failures.append(
                            {"path": entry.rel_path, "reason": "Newly created file could not be removed"}
                        )
                else:
                    if not meta.backup_file:
                        rollback_failures.append(
                            {"path": entry.rel_path, "reason": "Missing backup_file reference in snapshot manifest"}
                        )
                        continue
                    backup_src = resolve_safe_path(snapshot.path, meta.backup_file)
                    if not backup_src.is_file():
                        rollback_failures.append(
                            {"path": entry.rel_path, "reason": f"Snapshot backup file missing: {meta.backup_file}"}
                        )
                        continue
                    original_bytes = backup_src.read_bytes()
                    if meta.mode is not None:
                        atomic_write_bytes(target, original_bytes, mode=meta.mode)
                    else:
                        atomic_write_bytes(target, original_bytes)
                    if not target.is_file() or sha256_bytes(target.read_bytes()) != sha256_bytes(original_bytes):
                        rollback_failures.append(
                            {"path": entry.rel_path, "reason": "Restored file bytes did not match snapshot"}
                        )
            except Exception as rb_exc:
                rollback_failures.append({"path": entry.rel_path, "reason": str(rb_exc)})

        full_recovery = len(rollback_failures) == 0
        status_error: Optional[str] = None
        try:
            _mark_snapshot_status(snapshot, "rolled_back" if full_recovery else "failed")
        except Exception as status_exc:
            status_error = f"could not update snapshot status: {status_exc}"
        error_msg = str(exc)
        if rollback_failures:
            failed_list = ", ".join(f"{f['path']} ({f['reason']})" for f in rollback_failures)
            error_msg = f"{error_msg}; rollback incomplete for: {failed_list}"
        if status_error:
            error_msg = f"{error_msg}; {status_error}"
        return ApplyReport(
            plan=plan,
            dry_run=False,
            applied=[],
            removed=[],
            backup_id=snapshot.id,
            backup_path=snapshot.path,
            rolled_back=full_recovery,
            rollback_failures=rollback_failures,
            error=error_msg,
        )

    return ApplyReport(
        plan=plan,
        dry_run=False,
        applied=applied_paths,
        removed=removed_paths,
        backup_id=snapshot.id,
        backup_path=snapshot.path,
        rolled_back=False,
    )
