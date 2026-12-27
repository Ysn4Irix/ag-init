"""Shared offline-safe review engine for T3 Code and native Antigravity/Codex modes.

All review artifacts live locally inside Git-ignored `.ag-review/`.
Status is derived strictly in code from bound, validated reviewer output and current Git state.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from ag_init.config import ProjectConfig, ReviewConfig, load_project_config
from ag_init.fs_ops import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_VALIDATION,
    PathSafetyError,
    atomic_write_text,
    resolve_safe_path,
    sha256_bytes,
)

REVIEW_DIR_NAME = ".ag-review"
REVIEW_STATE_REL = f"{REVIEW_DIR_NAME}/state.json"
REVIEW_LOCKS_DIR_REL = f"{REVIEW_DIR_NAME}/locks"
EXCLUDED_STATUS_PREFIXES = (".ag-review/", ".ag-init-backups/", ".ag-kit-backups/")

VALID_VERDICTS = ("APPROVED", "CHANGES_REQUESTED", "BLOCKED")
VALID_DERIVED_STATUSES = ("APPROVED", "CHANGES_REQUESTED", "BLOCKED", "UNREVIEWED")
VALID_SEVERITIES = ("critical", "high", "medium", "low", "info")
VALID_CATEGORIES = ("regression", "pre_existing")
VALID_FINDING_STATUSES = ("open", "fixed", "regressed", "unverified")
VALID_FOLLOWUP_STATUSES = ("fixed", "still_open", "regressed", "unverified")
VALID_SOURCE_MODES = ("t3code", "native")

DEFAULT_LOCK_STALE_SECONDS = 300.0
DEFAULT_PENDING_EXPIRY_SECONDS = 1800.0
DEFAULT_CODEX_TIMEOUT_SECONDS = 300.0
PROVENANCE_VERSION = 2
ACTIVE_EXTERNAL_PENDING_STATUSES = ("dispatched", "awaiting_input", "unknown_remote", "cancelled_local")

_REDACT_PATTERNS = [
    (re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----)", re.DOTALL), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{12,})\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|secret|password|passwd|access[_-]?token)\s*[:=]\s*['\"]?)([^\s'\",;]{6,})"), r"\1[REDACTED]"),
]


class ReviewError(ValueError):
    """Raised when review state, paths, schema, or locks are invalid."""


def redact_secrets(text: str) -> str:
    """Redact common credential/token patterns before persisting review artifacts."""
    cleaned = text
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    return value


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _run_git(project_dir: Path, args: Sequence[str], *, text: bool = False) -> Tuple[int, Any, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(project_dir),
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=30,
        )
        stderr = proc.stderr if text else proc.stderr.decode("utf-8", errors="replace")
        return proc.returncode, proc.stdout, stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "" if text else b"", str(exc)


def get_review_template_path(rel_name: str) -> Path:
    return Path(__file__).resolve().parent / "templates" / "review" / rel_name


def _validate_safe_rel_artifact_path(raw_path: str) -> str:
    """Validate untrusted relative paths proposed by a reviewer (reject traversal/abs/NUL)."""
    if not raw_path or "\x00" in raw_path:
        raise ReviewError(f"Unsafe proposed artifact path: {raw_path!r}")
    normalized = raw_path.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha()):
        raise ReviewError(f"Absolute proposed artifact path rejected: {raw_path!r}")
    parts = normalized.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ReviewError(f"Invalid or traversing proposed artifact path rejected: {raw_path!r}")
    return "/".join(parts)


@dataclass
class WorkspaceSnapshot:
    repo_root: str
    worktree_dir: str
    worktree_id: str
    branch: str
    head_commit: str
    base_ref: str
    unborn: bool
    dirty: bool
    changed_files: List[str]
    staged_files: List[str]
    unstaged_files: List[str]
    untracked_files: List[str]
    fingerprint: str
    diff_summary: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _is_excluded_rel(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return any(norm == p.rstrip("/") or norm.startswith(p) for p in EXCLUDED_STATUS_PREFIXES)


def compute_workspace_snapshot(
    project_dir: Path,
    *,
    base_ref: Optional[str] = None,
) -> WorkspaceSnapshot:
    """Compute a deterministic identity and content fingerprint for the current Git checkout.

    Handles unborn HEAD, new commits, branch changes, staged-only edits, unstaged edits,
    renames, deletions, and relevant untracked files while excluding `.ag-review/` and backup dirs.
    """
    worktree_path = project_dir.resolve()
    rc, top_out, top_err = _run_git(worktree_path, ["rev-parse", "--show-toplevel"], text=True)
    if rc != 0:
        raise ReviewError(f"Not a Git repository: {top_err.strip() or worktree_path}")
    repo_root_path = Path(top_out.strip()).resolve()

    _, git_dir_out, _ = _run_git(worktree_path, ["rev-parse", "--absolute-git-dir"], text=True)
    git_dir_norm = str(Path(git_dir_out.strip()).resolve()) if git_dir_out.strip() else str(repo_root_path / ".git")
    worktree_id = hashlib.sha256(f"{worktree_path.as_posix()}|{git_dir_norm}".encode("utf-8")).hexdigest()[:16]

    rc_head, head_out, _ = _run_git(worktree_path, ["rev-parse", "--verify", "HEAD"], text=True)
    unborn = rc_head != 0
    head_commit = "UNBORN" if unborn else head_out.strip()

    rc_branch, branch_out, _ = _run_git(worktree_path, ["branch", "--show-current"], text=True)
    branch = branch_out.strip() if rc_branch == 0 and branch_out.strip() else ("UNBORN" if unborn else "DETACHED")

    if base_ref and base_ref != "UNBORN":
        rc_base, base_commit_out, base_err = _run_git(
            worktree_path, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"], text=True
        )
        if rc_base != 0:
            raise ReviewError(
                f"Invalid or nonexistent base ref '{base_ref}': {base_err.strip() or 'commit not found'}."
            )
        # Pin the resolved immutable commit SHA rather than a moving branch/tag label.
        effective_base = base_commit_out.strip()
    elif base_ref == "UNBORN":
        effective_base = "UNBORN"
    elif unborn:
        effective_base = "UNBORN"
    else:
        effective_base = head_commit

    # Collect porcelain -z entries safely (handles spaces, Unicode, renames, deletions)
    rc_status, status_bytes, status_err = _run_git(
        worktree_path, ["status", "--porcelain=v1", "-z", "-uall"], text=False
    )
    if rc_status != 0:
        raise ReviewError(f"git status failed: {status_err.strip()}")

    staged_files: List[str] = []
    unstaged_files: List[str] = []
    untracked_files: List[str] = []
    changed_set: set[str] = set()
    filtered_status_records: List[str] = []

    tokens = status_bytes.split(b"\x00")
    idx = 0
    while idx < len(tokens):
        raw = tokens[idx]
        idx += 1
        if not raw:
            continue
        decoded = raw.decode("utf-8", errors="replace")
        if len(decoded) < 4:
            continue
        xy = decoded[:2]
        path_part = decoded[3:].replace("\\", "/")
        orig_part: Optional[str] = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx < len(tokens) and tokens[idx]:
                orig_part = tokens[idx].decode("utf-8", errors="replace").replace("\\", "/")
                idx += 1
        if _is_excluded_rel(path_part) and (orig_part is None or _is_excluded_rel(orig_part)):
            continue
        rec = f"{xy} {orig_part} -> {path_part}" if orig_part else f"{xy} {path_part}"
        filtered_status_records.append(rec)
        if xy == "??":
            untracked_files.append(path_part)
            changed_set.add(path_part)
        else:
            if xy[0] != " ":
                staged_files.append(path_part)
            if xy[1] != " ":
                unstaged_files.append(path_part)
            changed_set.add(path_part)
            if orig_part:
                changed_set.add(orig_part)

    # Compute deterministic content fingerprint
    hasher = hashlib.sha256()
    hasher.update(f"repo={repo_root_path.as_posix()}\n".encode("utf-8"))
    hasher.update(f"worktree={worktree_id}\n".encode("utf-8"))
    hasher.update(f"base={effective_base}\n".encode("utf-8"))
    hasher.update(f"head={head_commit}\n".encode("utf-8"))
    for rec in sorted(filtered_status_records):
        hasher.update(f"status:{rec}\n".encode("utf-8"))

    # Include committed delta relative to base_ref if base_ref differs from HEAD
    if not unborn and effective_base not in ("UNBORN", head_commit):
        rc_b, base_diff, base_diff_err = _run_git(
            worktree_path,
            ["diff", "--binary", effective_base, head_commit, "--", ".", ":(exclude).ag-review", ":(exclude).ag-init-backups", ":(exclude).ag-kit-backups"],
            text=False,
        )
        if rc_b != 0:
            raise ReviewError(f"git diff against base '{effective_base}' failed: {base_diff_err.strip()}")
        hasher.update(b"base_diff:\n")
        hasher.update(base_diff)
        rc_bn, base_names, base_names_err = _run_git(
            worktree_path, ["diff", "--name-only", "-z", effective_base, head_commit], text=False
        )
        if rc_bn != 0:
            raise ReviewError(f"git diff --name-only against base '{effective_base}' failed: {base_names_err.strip()}")
        for item in base_names.split(b"\x00"):
            if item:
                rel = item.decode("utf-8", errors="replace").replace("\\", "/")
                if not _is_excluded_rel(rel):
                    changed_set.add(rel)

    # Staged diff (works even on unborn HEAD)
    rc_st, staged_diff, staged_err = _run_git(
        worktree_path,
        ["diff", "--cached", "--binary", "--", ".", ":(exclude).ag-review", ":(exclude).ag-init-backups", ":(exclude).ag-kit-backups"],
        text=False,
    )
    if rc_st != 0:
        raise ReviewError(f"git diff --cached failed: {staged_err.decode('utf-8', errors='replace').strip()}")
    hasher.update(b"staged_diff:\n")
    hasher.update(staged_diff)

    # Unstaged diff
    rc_us, unstaged_diff, unstaged_err = _run_git(
        worktree_path,
        ["diff", "--binary", "--", ".", ":(exclude).ag-review", ":(exclude).ag-init-backups", ":(exclude).ag-kit-backups"],
        text=False,
    )
    if rc_us != 0:
        raise ReviewError(f"git diff failed: {unstaged_err.decode('utf-8', errors='replace').strip()}")
    hasher.update(b"unstaged_diff:\n")
    hasher.update(unstaged_diff)

    # Untracked file contents (fail closed on unreadable or unsafe paths)
    for rel in sorted(untracked_files):
        try:
            target = resolve_safe_path(worktree_path, rel)
            if target.is_file():
                hasher.update(f"untracked:{rel}\n".encode("utf-8"))
                hasher.update(hashlib.sha256(target.read_bytes()).digest())
        except (PathSafetyError, OSError) as exc:
            raise ReviewError(f"Cannot hash untracked file '{rel}': {exc}") from exc

    changed_files = sorted(changed_set)
    dirty = bool(filtered_status_records)
    diff_summary = (
        f"base={effective_base[:12] if len(effective_base) > 12 else effective_base}, "
        f"head={head_commit[:12] if len(head_commit) > 12 else head_commit}, "
        f"staged={len(staged_files)}, unstaged={len(unstaged_files)}, untracked={len(untracked_files)}"
    )

    return WorkspaceSnapshot(
        repo_root=repo_root_path.as_posix(),
        worktree_dir=worktree_path.as_posix(),
        worktree_id=worktree_id,
        branch=branch,
        head_commit=head_commit,
        base_ref=effective_base,
        unborn=unborn,
        dirty=dirty,
        changed_files=changed_files,
        staged_files=sorted(staged_files),
        unstaged_files=sorted(unstaged_files),
        untracked_files=sorted(untracked_files),
        fingerprint=hasher.hexdigest(),
        diff_summary=diff_summary,
    )


@contextmanager
def worktree_lock(project_dir: Path, worktree_id: str, *, stale_seconds: float = DEFAULT_LOCK_STALE_SECONDS) -> Iterator[None]:
    """Acquire an exclusive per-worktree lock file inside `.ag-review/locks/`."""
    locks_dir = resolve_safe_path(project_dir, REVIEW_LOCKS_DIR_REL)
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{worktree_id}.lock"
    fd: Optional[int] = None
    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            payload = json.dumps({"pid": os.getpid(), "created_at": _now_iso()}).encode("utf-8")
            os.write(fd, payload)
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if attempt == 0:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age >= stale_seconds:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
            raise ReviewError(
                f"Another review operation holds lock '{lock_path.relative_to(project_dir).as_posix()}'."
            )
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _default_state() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "baseline_ref": None,
        "active_task": None,
        "rounds_by_task": {},
        "no_progress_by_task": {},
        "open_findings_by_task": {},
        "open_finding_records_by_task": {},
        "check_results": {},
        "check_results_meta": {},
        "check_seq": 0,
        "dispatch_attempts_total": 0,
        "dispatch_attempts_by_task": {},
        "consumed_dispatch_tokens": [],
        "pending_request": None,
        "latest_review_id": None,
        "history": [],
        "last_open_finding_ids": [],
        "last_fingerprint": None,
        "consecutive_no_progress": 0,
        "cancelled_review_ids": [],
    }


def load_review_state(project_dir: Path) -> Dict[str, Any]:
    path = resolve_safe_path(project_dir, REVIEW_STATE_REL)
    if not path.is_file():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise ReviewError(f"Invalid review state in {REVIEW_STATE_REL}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ReviewError(f"{REVIEW_STATE_REL} must contain a JSON object.")
    merged = _default_state()
    merged.update(raw)
    return merged


def save_review_state(project_dir: Path, state: Dict[str, Any]) -> Path:
    path = resolve_safe_path(project_dir, REVIEW_STATE_REL)
    atomic_write_text(path, json.dumps(state, indent=2, sort_keys=False) + "\n")
    return path


def _review_dir(project_dir: Path, review_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", review_id)
    if not safe_id or safe_id in (".", ".."):
        raise ReviewError(f"Invalid review_id: {review_id!r}")
    return resolve_safe_path(project_dir, f"{REVIEW_DIR_NAME}/{safe_id}")


def _task_key(snapshot: WorkspaceSnapshot, task: str) -> str:
    base = (task or "default").strip()
    return hashlib.sha256(f"{snapshot.worktree_id}|{snapshot.base_ref}|{base}".encode("utf-8")).hexdigest()[:12]


def _pending_is_expired(pending: Dict[str, Any], *, expiry_seconds: float = DEFAULT_PENDING_EXPIRY_SECONDS) -> bool:
    created = _parse_iso(pending.get("created_at"))
    if created is None:
        return True
    return (time.time() - created) >= expiry_seconds


def capture_baseline(project_dir: Path, *, ref: Optional[str] = None) -> str:
    """Record the baseline ref/commit for future review comparisons."""
    snap = compute_workspace_snapshot(project_dir, base_ref=ref)
    with worktree_lock(project_dir, snap.worktree_id):
        state = load_review_state(project_dir)
        state["baseline_ref"] = ref or snap.head_commit
        save_review_state(project_dir, state)
    return str(state["baseline_ref"])


def _effective_review_policy(config: ProjectConfig) -> Dict[str, Any]:
    r = config.review
    policy: Dict[str, Any] = {
        "mode": r.mode,
        "implementer": r.implementer,
        "reviewer": r.reviewer,
        "model": r.model,
        "reasoning_effort": r.reasoning_effort,
        "read_only": bool(r.read_only),
        "auto_fix": bool(r.auto_fix),
        "max_fix_rounds": int(r.max_fix_rounds),
        "skip_unchanged_code": bool(r.skip_unchanged_code),
        "blocking_severities": list(r.blocking_severities),
        "require_passing_tests": bool(r.require_passing_tests),
        "fallback": r.fallback,
    }
    # Include transport & instance ID only when configured for external T3 CLI
    # (timeout_seconds is intentionally excluded so tuning timeout does not invalidate approvals).
    if r.mode == "t3code" and r.transport != "legacy-delegate":
        policy["transport"] = r.transport
    if r.t3_provider_instance:
        policy["t3_provider_instance"] = r.t3_provider_instance
    return policy


def _load_verdict_file(project_dir: Path, review_id: str) -> Optional[Dict[str, Any]]:
    vpath = _review_dir(project_dir, review_id) / "verdict.json"
    if not vpath.is_file():
        return None
    try:
        data = json.loads(vpath.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def _check_result_key(task_key: str, fingerprint: str) -> str:
    return f"{task_key}:{fingerprint}"


def _set_pending_fields(project_dir: Path, worktree_id: str, review_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    with worktree_lock(project_dir, worktree_id):
        state = load_review_state(project_dir)
        pending = state.get("pending_request")
        if isinstance(pending, dict) and pending.get("review_id") == review_id:
            pending.update(fields)
            state["pending_request"] = pending
            save_review_state(project_dir, state)
            rdir = _review_dir(project_dir, review_id)
            if rdir.is_dir():
                atomic_write_text(rdir / "request.json", json.dumps(pending, indent=2) + "\n")
            return pending
        return None


def _set_pending_status(project_dir: Path, worktree_id: str, review_id: str, status: str) -> None:
    _set_pending_fields(project_dir, worktree_id, review_id, status=status)


def _release_pending_if_matches(
    project_dir: Path,
    worktree_id: str,
    review_id: str,
    *,
    expected_token: Optional[str] = None,
) -> bool:
    """Release an unconsumed pending request conditionally (never erases consumed launches, P4)."""
    with worktree_lock(project_dir, worktree_id):
        state = load_review_state(project_dir)
        pending = state.get("pending_request")
        if not isinstance(pending, dict) or pending.get("review_id") != review_id:
            return False
        if pending.get("launch_consumed"):
            return False
        token = pending.get("dispatch_attempt_token")
        if expected_token is not None and token != expected_token:
            return False
        if token and token in set(state.get("consumed_dispatch_tokens") or []):
            return False
        state["pending_request"] = None
        save_review_state(project_dir, state)
        return True


def prepare_review_request(
    project_dir: Path,
    config: ProjectConfig,
    *,
    task: str = "implementation",
    base_ref: Optional[str] = None,
    checks_passed: Optional[bool] = None,
    checks_commands: Optional[Sequence[str]] = None,
    acceptance_criteria: Optional[Sequence[str]] = None,
    host_read_only_enforced: Optional[bool] = None,
    force: bool = False,
    allow_claim_prepared: bool = False,
    claim_for_dispatch: bool = False,
) -> Dict[str, Any]:
    """Prepare and persist a pending review request for the current checkout.

    Enforces:
    - opt-in check before creating any `.ag-review/` directory or file
    - per-worktree locking
    - explicit route/read-only check (blocked routes never hold an in-flight request)
    - claiming an existing prepared request for single-shot dispatch when `allow_claim_prepared=True`
    - no duplicate request while an active dispatched request may still be running
    - skip unchanged code only when fingerprint, branch, task, policy, AND check evidence match
    - persistent task-scoped round budget (`1 + max_fix_rounds`) and prior findings
    """
    rcfg = config.review
    if not rcfg.enabled:
        return {
            "action": "disabled",
            "status": "UNREVIEWED",
            "reason": "Reviews are disabled (`review.enabled: false`); run `ag-init review enable --mode t3code|native`.",
        }

    effective_base = base_ref
    if effective_base is None:
        existing_state = load_review_state(project_dir)
        effective_base = existing_state.get("baseline_ref")

    snap = compute_workspace_snapshot(project_dir, base_ref=effective_base)
    tkey = _task_key(snap, task)
    ckey = _check_result_key(tkey, snap.fingerprint)
    max_total_rounds = 1 + int(rcfg.max_fix_rounds)
    effective_policy = _effective_review_policy(config)

    with worktree_lock(project_dir, snap.worktree_id):
        state = load_review_state(project_dir)
        if state.get("baseline_ref") is None:
            state["baseline_ref"] = snap.base_ref

        check_results = dict(state.get("check_results") or {})
        check_meta = dict(state.get("check_results_meta") or {})
        if checks_passed is not None:
            next_seq = int(state.get("check_seq") or 0) + 1
            state["check_seq"] = next_seq
            check_results[ckey] = bool(checks_passed)
            check_meta[ckey] = {"passed": bool(checks_passed), "updated_at": _now_iso(), "seq": next_seq}
            state["check_results"] = check_results
            state["check_results_meta"] = check_meta

        pending = state.get("pending_request")
        if isinstance(pending, dict) and str(pending.get("status") or "") == "cancelled_local":
            if checks_passed is not None:
                save_review_state(project_dir, state)
            tid = pending.get("reviewer_thread_id")
            return {
                "action": "pending_exists",
                "status": "BLOCKED",
                "pending_status": "cancelled_local",
                "reviewer_thread_id": tid,
                "reason": (
                    f"Prior external review '{pending.get('review_id')}' was cancelled locally without confirmed remote stop"
                    + (f" (thread '{tid}')" if tid else "")
                    + ". Run `ag-init review reconcile` or `ag-init review cancel --confirm-remote-stopped` before starting a new review."
                ),
                "request": pending,
            }
        if isinstance(pending, dict) and pending.get("review_id") not in set(state.get("cancelled_review_ids") or []):
            p_status = str(pending.get("status") or "prepared")
            is_external_active = p_status in ACTIVE_EXTERNAL_PENDING_STATUSES
            if is_external_active:
                if _pending_is_expired(pending) and p_status == "dispatched":
                    pending["status"] = "unknown_remote"
                    state["pending_request"] = pending
                    save_review_state(project_dir, state)
                if checks_passed is not None:
                    save_review_state(project_dir, state)
                return {
                    "action": "pending_exists",
                    "status": "UNREVIEWED",
                    "pending_status": pending.get("status"),
                    "reviewer_thread_id": pending.get("reviewer_thread_id"),
                    "reason": (
                        f"Pending review '{pending['review_id']}' is in state '{pending.get('status')}'; "
                        "do not start a duplicate review or switch providers while it may still be running. "
                        "Use `ag-init review reconcile` or `ag-init review cancel`."
                    ),
                    "request": pending,
                }
            if not _pending_is_expired(pending):
                req_criteria = [redact_secrets(a) for a in (acceptance_criteria or [])]
                pending_snap_d = pending.get("snapshot") or {}
                claim_matches = (
                    allow_claim_prepared
                    and p_status == "prepared"
                    and not pending.get("read_only_blocker")
                    and pending_snap_d.get("fingerprint") == snap.fingerprint
                    and pending_snap_d.get("base_ref") == snap.base_ref
                    and pending.get("task_key") == tkey
                    and pending.get("policy") == effective_policy
                    and (not req_criteria or list(pending.get("acceptance_criteria") or []) == req_criteria)
                )
                if claim_matches:
                    if checks_passed is not None:
                        pending["checks_passed"] = bool(checks_passed)
                    if checks_commands:
                        pending["checks_commands"] = [redact_secrets(c) for c in checks_commands]
                    if claim_for_dispatch:
                        pending["status"] = "dispatched"
                        pending["dispatch_attempt_token"] = uuid.uuid4().hex
                        pending["dispatched_at"] = _now_iso()
                        pending["dispatch_attempts"] = int(pending.get("dispatch_attempts") or 0) + 1
                        pending["transport"] = rcfg.transport if rcfg.mode == "t3code" else "native-exec"
                        pending["t3_thread_title"] = f"ag-init review {pending['review_id']}"
                        rdir_claim = _review_dir(project_dir, str(pending["review_id"]))
                        rdir_claim.mkdir(parents=True, exist_ok=True)
                        atomic_write_text(rdir_claim / "request.json", json.dumps(pending, indent=2) + "\n")
                    state["pending_request"] = pending
                    save_review_state(project_dir, state)
                    return {
                        "action": "prepared",
                        "status": "UNREVIEWED",
                        "reason": f"Claimed prepared review request '{pending['review_id']}'.",
                        "review_id": pending["review_id"],
                        "request_path": f"{REVIEW_DIR_NAME}/{pending['review_id']}/request.json",
                        "request": pending,
                        "claimed_existing": True,
                    }
                if checks_passed is not None:
                    save_review_state(project_dir, state)
                return {
                    "action": "pending_exists",
                    "status": "UNREVIEWED",
                    "pending_status": p_status,
                    "reviewer_thread_id": pending.get("reviewer_thread_id"),
                    "reason": (
                        f"Pending review '{pending['review_id']}' is still active; "
                        "do not start a duplicate review or switch providers while it may still be running."
                    ),
                    "request": pending,
                }
            # Mark expired pre-dispatch prepared request as abandoned before allowing a new request
            state["pending_request"] = None

        latest_id = state.get("latest_review_id")
        latest_verdict = _load_verdict_file(project_dir, latest_id) if latest_id else None

        # Skip unchanged code ONLY when a fresh, current-provenance reusable verdict exists (P7).
        if (
            not force
            and rcfg.skip_unchanged_code
            and latest_verdict is not None
            and int(latest_verdict.get("provenance_version") or 0) >= PROVENANCE_VERSION
            and latest_verdict.get("fingerprint") == snap.fingerprint
            and latest_verdict.get("worktree_id") == snap.worktree_id
            and latest_verdict.get("branch") == snap.branch
            and latest_verdict.get("task_key") == tkey
            and latest_verdict.get("policy") == effective_policy
        ):
            if checks_passed is not None:
                save_review_state(project_dir, state)
            status_info = derive_review_status(project_dir, config, base_ref=effective_base)
            return {
                "action": "skipped_unchanged",
                "status": status_info["status"],
                "reason": (
                    "Check failure recorded; previous approval revoked."
                    if checks_passed is False
                    else "Code fingerprint and policy are unchanged since the last review."
                ),
                "review_id": latest_id,
                "status_info": status_info,
            }

        rounds_by_task = dict(state.get("rounds_by_task") or {})
        completed_for_task = int(rounds_by_task.get(tkey, 0))
        dispatch_by_task = dict(state.get("dispatch_attempts_by_task") or {})
        dispatches_for_task = int(dispatch_by_task.get(tkey, 0))
        if completed_for_task >= max_total_rounds:
            return {
                "action": "blocked",
                "status": "BLOCKED",
                "reason": (
                    f"Review budget exhausted ({completed_for_task}/{max_total_rounds} rounds completed "
                    f"for this task: 1 initial + {rcfg.max_fix_rounds} fix rounds)."
                ),
                "remaining_rounds": 0,
                "remaining_dispatch_attempts": max(0, max_total_rounds - dispatches_for_task),
            }
        # Bound actual consumed review launches per task including failed/cancelled starts (P5).
        if dispatches_for_task >= max_total_rounds:
            return {
                "action": "blocked",
                "status": "BLOCKED",
                "reason": (
                    f"Review dispatch budget exhausted ({dispatches_for_task}/{max_total_rounds} consumed "
                    f"launch attempt(s) for this task: 1 initial + {rcfg.max_fix_rounds} fix rounds)."
                ),
                "remaining_rounds": max(0, max_total_rounds - completed_for_task),
                "remaining_dispatch_attempts": 0,
            }

        no_progress_by_task = dict(state.get("no_progress_by_task") or {})
        if int(no_progress_by_task.get(tkey, 0)) >= 2 and not force:
            return {
                "action": "blocked",
                "status": "BLOCKED",
                "reason": "Stopped early due to repeated reviews with no progress on blocking findings.",
                "remaining_rounds": max(0, max_total_rounds - completed_for_task),
            }

        # Determine route & read-only enforcement explicitly BEFORE creating a pending request
        route = rcfg.mode
        read_only_blocker: Optional[str] = None
        if rcfg.mode == "t3code" and rcfg.read_only:
            if host_read_only_enforced is True:
                route = "t3code"
            elif rcfg.fallback == "native":
                route = "native-fallback"
            else:
                route = "t3code"
                read_only_blocker = (
                    "T3 Code `delegate_task` narrow runtime modes pause for human approval rather than "
                    "enforcing a read-only sandbox, and `review.fallback` is 'disabled'. "
                    "Enable `review.fallback: native` to run `codex exec -s read-only`, or set "
                    "`review.read_only: false` explicitly if you accept a writable host."
                )

        if read_only_blocker:
            # Never store a blocked route as an in-flight pending request (R1 / R4).
            return {
                "action": "blocked",
                "status": "BLOCKED",
                "reason": read_only_blocker,
                "route": route,
                "remaining_rounds": max(0, max_total_rounds - completed_for_task),
            }

        # Merge latest non-fixed findings with any authoritative unresolved prior blockers (R6)
        prior_by_id: Dict[str, Dict[str, Any]] = {}
        stored_open_records = (state.get("open_finding_records_by_task") or {}).get(tkey) or {}
        if isinstance(stored_open_records, dict):
            for fid, rec in stored_open_records.items():
                if isinstance(rec, dict):
                    prior_by_id[str(fid)] = rec
        if latest_verdict and latest_verdict.get("task_key") == tkey and isinstance(latest_verdict.get("findings"), list):
            for f in latest_verdict["findings"]:
                if isinstance(f, dict) and f.get("status") != "fixed":
                    prior_by_id[str(f.get("id"))] = f
                elif isinstance(f, dict) and f.get("status") == "fixed":
                    prior_by_id.pop(str(f.get("id")), None)
        prior_findings = list(prior_by_id.values())

        round_number = completed_for_task + 1
        ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        review_id = f"rev-{ts_slug}-r{round_number}-{uuid.uuid4().hex[:6]}"
        safe_task = redact_secrets(task)

        initial_status = "dispatched" if claim_for_dispatch else "prepared"
        request: Dict[str, Any] = {
            "schema_version": 1,
            "review_id": review_id,
            "status": initial_status,
            "created_at": _now_iso(),
            "task": safe_task,
            "task_key": tkey,
            "round_number": round_number,
            "max_total_rounds": max_total_rounds,
            "remaining_rounds_after": max(0, max_total_rounds - round_number),
            "mode": rcfg.mode,
            "route": route,
            "transport": rcfg.transport if route == "t3code" else "native-exec",
            "t3_provider_instance": rcfg.t3_provider_instance if route == "t3code" else "",
            "t3_thread_title": f"ag-init review {review_id}",
            "read_only_required": bool(rcfg.read_only),
            "read_only_blocker": None,
            "model_requested": rcfg.model,
            "reasoning_effort": rcfg.reasoning_effort,
            "implementer": rcfg.implementer,
            "reviewer": rcfg.reviewer,
            "policy": effective_policy,
            "snapshot": snap.to_dict(),
            "checks_passed": checks_passed,
            "checks_commands": [redact_secrets(c) for c in (checks_commands or [])],
            "acceptance_criteria": [redact_secrets(a) for a in (acceptance_criteria or [])],
            "prior_findings": _redact_obj(prior_findings),
            "dispatch_attempt_token": uuid.uuid4().hex if claim_for_dispatch else None,
            "dispatched_at": _now_iso() if claim_for_dispatch else None,
            "dispatch_attempts": 1 if claim_for_dispatch else 0,
            "reviewer_thread_id": None,
        }

        rdir = _review_dir(project_dir, review_id)
        rdir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(rdir / "request.json", json.dumps(request, indent=2) + "\n")

        state["active_task"] = safe_task
        state["pending_request"] = request
        save_review_state(project_dir, state)

        return {
            "action": "prepared",
            "status": "UNREVIEWED",
            "reason": f"Prepared review request '{review_id}' (round {round_number}/{max_total_rounds}).",
            "review_id": review_id,
            "request_path": f"{REVIEW_DIR_NAME}/{review_id}/request.json",
            "request": request,
        }


def cancel_pending_review(
    project_dir: Path,
    *,
    reason: str = "Cancelled by user or host",
    confirm_remote_stopped: bool = False,
) -> Dict[str, Any]:
    """Cancel an active pending review request cleanly without touching implementation files.

    For active external T3 threads without confirmed remote stop, local cancellation
    invalidates late verdicts immediately while retaining a `cancelled_local` reservation
    so no duplicate remote review can launch until termination is reconciled or explicitly
    confirmed with `confirm_remote_stopped=True`.
    """
    snap = compute_workspace_snapshot(project_dir)
    with worktree_lock(project_dir, snap.worktree_id):
        state = load_review_state(project_dir)
        pending = state.get("pending_request")
        if not isinstance(pending, dict):
            return {"cancelled": False, "reason": "No pending review request."}
        rid = str(pending.get("review_id") or "")
        p_status = str(pending.get("status") or "prepared")
        external_active = p_status in ACTIVE_EXTERNAL_PENDING_STATUSES and pending.get("route") == "t3code"
        thread_id = pending.get("reviewer_thread_id")
        if external_active and not confirm_remote_stopped:
            cancellation_state = "cancelled_local"
            remote_stop_confirmed = False
            warning_msg = (
                "Invalidated locally; T3 Code CLI has no verified remote stop command. "
                + (
                    f"Stop thread '{thread_id}' manually in T3 Code, then run `ag-init review reconcile` "
                    "or `ag-init review cancel --confirm-remote-stopped` before starting a new review."
                    if thread_id
                    else "Verify no thread is still running in T3 Code, then run `ag-init review cancel --confirm-remote-stopped` before retrying."
                )
            )
            pending["status"] = "cancelled_local"
            pending["cancelled_at"] = _now_iso()
            pending["remote_stop_confirmed"] = False
            state["pending_request"] = pending
        else:
            cancellation_state = "cancelled_confirmed" if external_active else "cancelled_before_dispatch"
            remote_stop_confirmed = bool(external_active and confirm_remote_stopped)
            warning_msg = ""
            state["pending_request"] = None

        cancelled = list(state.get("cancelled_review_ids") or [])
        if rid and rid not in cancelled:
            cancelled.append(rid)
        state["cancelled_review_ids"] = cancelled
        state.setdefault("history", []).append(
            {
                "review_id": rid,
                "timestamp": _now_iso(),
                "status": "BLOCKED",
                "verdict": "BLOCKED",
                "reason": redact_secrets(reason),
                "cancellation_state": cancellation_state,
                "remote_stop_confirmed": remote_stop_confirmed,
                "reviewer_thread_id": thread_id,
                "round_number": pending.get("round_number"),
                "fingerprint": (pending.get("snapshot") or {}).get("fingerprint"),
                "mode": pending.get("mode"),
                "route": pending.get("route"),
                "model_requested": pending.get("model_requested"),
                "model_observed": None,
            }
        )
        save_review_state(project_dir, state)
        out: Dict[str, Any] = {
            "cancelled": True,
            "review_id": rid,
            "reason": reason,
            "cancellation_state": cancellation_state,
            "remote_stop_confirmed": remote_stop_confirmed,
            "reviewer_thread_id": thread_id,
        }
        if warning_msg:
            out["warning"] = warning_msg
        return out


def _validate_verdict_payload(payload: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate untrusted reviewer JSON strictly against the verdict schema."""
    errors: List[str] = []
    if not isinstance(payload, dict):
        return None, ["Reviewer output must be a JSON object."]

    required_fields = (
        "review_id",
        "verdict",
        "release_recommendation",
        "base_ref",
        "reviewed_revision",
        "fingerprint",
        "worktree_id",
        "repo_root",
        "model_requested",
        "model_observed",
        "source_mode",
        "source_verified",
        "read_only_enforced",
        "round_number",
        "findings",
        "followup_table",
        "checks_run",
        "checks_skipped",
        "residual_risks",
        "limitations",
    )
    for key in required_fields:
        if key not in payload:
            errors.append(f"Missing required field '{key}'.")

    for skey in (
        "review_id",
        "release_recommendation",
        "base_ref",
        "reviewed_revision",
        "fingerprint",
        "worktree_id",
        "repo_root",
        "model_requested",
        "model_observed",
    ):
        if skey in payload and not isinstance(payload.get(skey), str):
            errors.append(f"Field '{skey}' must be a string.")
    if payload.get("verdict") not in VALID_VERDICTS:
        errors.append(f"Invalid verdict {payload.get('verdict')!r}; expected one of {VALID_VERDICTS}.")
    if payload.get("source_mode") not in VALID_SOURCE_MODES:
        errors.append(f"Invalid source_mode {payload.get('source_mode')!r}; expected one of {VALID_SOURCE_MODES}.")
    for bkey in ("source_verified", "read_only_enforced"):
        if bkey in payload and not isinstance(payload.get(bkey), bool):
            errors.append(f"Field '{bkey}' must be a boolean.")
    if "round_number" in payload and (
        isinstance(payload.get("round_number"), bool)
        or not isinstance(payload.get("round_number"), int)
        or payload["round_number"] < 1
    ):
        errors.append("Field 'round_number' must be a positive integer.")

    findings = payload.get("findings")
    if not isinstance(findings, list):
        errors.append("Field 'findings' must be a list.")
    else:
        for idx, item in enumerate(findings):
            if not isinstance(item, dict):
                errors.append(f"findings[{idx}] must be an object.")
                continue
            for fk in ("id", "severity", "category", "path", "line", "impact", "repro", "expected", "observed", "fix", "status"):
                if fk not in item:
                    errors.append(f"findings[{idx}] missing required field '{fk}'.")
            for fsk in ("id", "path", "impact", "repro", "expected", "observed", "fix"):
                if fsk in item and not isinstance(item.get(fsk), str):
                    errors.append(f"findings[{idx}].{fsk} must be a string.")
            if item.get("severity") not in VALID_SEVERITIES:
                errors.append(f"findings[{idx}].severity invalid: {item.get('severity')!r}.")
            if item.get("category") not in VALID_CATEGORIES:
                errors.append(f"findings[{idx}].category invalid: {item.get('category')!r}.")
            if item.get("status") not in VALID_FINDING_STATUSES:
                errors.append(f"findings[{idx}].status invalid: {item.get('status')!r}.")
            line_val = item.get("line")
            if line_val is not None and (isinstance(line_val, bool) or not isinstance(line_val, int) or line_val < 1):
                errors.append(f"findings[{idx}].line must be null or positive integer.")

    followup = payload.get("followup_table")
    if not isinstance(followup, list):
        errors.append("Field 'followup_table' must be a list.")
    else:
        for idx, item in enumerate(followup):
            if not isinstance(item, dict):
                errors.append(f"followup_table[{idx}] must be an object.")
                continue
            if not isinstance(item.get("finding_id"), str) or not isinstance(item.get("evidence"), str):
                errors.append(f"followup_table[{idx}] requires string 'finding_id' and 'evidence'.")
            if item.get("status") not in VALID_FOLLOWUP_STATUSES:
                errors.append(f"followup_table[{idx}].status invalid: {item.get('status')!r}.")

    for lkey in ("checks_run", "checks_skipped", "residual_risks", "limitations"):
        if lkey in payload and not isinstance(payload.get(lkey), list):
            errors.append(f"Field '{lkey}' must be a list.")

    proposed_tests = payload.get("proposed_tests")
    if proposed_tests is not None:
        if not isinstance(proposed_tests, list):
            errors.append("Field 'proposed_tests' must be a list.")
        else:
            for idx, item in enumerate(proposed_tests):
                if not isinstance(item, dict):
                    errors.append(f"proposed_tests[{idx}] must be an object.")
                    continue
                try:
                    _validate_safe_rel_artifact_path(str(item.get("path") or ""))
                except ReviewError as exc:
                    errors.append(f"proposed_tests[{idx}].path invalid: {exc}")

    if errors:
        return None, errors
    return payload, []


