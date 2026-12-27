"""T3 Code host CLI review adapter (`t3-cli` transport).

Dispatches an independent Codex reviewer thread through T3 Code's documented host CLI
(`t3 thread start|show|configure`), verifies host provenance independently of the model's
JSON body, enforces read-only preflight and clean-checkpoint scope (Milestone 1), and
persists bounded redacted evidence into `.ag-review/<review-id>/`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ag_init.config import ProjectConfig
from ag_init.fs_ops import atomic_write_text, resolve_safe_path
from ag_init.review import (
    REVIEW_DIR_NAME,
    ReviewError,
    _redact_obj,
    _release_pending_if_matches,
    _review_dir,
    _set_pending_fields,
    build_review_prompt,
    compute_workspace_snapshot,
    get_review_template_path,
    load_review_state,
    record_review_result,
    redact_secrets,
    save_review_state,
    worktree_lock,
)

MAX_CAPTURE_BYTES = 512 * 1024  # 512 KiB bound per subprocess stream
_PROBE_TIMEOUT_SECONDS = 10.0
_DEFAULT_POLL_INTERVAL_SECONDS = 1.0
_CMD_METACHARS = set('&|<>^%!"`\r\n\x00')
_CAP_CACHE: Dict[Tuple[str, int], "T3Capabilities"] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truncate_text(text: str, limit: int = MAX_CAPTURE_BYTES) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="replace") + "\n...[truncated]"


def resolve_t3_binary() -> Optional[str]:
    """Locate `t3` executable, honoring AG_INIT_T3_BIN for custom installs and offline tests."""
    override = os.environ.get("AG_INIT_T3_BIN")
    if override:
        p = Path(override)
        return str(p) if p.is_file() else None
    return shutil.which("t3")


def resolve_t3_base_dir() -> Optional[str]:
    """Optional T3 data directory from AG_INIT_T3_BASE_DIR (never persisted in repo config)."""
    val = os.environ.get("AG_INIT_T3_BASE_DIR", "").strip()
    return val or None


def is_cmd_shim(binary_path: str) -> bool:
    return Path(binary_path).suffix.lower() in (".cmd", ".bat")


def _validate_cli_arg(name: str, value: str, *, cmd_shim: bool) -> None:
    """Reject control characters and (for Windows .cmd/.bat shims) cmd.exe metacharacters."""
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ReviewError(f"Unsafe control character in T3 argument '{name}'.")
    if cmd_shim and any(ch in _CMD_METACHARS for ch in value):
        raise ReviewError(
            f"Unsafe shell metacharacter in T3 argument '{name}' when invoking a Windows .cmd/.bat shim."
        )


@dataclass
class T3Capabilities:
    binary_path: str
    version: str = "unknown"
    is_cmd_shim: bool = False
    has_provider: bool = False
    has_model: bool = False
    has_option: bool = False
    has_worktree: bool = False
    has_output_schema: bool = False
    has_wait: bool = False
    has_json: bool = False
    has_base_dir: bool = False
    has_title: bool = False
    has_local: bool = False
    has_read_only: bool = False
    has_show: bool = False
    has_configure: bool = False
    has_list: bool = False
    has_stop: bool = False
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _run_bounded(
    cmd: List[str],
    *,
    cwd: Optional[Path] = None,
    stdin_text: Optional[str] = None,
    timeout_seconds: float = 30.0,
) -> Tuple[int, str, str]:
    """Run a subprocess with shell=False, UTF-8 decoding, and bounded output capture."""
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=timeout_seconds,
    )
    return (
        proc.returncode,
        _truncate_text(proc.stdout or ""),
        _truncate_text(proc.stderr or ""),
    )


def _parse_help_flags(help_text: str) -> set[str]:
    return set(re.findall(r"(?<![A-Za-z0-9-])(--[a-z][a-z0-9-]*)", help_text))


def _parse_subcommands(help_text: str) -> set[str]:
    subs: set[str] = set()
    in_section = False
    for line in help_text.splitlines():
        stripped = line.strip()
        if stripped.upper() == "SUBCOMMANDS":
            in_section = True
            continue
        if in_section:
            if not stripped:
                continue
            if stripped.isupper() and len(stripped.split()) <= 3:
                break
            first = stripped.split()[0]
            if re.match(r"^[a-z][a-z0-9_-]*$", first):
                subs.add(first)
    return subs


def probe_t3_capabilities(t3_bin: Optional[str] = None, *, use_cache: bool = True) -> T3Capabilities:
    """Safely probe installed T3 CLI version and supported flags without launching any thread."""
    resolved = t3_bin or resolve_t3_binary()
    if not resolved:
        return T3Capabilities(binary_path="", errors=["T3 CLI (`t3`) not found on PATH or AG_INIT_T3_BIN."])

    p = Path(resolved)
    try:
        mtime_ns = p.stat().st_mtime_ns
    except OSError as exc:
        return T3Capabilities(binary_path=resolved, errors=[f"Cannot stat T3 executable: {exc}"])

    cache_key = (str(p.resolve()), mtime_ns)
    if use_cache and cache_key in _CAP_CACHE:
        return _CAP_CACHE[cache_key]

    caps = T3Capabilities(binary_path=resolved, is_cmd_shim=is_cmd_shim(resolved))
    try:
        rc, out, err = _run_bounded([resolved, "--version"], timeout_seconds=_PROBE_TIMEOUT_SECONDS)
        ver_text = (out or err).strip()
        if rc == 0 and ver_text:
            caps.version = ver_text.splitlines()[0].strip()[:64]
        else:
            caps.errors.append(f"`t3 --version` exited {rc}.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        caps.errors.append(f"`t3 --version` probe failed: {exc}")
        return caps

    try:
        rc_t, out_t, err_t = _run_bounded([resolved, "thread", "--help"], timeout_seconds=_PROBE_TIMEOUT_SECONDS)
        t_text = f"{out_t}\n{err_t}"
        if rc_t == 0:
            subs = _parse_subcommands(t_text)
            caps.has_show = "show" in subs
            caps.has_configure = "configure" in subs
            caps.has_list = "list" in subs
            caps.has_stop = bool(subs & {"stop", "cancel", "abort"})
        else:
            caps.errors.append(f"`t3 thread --help` exited {rc_t}.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        caps.errors.append(f"`t3 thread --help` probe failed: {exc}")

    try:
        rc_s, out_s, err_s = _run_bounded([resolved, "thread", "start", "--help"], timeout_seconds=_PROBE_TIMEOUT_SECONDS)
        s_text = f"{out_s}\n{err_s}"
        if rc_s == 0:
            flags = _parse_help_flags(s_text)
            caps.has_provider = "--provider" in flags
            caps.has_model = "--model" in flags
            caps.has_option = "--option" in flags
            caps.has_worktree = "--worktree" in flags
            caps.has_output_schema = "--output-schema" in flags
            caps.has_wait = "--wait" in flags
            caps.has_json = "--json" in flags
            caps.has_base_dir = "--base-dir" in flags
            caps.has_title = "--title" in flags
            caps.has_local = "--local" in flags
            caps.has_read_only = bool(flags & {"--read-only", "--sandbox"})
        else:
            caps.errors.append(f"`t3 thread start --help` exited {rc_s}.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        caps.errors.append(f"`t3 thread start --help` probe failed: {exc}")

    if use_cache:
        _CAP_CACHE[cache_key] = caps
    return caps


def preflight_t3_review(
    project_dir: Path,
    config: ProjectConfig,
    *,
    base_ref: Optional[str] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Validate prerequisites, read-only boundary, and Milestone 1 clean-checkpoint scope without mutating."""
    rcfg = config.review
    t3_bin = resolve_t3_binary()
    if not t3_bin:
        return {
            "ok": False,
            "route": "native-fallback" if rcfg.read_only and rcfg.fallback == "native" else "t3code",
            "status": "BLOCKED",
            "reason": "T3 Code CLI (`t3`) not found on PATH or AG_INIT_T3_BIN.",
            "capabilities": None,
        }

    caps = probe_t3_capabilities(t3_bin, use_cache=use_cache)
    if not rcfg.t3_provider_instance:
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": (
                "No T3 provider instance configured (`review.t3_provider_instance`). "
                "Pass `--provider-instance <id>` to `ag-init review enable --mode t3code --transport t3-cli`."
            ),
            "capabilities": caps.to_dict(),
        }

    missing_flags = [
        flag
        for flag, present in (
            ("--provider", caps.has_provider),
            ("--model", caps.has_model),
            ("--option", caps.has_option),
            ("--output-schema", caps.has_output_schema),
            ("--json", caps.has_json),
        )
        if not present
    ]
    if missing_flags:
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": f"Installed T3 CLI ({caps.version}) is missing required flag(s): {', '.join(missing_flags)}.",
            "capabilities": caps.to_dict(),
        }

    if not caps.has_show and not caps.has_wait:
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": f"Installed T3 CLI ({caps.version}) supports neither `thread show` nor `--wait`.",
            "capabilities": caps.to_dict(),
        }

    # Release blocker: default read_only=True requires an enforced host read-only mechanism.
    if rcfg.read_only and not caps.has_read_only:
        if rcfg.fallback == "native":
            return {
                "ok": True,
                "route": "native-fallback",
                "status": "UNREVIEWED",
                "reason": (
                    f"T3 CLI ({caps.version}) exposes no enforced read-only sandbox flag; "
                    "using explicitly enabled `review.fallback: native` (`codex exec -s read-only`)."
                ),
                "capabilities": caps.to_dict(),
            }
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": (
                f"T3 CLI ({caps.version}) exposes no enforced read-only sandbox flag and "
                "`review.fallback` is 'disabled'. Enable `review.fallback: native` to run "
                "`codex exec -s read-only`, or explicitly pass `--allow-writable` "
                "(`review.read_only: false`) if you accept isolated writable review."
            ),
            "capabilities": caps.to_dict(),
        }

    # Milestone 1 scope boundary: require a clean committed checkpoint (no silent dirty drop or auto-commit).
    snap = compute_workspace_snapshot(project_dir, base_ref=base_ref)
    if snap.unborn:
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": "Repository has an unborn HEAD; create an initial commit before T3 CLI review.",
            "capabilities": caps.to_dict(),
        }
    if snap.dirty:
        return {
            "ok": False,
            "route": "t3code",
            "status": "BLOCKED",
            "reason": (
                "Milestone 1 T3 CLI adapter requires a clean committed checkpoint so the isolated "
                "worktree matches your reviewed source exactly. Commit your changes first (or run "
                "native mode for dirty checkouts)."
            ),
            "capabilities": caps.to_dict(),
        }

    return {
        "ok": True,
        "route": "t3code",
        "status": "UNREVIEWED",
        "reason": "T3 CLI preflight passed.",
        "capabilities": caps.to_dict(),
    }