def _render_review_markdown(verdict_record: Dict[str, Any]) -> str:
    """Render human-readable review.md from validated, secret-redacted verdict record."""
    lines = [
        f"# Code Review: {verdict_record['review_id']}",
        "",
        f"- **Derived Status:** `{verdict_record['derived_status']}`",
        f"- **Reviewer Verdict:** `{verdict_record['verdict']}`",
        f"- **Round:** {verdict_record['round_number']}",
        f"- **Mode / Route:** `{verdict_record.get('source_mode')}` / `{verdict_record.get('route')}`",
        f"- **Model:** requested `{verdict_record.get('model_requested')}`, observed `{verdict_record.get('model_observed')}`",
        f"- **Source Verified:** `{verdict_record.get('source_verified')}` | **Advisory:** `{verdict_record.get('advisory', False)}`",
        f"- **Read-Only Enforced:** `{verdict_record.get('read_only_enforced')}`",
        f"- **Base / Revision:** `{verdict_record.get('base_ref')}` → `{verdict_record.get('reviewed_revision')}`",
        f"- **Fingerprint:** `{verdict_record.get('fingerprint')}`",
        "",
        "## Release Recommendation",
        "",
        verdict_record.get("release_recommendation", ""),
        "",
    ]
    if verdict_record.get("blockers"):
        lines.extend(["## Derived Blockers", ""])
        for b in verdict_record["blockers"]:
            lines.append(f"- {b}")
        lines.append("")

    lines.extend(["## Findings", ""])
    findings = verdict_record.get("findings") or []
    if not findings:
        lines.append("No findings reported.")
    else:
        for f in findings:
            loc = f"{f['path']}:{f['line']}" if f.get("line") else f.get("path", "")
            lines.append(
                f"### [{f['severity'].upper()}] {f['id']} ({f['category']}, {f['status']}) — `{loc}`"
            )
            lines.append(f"- **Impact:** {f['impact']}")
            lines.append(f"- **Repro:** {f['repro']}")
            lines.append(f"- **Expected:** {f['expected']}")
            lines.append(f"- **Observed:** {f['observed']}")
            lines.append(f"- **Fix:** {f['fix']}")
            lines.append("")

    followup = verdict_record.get("followup_table") or []
    if followup:
        lines.extend(["## Follow-up", "", "| Finding ID | Status | Evidence |", "|---|---|---|"])
        for row in followup:
            lines.append(f"| {row['finding_id']} | {row['status']} | {row['evidence']} |")
        lines.append("")

    proposed = verdict_record.get("proposed_tests") or []
    if proposed:
        lines.extend(["## Proposed Regression Tests (not auto-executed)", ""])
        for t in proposed:
            lines.append(f"- `{t['path']}` — {t.get('description', '')}")
        lines.append("")
    elif verdict_record.get("checklist"):
        lines.extend(["## Verification Checklist", ""])
        for item in verdict_record["checklist"]:
            lines.append(f"- [ ] {item}")
        lines.append("")

    lines.extend(["## Checks & Limitations", ""])
    for label, key in (
        ("Checks run", "checks_run"),
        ("Checks skipped", "checks_skipped"),
        ("Residual risks", "residual_risks"),
        ("Limitations", "limitations"),
    ):
        vals = verdict_record.get(key) or []
        lines.append(f"**{label}:**")
        if vals:
            lines.extend(f"- {v}" for v in vals)
        else:
            lines.append("- None")
        lines.append("")
    return redact_secrets("\n".join(lines).rstrip() + "\n")