def _extract_json_obj(text: str) -> Optional[Dict[str, Any]]:
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        loaded = json.loads(stripped)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        return None


def _extract_thread_id(data: Optional[Dict[str, Any]], raw_stdout: str) -> Optional[str]:
    if isinstance(data, dict):
        for key in ("threadId", "thread_id", "id"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        thread_obj = data.get("thread")
        if isinstance(thread_obj, dict):
            for key in ("id", "threadId", "thread_id"):
                val = thread_obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    # Non-JSON plain ID line fallback (only single safe token)
    for line in (raw_stdout or "").splitlines():
        token = line.strip()
        if token and re.match(r"^[A-Za-z0-9._:-]{6,128}$", token):
            return token
    return None


def _extract_host_metadata(
    start_data: Optional[Dict[str, Any]],
    show_data: Optional[Dict[str, Any]],
    cfg_data: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Extract observed host provenance strictly from T3 host envelopes (never from model verdict body)."""
    sources = [d for d in (cfg_data, show_data, start_data) if isinstance(d, dict)]

    def _pick(keys: Tuple[str, ...]) -> Optional[Any]:
        for src in sources:
            for k in keys:
                val = src.get(k)
                if val is not None and val != "":
                    return val
            for nest_key in ("thread", "config", "providerConfig", "metadata"):
                nest = src.get(nest_key)
                if isinstance(nest, dict):
                    for k in keys:
                        val = nest.get(k)
                        if val is not None and val != "":
                            return val
        return None

    options = _pick(("options", "modelOptions"))
    effort = _pick(("reasoningEffort", "reasoning_effort", "effort"))
    if effort is None and isinstance(options, dict):
        effort = options.get("reasoningEffort") or options.get("reasoning_effort") or options.get("effort")

    sandbox_val = _pick(("sandbox", "sandboxMode", "sandbox_mode"))
    read_only_flag = _pick(("readOnlyEnforced", "read_only_enforced"))
    status_val = _pick(("status", "state", "runStatus", "run_status"))
    worktree_val = _pick(("worktree", "worktreePath", "worktree_path", "cwd"))
    provider_val = _pick(("provider", "providerInstance", "provider_instance", "providerId", "provider_id"))
    model_val = _pick(("model", "modelSlug", "model_slug"))
    output_val = _pick(("output", "structuredOutput", "structured_output"))
    if output_val is None and isinstance(show_data, dict):
        result_obj = show_data.get("result")
        if isinstance(result_obj, dict) and isinstance(result_obj.get("output"), dict):
            output_val = result_obj["output"]
    if output_val is None and isinstance(start_data, dict):
        result_obj = start_data.get("result")
        if isinstance(result_obj, dict) and isinstance(result_obj.get("output"), dict):
            output_val = result_obj["output"]

    if isinstance(read_only_flag, bool):
        ro_observed: Optional[bool] = read_only_flag
    elif isinstance(sandbox_val, str):
        ro_observed = sandbox_val.strip().lower() == "read-only"
    else:
        ro_observed = None

    return {
        "provider_observed": str(provider_val).strip() if provider_val is not None else None,
        "model_observed": str(model_val).strip() if model_val is not None else None,
        "reasoning_effort_observed": str(effort).strip() if effort is not None else None,
        "worktree_observed": str(worktree_val).strip() if worktree_val is not None else None,
        "status_observed": str(status_val).strip().lower() if status_val is not None else None,
        "read_only_observed": ro_observed,
        "sandbox_observed": str(sandbox_val).strip() if sandbox_val is not None else None,
        "output": output_val if isinstance(output_val, dict) else None,
    }


def _classify_terminal_status(status_text: Optional[str]) -> str:
    if not status_text:
        return "running"
    s = status_text.strip().lower()
    if s in ("completed", "complete", "done", "succeeded", "success", "finished", "idle"):
        return "completed"
    if s in ("awaiting_input", "waiting", "waiting_for_input", "needs_input", "input_required", "blocked_input"):
        return "awaiting_input"
    if s in ("failed", "error", "errored", "stopped_error"):
        return "failed"
    if s in ("cancelled", "canceled", "aborted"):
        return "cancelled"
    return "running"


def _query_thread(
    t3_bin: str,
    thread_id: str,
    *,
    cmd_shim: bool,
    base_dir: Optional[str],
    subcmd: str,
) -> Tuple[int, Optional[Dict[str, Any]], str, str]:
    _validate_cli_arg("thread_id", thread_id, cmd_shim=cmd_shim)
    args = [t3_bin, "thread", subcmd]
    if base_dir:
        _validate_cli_arg("base_dir", base_dir, cmd_shim=cmd_shim)
        args.extend(["--base-dir", base_dir])
    args.extend(["--json", thread_id])
    rc, out, err = _run_bounded(args, timeout_seconds=30.0)
    return rc, _extract_json_obj(out), out, err


def _finalize_t3_result(
    project_dir: Path,
    config: ProjectConfig,
    request: Dict[str, Any],
    *,
    thread_id: str,
    caps: T3Capabilities,
    start_data: Optional[Dict[str, Any]],
    show_data: Optional[Dict[str, Any]],
    cfg_data: Optional[Dict[str, Any]],
    raw_output_text: str,
    raw_returncode: int,
    poll_mode: str,
) -> Dict[str, Any]:
    rid = str(request["review_id"])
    wt_id = str((request.get("snapshot") or {}).get("worktree_id") or "")
    rdir = _review_dir(project_dir, rid)
    rdir.mkdir(parents=True, exist_ok=True)

    meta = _extract_host_metadata(start_data, show_data, cfg_data)
    payload = meta["output"]
    raw_record_obj = {
        "thread_id": thread_id,
        "returncode": raw_returncode,
        "poll_mode": poll_mode,
        "host_metadata": {k: v for k, v in meta.items() if k != "output"},
        "output": payload,
        "raw_stdout_excerpt": _truncate_text(raw_output_text, 16 * 1024),
    }
    atomic_write_text(rdir / "raw-result.json", json.dumps(_redact_obj(raw_record_obj), indent=2) + "\n")

    if not isinstance(payload, dict):
        _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote", reviewer_thread_id=thread_id)
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reviewer_thread_id": thread_id,
            "reason": "T3 CLI completed without structured JSON `output` matching verdict_schema.json.",
        }

    # Verify source checkout was NOT mutated during the review.
    src_snap_before = request.get("snapshot") or {}
    try:
        src_snap_after = compute_workspace_snapshot(project_dir, base_ref=src_snap_before.get("base_ref"))
    except ReviewError as exc:
        return {
            "ok": False,
            "status": "BLOCKED",
            "reviewer_thread_id": thread_id,
            "reason": f"Cannot verify source checkout after T3 review: {exc}",
        }

    source_unchanged = (
        src_snap_after.head_commit == src_snap_before.get("head_commit")
        and src_snap_after.fingerprint == src_snap_before.get("fingerprint")
        and not src_snap_after.dirty
    )

    provider_expected = config.review.t3_provider_instance
    model_expected = str(request.get("model_requested") or config.review.model)
    effort_expected = str(request.get("reasoning_effort") or config.review.reasoning_effort)
    provider_match = bool(meta["provider_observed"] and meta["provider_observed"] == provider_expected)
    model_match = bool(meta["model_observed"] and meta["model_observed"] == model_expected)
    effort_match = (
        meta["reasoning_effort_observed"] is None
        or meta["reasoning_effort_observed"] == effort_expected
    )
    ro_enforced = bool(meta["read_only_observed"] is True and caps.has_read_only)
    host_verified = bool(thread_id and provider_match and model_match and effort_match and source_unchanged)

    # Stamp host-verified provenance strictly from observed T3 envelopes — NEVER trust model booleans.
    verdict_payload = dict(payload)
    verdict_payload["source_mode"] = "t3code"
    verdict_payload["reviewer_thread_id"] = thread_id
    verdict_payload["model_observed"] = meta["model_observed"] if meta["model_observed"] else "unobserved"
    verdict_payload["source_verified"] = host_verified
    verdict_payload["read_only_enforced"] = ro_enforced

    # Bind distinct reviewer worktree metadata separately while keeping source identity intact.
    reviewer_snapshot: Dict[str, Any] = {
        "worktree_observed": meta["worktree_observed"],
        "isolation_mode": "worktree" if caps.has_worktree else "project",
        "source_head_commit": src_snap_before.get("head_commit"),
        "source_unchanged_after": source_unchanged,
    }
    if meta["worktree_observed"] and Path(meta["worktree_observed"]).is_dir():
        try:
            rev_snap = compute_workspace_snapshot(Path(meta["worktree_observed"]), base_ref=src_snap_before.get("base_ref"))
            reviewer_snapshot["worktree_id"] = rev_snap.worktree_id
            reviewer_snapshot["head_commit"] = rev_snap.head_commit
            reviewer_snapshot["dirty_after"] = rev_snap.dirty
            if rev_snap.head_commit != src_snap_before.get("head_commit") or rev_snap.dirty:
                verdict_payload["source_verified"] = False
                host_verified = False
        except ReviewError as exc:
            reviewer_snapshot["snapshot_error"] = str(exc)
            verdict_payload["source_verified"] = False
            host_verified = False

    transport_evidence: Dict[str, Any] = {
        "transport": "t3-cli",
        "route": "t3code",
        "review_id": rid,
        "t3_version": caps.version,
        "reviewer_thread_id": thread_id,
        "provider_requested": provider_expected,
        "provider_observed": meta["provider_observed"],
        "provider_match": provider_match,
        "model_requested": model_expected,
        "model_observed": meta["model_observed"],
        "model_match": model_match,
        "reasoning_effort_requested": effort_expected,
        "reasoning_effort_observed": meta["reasoning_effort_observed"],
        "effort_match": effort_match,
        "sandbox_observed": meta["sandbox_observed"],
        "read_only_enforced": ro_enforced,
        "source_verified": host_verified,
        "source_snapshot": src_snap_before,
        "reviewer_snapshot": reviewer_snapshot,
        "poll_mode": poll_mode,
        "returncode": raw_returncode,
        "recorded_at": _now_iso(),
    }

    try:
        record = record_review_result(
            project_dir,
            config,
            verdict_payload,
            expected_review_id=rid,
            checks_passed=request.get("checks_passed"),
            route_override="t3code",
            trusted_adapter=True,
            transport_evidence=transport_evidence,
        )
    except ReviewError as exc:
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reviewer_thread_id": thread_id,
            "reason": str(exc),
        }

    return {
        "ok": True,
        "status": record["derived_status"],
        "reviewer_thread_id": thread_id,
        "record": record,
    }


def run_t3_codex_review(
    project_dir: Path,
    config: ProjectConfig,
    request: Dict[str, Any],
    *,
    timeout_seconds: Optional[float] = None,
    poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
) -> Dict[str, Any]:
    """Dispatch an independent Codex review thread via T3 Code's host CLI."""
    rid = str(request["review_id"])
    wt_id = str((request.get("snapshot") or {}).get("worktree_id") or "")
    rcfg = config.review
    effective_timeout = float(timeout_seconds if timeout_seconds is not None else rcfg.timeout_seconds)
    base_dir = resolve_t3_base_dir()

    pre = preflight_t3_review(
        project_dir,
        config,
        base_ref=(request.get("snapshot") or {}).get("base_ref"),
    )
    if not pre["ok"] or pre["route"] != "t3code":
        _release_pending_if_matches(project_dir, wt_id, rid)
        return {
            "ok": False,
            "status": pre["status"],
            "reason": pre["reason"],
            "capabilities": pre.get("capabilities"),
        }

    t3_bin = resolve_t3_binary()
    if not t3_bin:
        _release_pending_if_matches(project_dir, wt_id, rid)
        return {"ok": False, "status": "BLOCKED", "reason": "T3 Code CLI (`t3`) not found."}

    caps = probe_t3_capabilities(t3_bin)
    shim = caps.is_cmd_shim
    schema_path = get_review_template_path("verdict_schema.json")
    title = str(request.get("t3_thread_title") or f"ag-init review {rid}")
    head_commit = str((request.get("snapshot") or {}).get("head_commit") or "")
    project_arg = str(project_dir.resolve())
    effort_opt = f"reasoningEffort={rcfg.reasoning_effort}"

    try:
        _validate_cli_arg("title", title, cmd_shim=shim)
        _validate_cli_arg("provider", rcfg.t3_provider_instance, cmd_shim=shim)
        _validate_cli_arg("model", rcfg.model, cmd_shim=shim)
        _validate_cli_arg("option", effort_opt, cmd_shim=shim)
        _validate_cli_arg("output-schema", str(schema_path), cmd_shim=shim)
        _validate_cli_arg("project", project_arg, cmd_shim=shim)
        if base_dir:
            _validate_cli_arg("base-dir", base_dir, cmd_shim=shim)
        if caps.has_worktree and head_commit:
            _validate_cli_arg("worktree", head_commit, cmd_shim=shim)
    except ReviewError as exc:
        _release_pending_if_matches(project_dir, wt_id, rid)
        return {"ok": False, "status": "BLOCKED", "reason": str(exc)}

    use_start_poll = caps.has_show
    cmd: List[str] = [t3_bin, "thread", "start"]
    if base_dir and caps.has_base_dir:
        cmd.extend(["--base-dir", base_dir])
    if caps.has_title:
        cmd.extend(["--title", title])
    cmd.extend(["--provider", rcfg.t3_provider_instance])
    cmd.extend(["--model", rcfg.model])
    cmd.extend(["--option", effort_opt])
    if caps.has_worktree and head_commit:
        cmd.extend(["--worktree", head_commit])
    cmd.extend(["--output-schema", str(schema_path)])
    if not use_start_poll:
        cmd.append("--wait")
    cmd.append("--json")
    cmd.extend([project_arg, "-"])

    prompt = build_review_prompt(project_dir, request)
    deadline = time.monotonic() + effective_timeout

    # Guarantee pending is marked dispatched before spawning subprocess.
    _set_pending_fields(project_dir, wt_id, rid, status="dispatched", transport="t3-cli")

    try:
        rc, out, err = _run_bounded(
            cmd,
            cwd=project_dir.resolve(),
            stdin_text=prompt,
            timeout_seconds=min(effective_timeout, 60.0) if use_start_poll else effective_timeout,
        )
    except subprocess.TimeoutExpired:
        _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": (
                f"T3 CLI `thread start` timed out after {int(effective_timeout)}s before returning a thread ID. "
                "Pending state set to `unknown_remote`; check T3 Code and run `ag-init review cancel` before retrying."
            ),
        }
    except OSError as exc:
        _release_pending_if_matches(project_dir, wt_id, rid)
        return {"ok": False, "status": "BLOCKED", "reason": f"Failed to start T3 CLI: {exc}"}

    start_data = _extract_json_obj(out)
    thread_id = _extract_thread_id(start_data, out)

    if thread_id:
        _set_pending_fields(project_dir, wt_id, rid, reviewer_thread_id=thread_id)

    if rc == 2:
        _set_pending_fields(project_dir, wt_id, rid, status="awaiting_input")
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reviewer_thread_id": thread_id,
            "reason": (
                "T3 Codex thread is waiting for human input"
                + (f" (thread '{thread_id}')" if thread_id else "")
                + ". Answer in T3 Code, then run `ag-init review reconcile`."
            ),
        }

    if rc != 0:
        if not thread_id:
            _release_pending_if_matches(project_dir, wt_id, rid)
        else:
            _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
        err_msg = redact_secrets((err or out or "").strip()[:500])
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reviewer_thread_id": thread_id,
            "reason": f"T3 CLI exited with code {rc}: {err_msg}",
        }

    if not thread_id:
        _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
        return {
            "ok": False,
            "status": "UNREVIEWED",
            "reason": (
                "T3 CLI exited 0 without returning a thread ID. "
                "Pending state set to `unknown_remote`; inspect T3 Code before retrying."
            ),
        }

    show_data: Optional[Dict[str, Any]] = None
    cfg_data: Optional[Dict[str, Any]] = None
    poll_mode = "start-poll" if use_start_poll else "start-wait"

    if use_start_poll:
        initial_meta = _extract_host_metadata(start_data, None, None)
        term = _classify_terminal_status(initial_meta["status_observed"])
        if initial_meta["output"] is not None and term == "completed":
            show_data = start_data
        else:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
                    return {
                        "ok": False,
                        "status": "BLOCKED",
                        "reviewer_thread_id": thread_id,
                        "reason": (
                            f"T3 thread '{thread_id}' did not finish within {int(effective_timeout)}s. "
                            "Pending state set to `unknown_remote`; run `ag-init review reconcile` later."
                        ),
                    }
                try:
                    rc_sh, show_obj, out_sh, err_sh = _query_thread(
                        t3_bin, thread_id, cmd_shim=shim, base_dir=base_dir, subcmd="show"
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
                    return {
                        "ok": False,
                        "status": "BLOCKED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"Failed to poll T3 thread '{thread_id}': {exc}",
                    }
                if rc_sh == 2:
                    _set_pending_fields(project_dir, wt_id, rid, status="awaiting_input")
                    return {
                        "ok": False,
                        "status": "UNREVIEWED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"T3 thread '{thread_id}' is waiting for human input. Answer in T3 Code, then run `ag-init review reconcile`.",
                    }
                if rc_sh != 0:
                    _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
                    return {
                        "ok": False,
                        "status": "UNREVIEWED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"`t3 thread show` exited {rc_sh}: {redact_secrets((err_sh or out_sh).strip()[:400])}",
                    }
                show_data = show_obj
                cur_meta = _extract_host_metadata(start_data, show_data, None)
                term = _classify_terminal_status(cur_meta["status_observed"])
                if term == "awaiting_input":
                    _set_pending_fields(project_dir, wt_id, rid, status="awaiting_input")
                    return {
                        "ok": False,
                        "status": "UNREVIEWED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"T3 thread '{thread_id}' is waiting for human input. Answer in T3 Code, then run `ag-init review reconcile`.",
                    }
                if term == "failed":
                    _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
                    return {
                        "ok": False,
                        "status": "UNREVIEWED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"T3 thread '{thread_id}' ended in failed state ({cur_meta['status_observed']}).",
                    }
                if term == "cancelled":
                    _set_pending_fields(project_dir, wt_id, rid, status="unknown_remote")
                    return {
                        "ok": False,
                        "status": "BLOCKED",
                        "reviewer_thread_id": thread_id,
                        "reason": f"T3 thread '{thread_id}' was cancelled in T3 Code.",
                    }
                if term == "completed":
                    out = out_sh
                    break
                time.sleep(min(poll_interval_seconds, max(0.05, remaining)))
    elif caps.has_show:
        try:
            rc_sh, show_obj, _out_sh, _err_sh = _query_thread(
                t3_bin, thread_id, cmd_shim=shim, base_dir=base_dir, subcmd="show"
            )
            if rc_sh == 0:
                show_data = show_obj
        except (OSError, subprocess.TimeoutExpired):
            show_data = None

    if caps.has_configure:
        try:
            rc_cf, cf_obj, _out_cf, _err_cf = _query_thread(
                t3_bin, thread_id, cmd_shim=shim, base_dir=base_dir, subcmd="configure"
            )
            if rc_cf == 0:
                cfg_data = cf_obj
        except (OSError, subprocess.TimeoutExpired):
            cfg_data = None

    return _finalize_t3_result(
        project_dir,
        config,
        request,
        thread_id=thread_id,
        caps=caps,
        start_data=start_data,
        show_data=show_data,
        cfg_data=cfg_data,
        raw_output_text=out,
        raw_returncode=rc,
        poll_mode=poll_mode,
    )


def reconcile_t3_review(project_dir: Path, config: ProjectConfig) -> Dict[str, Any]:
    """Read-only reconciliation of a pending external T3 review thread (never launches a new review)."""
    root = project_dir.resolve()
    state = load_review_state(root)
    pending = state.get("pending_request")
    if not isinstance(pending, dict):
        return {"action": "none", "status": "UNREVIEWED", "reason": "No pending review request to reconcile."}
    rid = str(pending.get("review_id") or "")
    thread_id = pending.get("reviewer_thread_id")
    if not thread_id:
        return {
            "action": "pending_unknown",
            "status": "UNREVIEWED",
            "review_id": rid,
            "pending_status": pending.get("status"),
            "reason": (
                f"Pending review '{rid}' has no recorded T3 thread ID. "
                "Inspect T3 Code and run `ag-init review cancel` before retrying."
            ),
        }

    t3_bin = resolve_t3_binary()
    if not t3_bin:
        return {
            "action": "blocked",
            "status": "BLOCKED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": "T3 Code CLI (`t3`) not found on PATH or AG_INIT_T3_BIN.",
        }

    caps = probe_t3_capabilities(t3_bin)
    if not caps.has_show:
        return {
            "action": "blocked",
            "status": "BLOCKED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"Installed T3 CLI ({caps.version}) lacks `thread show`; cannot reconcile thread '{thread_id}'.",
        }

    base_dir = resolve_t3_base_dir()
    wt_id = str((pending.get("snapshot") or {}).get("worktree_id") or "")
    try:
        rc_sh, show_data, out_sh, err_sh = _query_thread(
            t3_bin, str(thread_id), cmd_shim=caps.is_cmd_shim, base_dir=base_dir, subcmd="show"
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "action": "blocked",
            "status": "BLOCKED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"Failed to inspect T3 thread '{thread_id}': {exc}",
        }

    if rc_sh != 0 and rc_sh != 2:
        return {
            "action": "pending_unknown",
            "status": "UNREVIEWED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"`t3 thread show` exited {rc_sh}: {redact_secrets((err_sh or out_sh).strip()[:400])}",
        }

    meta = _extract_host_metadata(None, show_data, None)
    term = "awaiting_input" if rc_sh == 2 else _classify_terminal_status(meta["status_observed"])
    if term == "running":
        return {
            "action": "still_running",
            "status": "UNREVIEWED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"T3 thread '{thread_id}' is still running ({meta['status_observed'] or 'unknown'}).",
        }
    if term == "awaiting_input":
        _set_pending_fields(root, wt_id, rid, status="awaiting_input")
        return {
            "action": "awaiting_input",
            "status": "UNREVIEWED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"T3 thread '{thread_id}' is waiting for human input in T3 Code.",
        }
    if term in ("failed", "cancelled"):
        with worktree_lock(root, wt_id or compute_workspace_snapshot(root).worktree_id):
            cur_state = load_review_state(root)
            cur_pending = cur_state.get("pending_request")
            if isinstance(cur_pending, dict) and cur_pending.get("review_id") == rid:
                cur_state["pending_request"] = None
                cur_state.setdefault("history", []).append(
                    {
                        "review_id": rid,
                        "timestamp": _now_iso(),
                        "status": "BLOCKED",
                        "verdict": "BLOCKED",
                        "reason": f"T3 thread '{thread_id}' terminated remotely with state '{term}'.",
                        "cancellation_state": "cancelled_confirmed" if term == "cancelled" else None,
                        "remote_stop_confirmed": term == "cancelled",
                        "reviewer_thread_id": thread_id,
                        "round_number": cur_pending.get("round_number"),
                        "fingerprint": (cur_pending.get("snapshot") or {}).get("fingerprint"),
                        "mode": cur_pending.get("mode"),
                        "route": cur_pending.get("route"),
                        "model_requested": cur_pending.get("model_requested"),
                        "model_observed": None,
                    }
                )
                save_review_state(root, cur_state)
        return {
            "action": term,
            "status": "BLOCKED",
            "review_id": rid,
            "reviewer_thread_id": thread_id,
            "reason": f"T3 thread '{thread_id}' terminated with state '{term}'. Pending request cleared.",
        }

    cfg_data: Optional[Dict[str, Any]] = None
    if caps.has_configure:
        try:
            rc_cf, cf_obj, _o, _e = _query_thread(
                t3_bin, str(thread_id), cmd_shim=caps.is_cmd_shim, base_dir=base_dir, subcmd="configure"
            )
            if rc_cf == 0:
                cfg_data = cf_obj
        except (OSError, subprocess.TimeoutExpired):
            cfg_data = None

    finalized = _finalize_t3_result(
        root,
        config,
        pending,
        thread_id=str(thread_id),
        caps=caps,
        start_data=None,
        show_data=show_data,
        cfg_data=cfg_data,
        raw_output_text=out_sh,
        raw_returncode=rc_sh,
        poll_mode="reconcile",
    )
    return {
        "action": "completed" if finalized.get("ok") else "failed",
        **finalized,
    }