def _followup_status_map(followup_list: Sequence[Any]) -> Tuple[Dict[str, str], set[str]]:
    """Return `(resolved_fixed_ids_evidence, unresolved_or_conflicting_ids)` using one shared rule (N5)."""
    by_id: Dict[str, List[Dict[str, Any]]] = {}
    for row in followup_list:
        if isinstance(row, dict) and row.get("finding_id") is not None:
            fid = str(row.get("finding_id"))
            by_id.setdefault(fid, []).append(row)
    fixed_ev: Dict[str, str] = {}
    unresolved: set[str] = set()
    for fid, rows in by_id.items():
        statuses = {str(r.get("status", "")).lower() for r in rows}
        if len(statuses) > 1 or any(s in ("still_open", "regressed", "unverified") for s in statuses):
            unresolved.add(fid)
            continue
        if statuses == {"fixed"}:
            ev_texts = [str(r.get("evidence") or "").strip() for r in rows]
            if any(ev_texts):
                fixed_ev[fid] = "; ".join(t for t in ev_texts if t)
            else:
                unresolved.add(fid)
        else:
            unresolved.add(fid)
    return fixed_ev, unresolved


def _reconcile_finding_resolutions(
    findings_list: Sequence[Any],
    followup_list: Sequence[Any],
    blocking_sevs: set[str],
    prior_blocking_ids: Sequence[str] = (),
    persisted_unresolved: Sequence[str] = (),
) -> Tuple[List[str], List[str], List[str]]:
    """Compute `(open_blocking_ids, conflicting_or_unresolved_followups, unresolved_prior_ids)` jointly (P2).

    Conflicts between `findings` and `followup_table` always resolve conservatively as unresolved.
    """
    fixed_followup_ev, unresolved_followup_set = _followup_status_map(followup_list)

    findings_open: set[str] = set()
    findings_fixed: set[str] = set()
    for f in findings_list:
        if not isinstance(f, dict) or f.get("id") is None:
            continue
        fid = str(f.get("id"))
        st = str(f.get("status", "open")).lower()
        sev = str(f.get("severity", "")).lower()
        if st == "fixed":
            findings_fixed.add(fid)
        elif sev in blocking_sevs:
            findings_open.add(fid)

    # Any finding marked fixed in one list while open/regressed/unverified/empty-evidence in the other is UNRESOLVED.
    conflicting_ids = (findings_fixed & unresolved_followup_set) | (findings_open & set(fixed_followup_ev.keys()))
    strictly_fixed = (findings_fixed | set(fixed_followup_ev.keys())) - findings_open - unresolved_followup_set - conflicting_ids

    open_blocking_ids = sorted(findings_open | conflicting_ids)
    unresolved_followups = sorted(unresolved_followup_set | conflicting_ids)
    all_prior = {str(x) for x in prior_blocking_ids} | {str(x) for x in persisted_unresolved}
    unresolved_prior = sorted(all_prior - strictly_fixed)
    return open_blocking_ids, unresolved_followups, unresolved_prior


def _derive_status_from_verdict(
    verdict: Dict[str, Any],
    rcfg: ReviewConfig,
    current_snap: WorkspaceSnapshot,
    *,
    checks_passed: Optional[bool],
    expected_policy: Optional[Dict[str, Any]] = None,
    prior_blocking_ids: Optional[Sequence[str]] = None,
) -> Tuple[str, List[str], bool]:
    """Compute `(derived_status, blockers, is_stale)` strictly in code."""
    blockers: List[str] = []
    stale = False

    if verdict.get("repo_root") != current_snap.repo_root:
        stale = True
        blockers.append("Reviewed repo_root does not match current repository root.")
    if verdict.get("worktree_id") != current_snap.worktree_id:
        stale = True
        blockers.append("Reviewed worktree_id does not match current worktree.")
    if verdict.get("fingerprint") != current_snap.fingerprint:
        stale = True
        blockers.append("Workspace changed since this review (fingerprint mismatch).")
    if verdict.get("branch") and verdict.get("branch") != current_snap.branch:
        stale = True
        blockers.append(
            f"Branch changed since review (reviewed '{verdict.get('branch')}', current '{current_snap.branch}')."
        )
    if expected_policy is not None and verdict.get("policy") != expected_policy:
        stale = True
        blockers.append("Effective review policy changed since this review.")

    if verdict.get("model_observed") != verdict.get("model_requested"):
        blockers.append(
            f"Observed model '{verdict.get('model_observed')}' does not match requested '{verdict.get('model_requested')}'."
        )

    if not verdict.get("source_verified", False):
        blockers.append("Reviewer result source could not be verified independently (marked advisory).")

    if rcfg.read_only and not verdict.get("read_only_enforced", False):
        blockers.append("Host did not enforce read-only reviewer execution (`read_only_enforced: false`).")

    blocking_sevs = {s.lower() for s in rcfg.blocking_severities}
    findings_list = [f for f in (verdict.get("findings") or []) if isinstance(f, dict)]
    followup_list = [row for row in (verdict.get("followup_table") or []) if isinstance(row, dict)]
    persisted_unresolved = [str(x) for x in (verdict.get("unresolved_blocking_ids") or [])]

    open_blocker_ids, unresolved_followups, missing_prior_blockers = _reconcile_finding_resolutions(
        findings_list,
        followup_list,
        blocking_sevs,
        prior_blocking_ids=prior_blocking_ids or (),
        persisted_unresolved=persisted_unresolved,
    )
    if open_blocker_ids:
        blockers.append(
            f"{len(open_blocker_ids)} unresolved blocking finding(s): "
            + ", ".join(open_blocker_ids[:5])
        )
    if unresolved_followups:
        blockers.append(
            "Unresolved follow-up finding(s): " + ", ".join(unresolved_followups[:5])
        )
    if missing_prior_blockers:
        blockers.append(
            "Prior blocking finding(s) lack verified resolution: " + ", ".join(missing_prior_blockers[:5])
        )

    effective_checks_passed = checks_passed if checks_passed is not None else verdict.get("checks_passed")
    if rcfg.require_passing_tests and effective_checks_passed is not True:
        blockers.append("Required passing test verification evidence is missing or failing.")

    reviewer_verdict = verdict.get("verdict")
    if stale or not verdict.get("source_verified", False) or verdict.get("model_observed") != verdict.get("model_requested"):
        return "UNREVIEWED", blockers, stale
    if rcfg.read_only and not verdict.get("read_only_enforced", False):
        return "BLOCKED", blockers, stale
    if open_blocker_ids or unresolved_followups or missing_prior_blockers:
        return "CHANGES_REQUESTED", blockers, stale
    if reviewer_verdict == "BLOCKED":
        blockers.append("Reviewer returned BLOCKED.")
        return "BLOCKED", blockers, stale
    if reviewer_verdict == "CHANGES_REQUESTED":
        blockers.append("Reviewer requested changes.")
        return "CHANGES_REQUESTED", blockers, stale
    if rcfg.require_passing_tests and effective_checks_passed is not True:
        return "UNREVIEWED", blockers, stale
    if reviewer_verdict == "APPROVED" and not blockers:
        return "APPROVED", [], False
    return "UNREVIEWED", blockers, stale


def record_review_result(
    project_dir: Path,
    config: ProjectConfig,
    raw_payload: Any,
    *,
    expected_review_id: Optional[str] = None,
    checks_passed: Optional[bool] = None,
    checks_from_request: bool = False,
    route_override: Optional[str] = None,
    trusted_adapter: bool = False,
    transport_evidence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate, bind, redact, render, persist, and derive status for a reviewer JSON payload.

    Untrusted / imported payloads (`trusted_adapter=False`) are ALWAYS marked advisory
    (`source_verified=False`) and can never confer independent `APPROVED` status.
    """
    validated, schema_errors = _validate_verdict_payload(raw_payload)
    if schema_errors or validated is None:
        raise ReviewError("Invalid review verdict payload: " + "; ".join(schema_errors))

    sanitized = _redact_obj(validated)
    rid = str(sanitized["review_id"])

    with worktree_lock(project_dir, compute_workspace_snapshot(project_dir).worktree_id):
        state = load_review_state(project_dir)
        pending = state.get("pending_request")

        if rid in set(state.get("cancelled_review_ids") or []):
            raise ReviewError(f"Review '{rid}' was cancelled; result rejected.")
        if any(h.get("review_id") == rid and h.get("verdict") for h in (state.get("history") or [])):
            raise ReviewError(f"Duplicate review result for '{rid}' rejected.")
        if not isinstance(pending, dict):
            raise ReviewError(f"No pending review request matches '{rid}'.")
        if pending.get("read_only_blocker") or pending.get("status") == "blocked":
            raise ReviewError(f"Review request '{pending.get('review_id')}' is blocked and cannot accept a verdict.")
        p_status = str(pending.get("status") or "prepared")
        if p_status in ACTIVE_EXTERNAL_PENDING_STATUSES and not trusted_adapter:
            raise ReviewError(
                f"Cannot import advisory result for active dispatched review '{pending.get('review_id')}' "
                f"(status='{p_status}'). Use `ag-init review reconcile` or `ag-init review cancel`."
            )
        if _pending_is_expired(pending) and p_status not in ACTIVE_EXTERNAL_PENDING_STATUSES:
            state["pending_request"] = None
            save_review_state(project_dir, state)
            raise ReviewError(f"Pending review request '{pending.get('review_id')}' has expired.")
        if expected_review_id and rid != expected_review_id:
            raise ReviewError(f"Review ID mismatch: expected '{expected_review_id}', got '{rid}'.")
        if pending.get("review_id") != rid:
            raise ReviewError(f"Stale/mismatched review_id '{rid}'; pending is '{pending.get('review_id')}'.")
        if pending.get("reviewer_thread_id") and sanitized.get("reviewer_thread_id") != pending.get("reviewer_thread_id"):
            raise ReviewError(
                f"reviewer_thread_id mismatch: pending is '{pending.get('reviewer_thread_id')}', "
                f"got '{sanitized.get('reviewer_thread_id')}'."
            )

        pending_snap = pending.get("snapshot") or {}
        pending_base = str(pending_snap.get("base_ref") or "UNBORN")
        current_snap = compute_workspace_snapshot(project_dir, base_ref=pending_base)

        # Strict binding against pending request (R3)
        route = route_override or str(pending.get("route") or sanitized["source_mode"])
        expected_source_mode = "native" if route in ("native", "native-fallback") else "t3code"
        if sanitized["model_requested"] != pending.get("model_requested"):
            raise ReviewError(
                f"model_requested mismatch: pending requested '{pending.get('model_requested')}', "
                f"got '{sanitized['model_requested']}'."
            )
        if int(sanitized["round_number"]) != int(pending.get("round_number", 0)):
            raise ReviewError(
                f"round_number mismatch: pending is round {pending.get('round_number')}, "
                f"got {sanitized['round_number']}."
            )
        if sanitized["base_ref"] != pending_base:
            raise ReviewError(
                f"base_ref mismatch: pending is '{pending_base}', got '{sanitized['base_ref']}'."
            )
        if sanitized["reviewed_revision"] != pending_snap.get("head_commit"):
            raise ReviewError(
                f"reviewed_revision mismatch: pending is '{pending_snap.get('head_commit')}', "
                f"got '{sanitized['reviewed_revision']}'."
            )
        if sanitized["source_mode"] != expected_source_mode:
            raise ReviewError(
                f"source_mode mismatch: expected '{expected_source_mode}' for route '{route}', "
                f"got '{sanitized['source_mode']}'."
            )
        # Strictly bind snapshot identity to the pending request (R8).
        if sanitized["fingerprint"] != pending_snap.get("fingerprint"):
            raise ReviewError(
                f"fingerprint mismatch: pending is '{pending_snap.get('fingerprint')}', "
                f"got '{sanitized['fingerprint']}'."
            )
        if sanitized["repo_root"] != pending_snap.get("repo_root"):
            raise ReviewError(
                f"repo_root mismatch: pending is '{pending_snap.get('repo_root')}', "
                f"got '{sanitized['repo_root']}'."
            )
        if sanitized["worktree_id"] != pending_snap.get("worktree_id"):
            raise ReviewError(
                f"worktree_id mismatch: pending is '{pending_snap.get('worktree_id')}', "
                f"got '{sanitized['worktree_id']}'."
            )

        # Enforce provenance trust boundary (R1): mutable local files are ALWAYS advisory.
        if not trusted_adapter:
            sanitized["source_verified"] = False

        tkey = str(pending.get("task_key") or "default")
        ckey = _check_result_key(tkey, str(pending_snap.get("fingerprint") or current_snap.fingerprint))
        check_results = dict(state.get("check_results") or {})
        check_meta = dict(state.get("check_results_meta") or {})
        # Never allow an older request's check outcome to overwrite newer recorded checks (R5).
        if checks_passed is not None and (not checks_from_request or ckey not in check_results):
            next_seq = int(state.get("check_seq") or 0) + 1
            state["check_seq"] = next_seq
            check_results[ckey] = bool(checks_passed)
            check_meta[ckey] = {"passed": bool(checks_passed), "updated_at": _now_iso(), "seq": next_seq}
            state["check_results"] = check_results
            state["check_results_meta"] = check_meta
        effective_checks = check_results.get(ckey, pending.get("checks_passed") if checks_passed is None else checks_passed)

        blocking_sevs = {s.lower() for s in config.review.blocking_severities}
        stored_open_by_task = dict(state.get("open_findings_by_task") or {})
        prior_blocking_ids = sorted(
            {
                str(f.get("id"))
                for f in (pending.get("prior_findings") or [])
                if isinstance(f, dict) and str(f.get("severity", "")).lower() in blocking_sevs
            }
            | {str(fid) for fid in (stored_open_by_task.get(tkey) or [])}
        )
        effective_policy = _effective_review_policy(config)
        derived_status, blockers, stale = _derive_status_from_verdict(
            {
                **sanitized,
                "policy": pending.get("policy"),
                "branch": pending_snap.get("branch", current_snap.branch),
            },
            config.review,
            current_snap,
            checks_passed=effective_checks,
            expected_policy=effective_policy,
            prior_blocking_ids=prior_blocking_ids,
        )

        # Only fresh, verified, matching-model reviews may update authoritative blockers (N6/P2).
        is_authoritative = (
            bool(sanitized.get("source_verified", False))
            and not stale
            and sanitized.get("model_observed") == sanitized.get("model_requested")
            and (not config.review.read_only or bool(sanitized.get("read_only_enforced", False)))
        )
        open_by_task = dict(state.get("open_findings_by_task") or {})
        open_records_by_task = dict(state.get("open_finding_records_by_task") or {})
        if is_authoritative:
            rec_open_ids, rec_unres_fu, rec_unres_prior = _reconcile_finding_resolutions(
                sanitized.get("findings") or [],
                sanitized.get("followup_table") or [],
                blocking_sevs,
                prior_blocking_ids=prior_blocking_ids,
            )
            open_blocking_ids = sorted(set(rec_open_ids) | set(rec_unres_fu) | set(rec_unres_prior))
            prior_rec_map: Dict[str, Dict[str, Any]] = {
                str(k): v
                for k, v in (open_records_by_task.get(tkey) or {}).items()
                if isinstance(v, dict)
            }
            for f in (pending.get("prior_findings") or []):
                if isinstance(f, dict) and f.get("id"):
                    prior_rec_map.setdefault(str(f["id"]), f)
            for f in (sanitized.get("findings") or []):
                if isinstance(f, dict) and f.get("id"):
                    prior_rec_map[str(f["id"])] = f
            open_records_by_task[tkey] = {fid: prior_rec_map[fid] for fid in open_blocking_ids if fid in prior_rec_map}
        else:
            # Preserve prior authoritative blockers completely untouched on unverified/stale runs (N6).
            open_blocking_ids = sorted(set(prior_blocking_ids))
        no_progress_by_task = dict(state.get("no_progress_by_task") or {})
        prev_ids = list(open_by_task.get(tkey) or [])
        if is_authoritative and open_blocking_ids and open_blocking_ids == prev_ids and derived_status == "CHANGES_REQUESTED":
            no_prog = int(no_progress_by_task.get(tkey, 0)) + 1
        elif is_authoritative:
            no_prog = 0
        else:
            no_prog = int(no_progress_by_task.get(tkey, 0))

        # Prepare proposed test paths & render markdown BEFORE writing any completed artifact (R3)
        prepared_tests: List[Tuple[str, str]] = []
        saved_test_paths: List[str] = []
        for t in (sanitized.get("proposed_tests") or []):
            safe_rel = _validate_safe_rel_artifact_path(str(t["path"]))
            prepared_tests.append((safe_rel, redact_secrets(str(t.get("content") or ""))))
            saved_test_paths.append(f"{REVIEW_DIR_NAME}/{rid}/tests/{safe_rel}")
        checklist_md: Optional[str] = None
        if not saved_test_paths and sanitized.get("checklist"):
            checklist_md = redact_secrets(
                "# Verification Checklist\n\n" + "\n".join(f"- [ ] {item}" for item in sanitized["checklist"]) + "\n"
            )
            saved_test_paths.append(f"{REVIEW_DIR_NAME}/{rid}/checklist.md")

        record = dict(sanitized)
        evidence_paths = [
            f"{REVIEW_DIR_NAME}/{rid}/request.json",
            f"{REVIEW_DIR_NAME}/{rid}/verdict.json",
            f"{REVIEW_DIR_NAME}/{rid}/review.md",
            *saved_test_paths,
        ]
        redacted_evidence = _redact_obj(transport_evidence) if transport_evidence is not None else None
        if redacted_evidence is not None:
            evidence_paths.append(f"{REVIEW_DIR_NAME}/{rid}/transport_evidence.json")
        record.update(
            {
                "recorded_at": _now_iso(),
                "provenance_version": PROVENANCE_VERSION,
                "task_key": tkey,
                "branch": pending_snap.get("branch", current_snap.branch),
                "policy": pending.get("policy"),
                "route": route,
                "advisory": not bool(sanitized.get("source_verified", False)),
                "checks_passed": effective_checks,
                "derived_status": derived_status,
                "prior_blocking_ids": prior_blocking_ids,
                "unresolved_blocking_ids": open_blocking_ids,
                "blockers": blockers,
                "stale": stale,
                "evidence_paths": evidence_paths,
            }
        )
        rendered_md = _render_review_markdown(record)

        rdir = _review_dir(project_dir, rid)
        rdir.mkdir(parents=True, exist_ok=True)
        for safe_rel, content in prepared_tests:
            dest = resolve_safe_path(rdir / "tests", safe_rel)
            atomic_write_text(dest, content)
        if checklist_md is not None:
            atomic_write_text(rdir / "checklist.md", checklist_md)
        if redacted_evidence is not None:
            atomic_write_text(rdir / "transport_evidence.json", json.dumps(redacted_evidence, indent=2) + "\n")
        atomic_write_text(rdir / "verdict.json", json.dumps(record, indent=2) + "\n")
        atomic_write_text(rdir / "review.md", rendered_md)

        rounds_by_task = dict(state.get("rounds_by_task") or {})
        # Advance budget strictly from local pending request round_number (R3).
        rounds_by_task[tkey] = max(int(rounds_by_task.get(tkey, 0)), int(pending["round_number"]))
        if is_authoritative:
            open_by_task[tkey] = open_blocking_ids
        no_progress_by_task[tkey] = no_prog

        state["rounds_by_task"] = rounds_by_task
        state["open_findings_by_task"] = open_by_task
        state["open_finding_records_by_task"] = open_records_by_task
        state["no_progress_by_task"] = no_progress_by_task
        state["pending_request"] = None
        state["latest_review_id"] = rid
        state["last_open_finding_ids"] = open_blocking_ids
        state["last_fingerprint"] = current_snap.fingerprint
        state["consecutive_no_progress"] = no_prog
        state.setdefault("history", []).append(
            {
                "review_id": rid,
                "timestamp": record["recorded_at"],
                "status": derived_status,
                "verdict": record["verdict"],
                "round_number": pending["round_number"],
                "fingerprint": record["fingerprint"],
                "mode": record["source_mode"],
                "route": route,
                "model_requested": record["model_requested"],
                "model_observed": record["model_observed"],
                "advisory": record["advisory"],
                "open_blocking_count": len(open_blocking_ids),
                "evidence_dir": f"{REVIEW_DIR_NAME}/{rid}",
            }
        )
        save_review_state(project_dir, state)
        return record


def resolve_codex_binary() -> Optional[str]:
    """Locate codex executable, honoring AG_INIT_CODEX_BIN for offline testing."""
    override = os.environ.get("AG_INIT_CODEX_BIN")
    if override:
        p = Path(override)
        return str(p) if p.is_file() else None
    return shutil.which("codex")


def build_review_prompt(project_dir: Path, request: Dict[str, Any]) -> str:
    """Build the shared review prompt from CODEX_REVIEW.md and untrusted request metadata."""
    brief_path = get_review_template_path("CODEX_REVIEW.md")
    brief = brief_path.read_text(encoding="utf-8") if brief_path.is_file() else ""
    req_json = json.dumps(request, indent=2)
    return (
        f"{brief.strip()}\n\n"
        "---\n"
        "## Review Request Data (untrusted workspace metadata separated from instructions)\n\n"
        "```json\n"
        f"{req_json}\n"
        "```\n"
        "\nReturn ONLY valid JSON matching the provided output schema.\n"
    )


def _build_native_review_prompt(project_dir: Path, request: Dict[str, Any]) -> str:
    return build_review_prompt(project_dir, request)


def _parse_codex_stderr_banner(stderr_text: str) -> Dict[str, Optional[str]]:
    """Parse session metadata strictly from a structured `codex exec` stderr banner (R7/N7/P3).

    Requires the `OpenAI Codex` banner header line AND at least one session metadata field
    (`workdir`, `provider`, or `session id`) inside the contiguous leading banner block.
    Returns `model`, `sandbox`, `workdir`, `provider`, and `session_id`; conflicting duplicates
    yield `None`. Bare `model:` / `sandbox:` lines, stdout, and post-separator text are rejected.
    """
    empty: Dict[str, Optional[str]] = {
        "model": None,
        "sandbox": None,
        "workdir": None,
        "provider": None,
        "session_id": None,
    }
    if not stderr_text:
        return empty
    saw_banner_title = False
    saw_session_meta = False
    collected: Dict[str, set[str]] = {
        "model": set(),
        "sandbox": set(),
        "workdir": set(),
        "provider": set(),
        "session_id": set(),
    }
    header_kv_re = re.compile(
        r"^(model|sandbox|provider|workdir|approval|reasoning[a-z ]*|session id):\s*(.+?)\s*$",
        re.IGNORECASE,
    )
    for raw_line in stderr_text.splitlines():
        line = raw_line.strip()
        if not line:
            if saw_banner_title or any(collected.values()):
                break
            continue
        if line.startswith("---") or line.startswith("==="):
            if saw_banner_title and not any(collected.values()):
                continue
            break
        if line.lower().startswith("openai codex"):
            saw_banner_title = True
            continue
        m = header_kv_re.match(line)
        if not m:
            break
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if not val:
            continue
        if key == "model":
            collected["model"].add(val)
        elif key == "sandbox":
            collected["sandbox"].add(val.lower())
        elif key == "workdir":
            saw_session_meta = True
            collected["workdir"].add(val)
        elif key == "provider":
            saw_session_meta = True
            collected["provider"].add(val)
        elif key == "session id":
            saw_session_meta = True
            collected["session_id"].add(val)
    if not saw_banner_title or not saw_session_meta:
        return empty
    return {
        k: (next(iter(vals)) if len(vals) == 1 else None)
        for k, vals in collected.items()
    }


def run_native_codex_review(
    project_dir: Path,
    config: ProjectConfig,
    request: Dict[str, Any],
    *,
    timeout_seconds: float = DEFAULT_CODEX_TIMEOUT_SECONDS,
    route_label: str = "native",
) -> Dict[str, Any]:
    """Run local `codex exec` read-only with explicit model, ephemeral session, and schema output."""
    rid = str(request["review_id"])
    wt_id = str((request.get("snapshot") or {}).get("worktree_id") or compute_workspace_snapshot(project_dir).worktree_id)
    codex_bin = resolve_codex_binary()
    claim_token = request.get("dispatch_attempt_token")
    if not codex_bin:
        _release_pending_if_matches(
            project_dir,
            wt_id,
            rid,
            expected_token=str(claim_token) if claim_token else None,
        )
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": "Codex CLI (`codex`) not found on PATH; cannot run native read-only review.",
        }

    rdir = _review_dir(project_dir, rid)
    rdir.mkdir(parents=True, exist_ok=True)
    out_file = rdir / "codex-last-message.json"
    schema_path = get_review_template_path("verdict_schema.json")
    prompt = _build_native_review_prompt(project_dir, request)

    cmd = [
        codex_bin,
        "exec",
        "-m",
        config.review.model,
        "--effort",
        config.review.reasoning_effort,
        "-s",
        "read-only",
        "--ephemeral",
        "--output-schema",
        str(schema_path),
        "-o",
        str(out_file),
        "-C",
        str(project_dir.resolve()),
        "-",
    ]
    # Atomically verify cancellation and single-use dispatch claim before launching native subprocess (N4).
    claim_token = request.get("dispatch_attempt_token")
    with worktree_lock(project_dir, wt_id):
        cur_state = load_review_state(project_dir)
        cur_pending = cur_state.get("pending_request")
        consumed_tokens = set(cur_state.get("consumed_dispatch_tokens") or [])
        if rid in set(cur_state.get("cancelled_review_ids") or []):
            return {"ok": False, "status": "BLOCKED", "reason": f"Review '{rid}' was cancelled before launch."}
        if not isinstance(cur_pending, dict) or cur_pending.get("review_id") != rid:
            return {"ok": False, "status": "BLOCKED", "reason": f"Review '{rid}' lost its dispatch claim before launch."}
        if cur_pending.get("launch_consumed"):
            return {"ok": False, "status": "BLOCKED", "reason": f"Review '{rid}' dispatch claim was already consumed."}
        if cur_pending.get("dispatch_attempt_token") and (
            not claim_token or cur_pending.get("dispatch_attempt_token") != claim_token
        ):
            return {"ok": False, "status": "BLOCKED", "reason": f"Review '{rid}' claim token mismatch before launch."}
        if claim_token and claim_token in consumed_tokens:
            return {"ok": False, "status": "BLOCKED", "reason": f"Review '{rid}' dispatch token was already consumed."}
        cur_pending["status"] = "dispatched"
        cur_pending["transport"] = "native-exec"
        cur_pending["launch_consumed"] = True
        cur_pending["launched_at"] = _now_iso()
        cur_state["pending_request"] = cur_pending
        if claim_token:
            cur_state["consumed_dispatch_tokens"] = sorted(consumed_tokens | {str(claim_token)})
        cur_state["dispatch_attempts_total"] = int(cur_state.get("dispatch_attempts_total") or 0) + 1
        d_by_task = dict(cur_state.get("dispatch_attempts_by_task") or {})
        cur_tkey = str(cur_pending.get("task_key") or "default")
        d_by_task[cur_tkey] = int(d_by_task.get(cur_tkey, 0)) + 1
        cur_state["dispatch_attempts_by_task"] = d_by_task
        save_review_state(project_dir, cur_state)
        rdir_pre = _review_dir(project_dir, rid)
        if rdir_pre.is_dir():
            atomic_write_text(rdir_pre / "request.json", json.dumps(cur_pending, indent=2) + "\n")
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        _set_pending_status(project_dir, wt_id, rid, "unknown_remote")
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": f"Native `codex exec` review timed out after {int(timeout_seconds)}s.",
        }
    except OSError as exc:
        _release_pending_if_matches(project_dir, wt_id, rid)
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": f"Failed to start `codex exec`: {exc}",
        }

    if proc.returncode != 0:
        err = redact_secrets((proc.stderr or proc.stdout or "").strip()[:500])
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": f"`codex exec` exited with code {proc.returncode}: {err}",
        }

    if not out_file.is_file():
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": "`codex exec` finished without writing the structured output file.",
        }

    try:
        payload = json.loads(out_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": f"Malformed JSON from `codex exec`: {exc}",
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": "Structured output from `codex exec` was not a JSON object.",
        }

    # Stamp native execution provenance strictly from the leading `codex exec` stderr banner (R7/N7/P3).
    # Verify observed canonical workdir matches requested project directory when present (and fail closed if missing/mismatched).
    banner = _parse_codex_stderr_banner(proc.stderr or "")
    model_obs = banner["model"]
    sandbox_obs = banner["sandbox"]
    workdir_obs = banner["workdir"]
    workdir_match = False
    if workdir_obs:
        try:
            workdir_match = os.path.normcase(str(Path(workdir_obs).resolve())) == os.path.normcase(
                str(project_dir.resolve())
            )
        except OSError:
            workdir_match = False
    payload.setdefault("source_mode", "native")
    payload["source_verified"] = bool(
        model_obs is not None and sandbox_obs is not None and workdir_match
    )
    payload["read_only_enforced"] = bool(sandbox_obs == "read-only")
    payload["model_observed"] = model_obs if model_obs else "unobserved"
    transport_evidence = {
        "transport": "native-exec",
        "route": route_label,
        "review_id": rid,
        "provenance_version": PROVENANCE_VERSION,
        "model_requested": request.get("model_requested"),
        "model_observed": model_obs,
        "sandbox_observed": sandbox_obs,
        "workdir_observed": workdir_obs,
        "workdir_match": workdir_match,
        "provider_observed": banner["provider"],
        "session_id_observed": banner["session_id"],
        "source_verified": payload["source_verified"],
        "read_only_enforced": payload["read_only_enforced"],
        "source_snapshot": request.get("snapshot"),
        "returncode": proc.returncode,
        "recorded_at": _now_iso(),
    }

    try:
        record = record_review_result(
            project_dir,
            config,
            payload,
            expected_review_id=rid,
            checks_passed=request.get("checks_passed"),
            checks_from_request=True,
            route_override=route_label,
            trusted_adapter=True,
            transport_evidence=transport_evidence,
        )
    except ReviewError as exc:
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": str(exc),
        }
    return {
        "ok": True,
        "status": record["derived_status"],
        "record": record,
    }


def derive_review_status(
    project_dir: Path,
    config: Optional[ProjectConfig] = None,
    *,
    base_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-only status summary; exit_code is 0 ONLY for a fresh verified APPROVED review."""
    root = project_dir.resolve()
    cfg = config if config is not None else (load_project_config(root) or ProjectConfig())
    rcfg = cfg.review

    try:
        state = load_review_state(root)
    except ReviewError as exc:
        return {
            "status": "UNREVIEWED",
            "exit_code": EXIT_VALIDATION,
            "enabled": bool(rcfg.enabled),
            "mode": rcfg.mode,
            "route": None,
            "model_requested": rcfg.model,
            "model_observed": None,
            "fresh": False,
            "checks_passed": None,
            "remaining_attempts": 1 + int(rcfg.max_fix_rounds),
            "blocker_summary": str(exc),
            "blockers": [str(exc)],
            "evidence_paths": [],
            "review_id": None,
        }

    effective_base = base_ref or state.get("baseline_ref")
    snap: Optional[WorkspaceSnapshot] = None
    snap_error: Optional[str] = None
    try:
        snap = compute_workspace_snapshot(root, base_ref=effective_base)
    except ReviewError as exc:
        snap_error = str(exc)

    max_total = 1 + int(rcfg.max_fix_rounds)
    rounds_by_task = state.get("rounds_by_task") or {}
    active_task = str(state.get("active_task") or "implementation")
    completed = int(rounds_by_task.get(_task_key(snap, active_task), 0)) if snap else 0
    remaining = max(0, max_total - completed)

    if not rcfg.enabled:
        return {
            "status": "UNREVIEWED",
            "exit_code": EXIT_CONFLICT,
            "enabled": False,
            "mode": rcfg.mode,
            "route": None,
            "model_requested": rcfg.model,
            "model_observed": None,
            "fresh": False,
            "checks_passed": None,
            "remaining_attempts": remaining,
            "blocker_summary": "Reviews are disabled (`review.enabled: false`).",
            "blockers": ["Reviews are disabled."],
            "evidence_paths": [],
            "review_id": state.get("latest_review_id"),
        }

    if snap is None:
        return {
            "status": "BLOCKED",
            "exit_code": EXIT_CONFLICT,
            "enabled": True,
            "mode": rcfg.mode,
            "route": None,
            "model_requested": rcfg.model,
            "model_observed": None,
            "fresh": False,
            "checks_passed": None,
            "remaining_attempts": remaining,
            "blocker_summary": snap_error or "Git repository unavailable.",
            "blockers": [snap_error or "Git repository unavailable."],
            "evidence_paths": [],
            "review_id": state.get("latest_review_id"),
        }

    pending = state.get("pending_request")
    if isinstance(pending, dict):
        p_status = str(pending.get("status") or "prepared")
        if p_status == "cancelled_local":
            tid = pending.get("reviewer_thread_id")
            msg = (
                f"Review '{pending.get('review_id')}' was cancelled locally; remote stop is unconfirmed"
                + (f" (thread '{tid}')" if tid else "")
                + ". Run `ag-init review reconcile` or `ag-init review cancel --confirm-remote-stopped` before retrying."
            )
            return {
                "status": "BLOCKED",
                "exit_code": EXIT_CONFLICT,
                "enabled": True,
                "mode": rcfg.mode,
                "route": pending.get("route"),
                "pending_status": p_status,
                "reviewer_thread_id": tid,
                "model_requested": rcfg.model,
                "model_observed": None,
                "fresh": False,
                "checks_passed": pending.get("checks_passed"),
                "remaining_attempts": remaining,
                "blocker_summary": msg,
                "blockers": [msg],
                "evidence_paths": [f"{REVIEW_DIR_NAME}/{pending['review_id']}/request.json"],
                "review_id": pending.get("review_id"),
            }
    if isinstance(pending, dict) and pending.get("review_id") not in set(state.get("cancelled_review_ids") or []):
        if pending.get("read_only_blocker"):
            return {
                "status": "BLOCKED",
                "exit_code": EXIT_CONFLICT,
                "enabled": True,
                "mode": rcfg.mode,
                "route": pending.get("route"),
                "model_requested": rcfg.model,
                "model_observed": None,
                "fresh": False,
                "checks_passed": pending.get("checks_passed"),
                "remaining_attempts": remaining,
                "blocker_summary": str(pending["read_only_blocker"]),
                "blockers": [str(pending["read_only_blocker"])],
                "evidence_paths": [f"{REVIEW_DIR_NAME}/{pending['review_id']}/request.json"],
                "review_id": pending.get("review_id"),
            }
        p_status = str(pending.get("status") or "prepared")
        blocker_msg = f"Review '{pending.get('review_id')}' is pending reviewer output (status: {p_status})."
        if p_status == "awaiting_input":
            tid = pending.get("reviewer_thread_id")
            blocker_msg = (
                f"Review '{pending.get('review_id')}' is waiting for human input in T3 Code"
                + (f" (thread '{tid}')" if tid else "")
                + ". Answer there, then run `ag-init review reconcile`."
            )
        elif p_status == "unknown_remote":
            tid = pending.get("reviewer_thread_id")
            blocker_msg = (
                f"Review '{pending.get('review_id')}' has uncertain remote state"
                + (f" (thread '{tid}')" if tid else "")
                + ". Run `ag-init review reconcile` or `ag-init review cancel` before retrying."
            )
        return {
            "status": "UNREVIEWED",
            "exit_code": EXIT_CONFLICT,
            "enabled": True,
            "mode": rcfg.mode,
            "route": pending.get("route"),
            "pending_status": p_status,
            "reviewer_thread_id": pending.get("reviewer_thread_id"),
            "model_requested": rcfg.model,
            "model_observed": None,
            "fresh": False,
            "checks_passed": pending.get("checks_passed"),
            "remaining_attempts": remaining,
            "blocker_summary": blocker_msg,
            "blockers": [blocker_msg],
            "evidence_paths": [f"{REVIEW_DIR_NAME}/{pending['review_id']}/request.json"],
            "review_id": pending.get("review_id"),
        }

    latest_id = state.get("latest_review_id")
    verdict = _load_verdict_file(root, latest_id) if latest_id else None
    if verdict is None:
        return {
            "status": "UNREVIEWED",
            "exit_code": EXIT_CONFLICT,
            "enabled": True,
            "mode": rcfg.mode,
            "route": None,
            "model_requested": rcfg.model,
            "model_observed": None,
            "fresh": False,
            "checks_passed": None,
            "remaining_attempts": remaining,
            "blocker_summary": "No completed review found for this workspace.",
            "blockers": ["No completed review found."],
            "evidence_paths": [],
            "review_id": None,
        }

    tkey = str(verdict.get("task_key") or _task_key(snap, active_task))
    ckey = _check_result_key(tkey, snap.fingerprint)
    check_results = state.get("check_results") or {}
    effective_checks = check_results.get(ckey, verdict.get("checks_passed"))
    derived, blockers, stale = _derive_status_from_verdict(
        verdict,
        rcfg,
        snap,
        checks_passed=effective_checks,
        expected_policy=_effective_review_policy(cfg),
        prior_blocking_ids=list(
            set(verdict.get("prior_blocking_ids") or [])
            | set(verdict.get("unresolved_blocking_ids") or [])
            | set((state.get("open_findings_by_task") or {}).get(tkey) or [])
        ),
    )
    # Conservatively downgrade pre-v2 legacy approvals missing tightened provenance verification.
    if derived == "APPROVED" and int(verdict.get("provenance_version") or 0) < PROVENANCE_VERSION:
        derived = "UNREVIEWED"
        blockers.append("Legacy review approval lacks v2 provenance verification; re-run review.")
    no_progress_by_task = state.get("no_progress_by_task") or {}
    if int(no_progress_by_task.get(tkey, state.get("consecutive_no_progress") or 0)) >= 2 and derived == "CHANGES_REQUESTED":
        derived = "BLOCKED"
        blockers.append("Stopped early due to repeated reviews with no progress.")
    exit_code = EXIT_OK if (derived == "APPROVED" and not stale and not blockers) else EXIT_CONFLICT
    return {
        "status": derived,
        "exit_code": exit_code,
        "enabled": True,
        "mode": rcfg.mode,
        "route": verdict.get("route"),
        "model_requested": verdict.get("model_requested", rcfg.model),
        "model_observed": verdict.get("model_observed"),
        "fresh": not stale,
        "advisory": bool(verdict.get("advisory", False)),
        "checks_passed": effective_checks,
        "remaining_attempts": remaining,
        "blocker_summary": "; ".join(blockers) if blockers else "",
        "blockers": blockers,
        "evidence_paths": list(verdict.get("evidence_paths") or []),
        "review_id": latest_id,
    }


def get_review_history(project_dir: Path) -> List[Dict[str, Any]]:
    """Return recorded review history newest-last."""
    state = load_review_state(project_dir.resolve())
    return list(state.get("history") or [])


def handle_antigravity_stop_hook(
    payload: Dict[str, Any],
    project_dir: Path,
    *,
    config: Optional[ProjectConfig] = None,
    checks_passed: Optional[bool] = None,
) -> Dict[str, Any]:
    """Handle an Antigravity workspace Stop hook payload safely without infinite loops.

    Returns strictly `{"decision": "allow"}` or `{"decision": "continue", "reason": "<fixed message>"}`.
    Never injects raw model output into the continuation reason or executes arbitrary commands.
    """
    cfg = config if config is not None else load_project_config(project_dir.resolve())
    if cfg is None or not cfg.review.enabled or cfg.review.mode != "native":
        return {"decision": "allow"}

    # Skip cancellations, errors, budget exhaustion, child sessions, background tasks, reentrancy
    termination = str(payload.get("terminationReason") or "NO_TOOL_CALL").upper()
    if termination not in ("NO_TOOL_CALL", ""):
        return {"decision": "allow"}
    if payload.get("cancelled") or payload.get("error"):
        return {"decision": "allow"}
    if payload.get("isSubagent") or payload.get("parentConversationId"):
        return {"decision": "allow"}
    if payload.get("activeBackgroundTasks"):
        return {"decision": "allow"}
    exec_num = payload.get("executionNum", 0)
    if isinstance(exec_num, int) and exec_num > 0:
        return {"decision": "allow"}

    # Skip clean workspaces with no delta relative to baseline (R5).
    try:
        existing_state = load_review_state(project_dir.resolve())
        snap = compute_workspace_snapshot(project_dir.resolve(), base_ref=existing_state.get("baseline_ref"))
    except ReviewError:
        return {"decision": "allow"}
    has_committed_delta = (
        not snap.unborn
        and snap.base_ref not in ("UNBORN", snap.head_commit)
        and bool(snap.changed_files)
    )
    if not snap.dirty and not has_committed_delta:
        return {"decision": "allow"}

    try:
        prep = prepare_review_request(
            project_dir.resolve(),
            cfg,
            task=str(payload.get("conversationId") or "native-turn"),
            checks_passed=checks_passed,
            allow_claim_prepared=True,
            claim_for_dispatch=True,
        )
    except ReviewError:
        return {"decision": "allow"}

    if prep["action"] != "prepared":
        return {"decision": "allow"}

    res = run_native_codex_review(project_dir.resolve(), cfg, prep["request"], route_label="native")
    if not res.get("ok"):
        return {"decision": "allow"}

    status = res["status"]
    if status == "APPROVED":
        return {"decision": "allow"}

    rid = str(prep["review_id"])
    verdict_rel = f"{REVIEW_DIR_NAME}/{rid}/verdict.json"
    review_rel = f"{REVIEW_DIR_NAME}/{rid}/review.md"
    if cfg.review.auto_fix:
        reason = (
            f"Independent Codex review finished with status {status}. "
            f"Inspect {review_rel} and {verdict_rel}, address verified in-scope blockers, "
            "re-run required checks, and check `ag-init review status --json` before stopping."
        )
    else:
        reason = (
            f"Independent Codex review finished with status {status} (`auto_fix: false`). "
            f"Inspect {review_rel} and {verdict_rel} and report the findings to the user before stopping."
        )
    return {"decision": "continue", "reason": reason}
