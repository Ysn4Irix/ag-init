"""Offline deterministic tests for the T3 Code host CLI review adapter (`t3-cli` transport)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.config import (
    ProjectConfig,
    ReviewConfig,
    load_project_config,
    save_project_config,
)
from ag_init.diagnostics import run_doctor
from ag_init.review import (
    ReviewError,
    _effective_review_policy,
    cancel_pending_review,
    compute_workspace_snapshot,
    derive_review_status,
    load_review_state,
    prepare_review_request,
    record_review_result,
    save_review_state,
)
from ag_init.review_adapters import t3_cli
from ag_init.review_adapters.t3_cli import (
    preflight_t3_review,
    probe_t3_capabilities,
    reconcile_t3_review,
    run_t3_codex_review,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path, *, files: Optional[Dict[str, str]] = None, commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / ".gitignore").write_text(".ag-review/\n.ag-init/\n", encoding="utf-8")
    content_map = files or {"app.py": "def add(a, b):\n    return a + b\n"}
    for rel, content in content_map.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    if commit:
        _git(path, "add", ".")
        _git(path, "commit", "-m", "initial")
    return path


def _write_fake_t3(tmp_path: Path, state_file: Path, *, name: str = "fake_t3") -> Path:
    """Create a cross-platform fake `t3` launcher driven by a JSON control file."""
    script = tmp_path / f"{name}.py"
    script.write_text(
        f"""import json, re, sys, time
from pathlib import Path

STATE_PATH = Path({str(state_file)!r})
cfg = json.loads(STATE_PATH.read_text(encoding="utf-8"))
calls_log = cfg.get("calls_log")
args = sys.argv[1:]
stdin_text = "" if (not args or args[-1] != "-") else sys.stdin.read()

if calls_log:
    log_p = Path(calls_log)
    prev = json.loads(log_p.read_text(encoding="utf-8")) if log_p.is_file() else []
    prev.append({{"args": args, "stdin_len": len(stdin_text), "has_stdin_prompt": "Review Request Data" in stdin_text}})
    log_p.write_text(json.dumps(prev, indent=2), encoding="utf-8")

if args == ["--version"]:
    sys.stdout.write(cfg.get("version", "t3 v0.1.17") + "\\n")
    sys.exit(0)

if args == ["thread", "--help"]:
    subs = cfg.get("thread_subs", ["list", "start", "send", "show", "configure"])
    sys.stdout.write("SUBCOMMANDS\\n")
    for s in subs:
        sys.stdout.write(f"  {{s}}\\n")
    sys.exit(0)

if args == ["thread", "start", "--help"]:
    flags = cfg.get("start_flags", [
        "--base-dir", "--title", "--provider", "--model", "--option",
        "--worktree", "--output-schema", "--wait", "--json",
    ])
    sys.stdout.write("OPTIONS\\n")
    for fl in flags:
        sys.stdout.write(f"  {{fl}}\\n")
    sys.exit(0)

if len(args) >= 2 and args[0] == "thread" and args[1] == "start":
    if cfg.get("start_sleep"):
        time.sleep(float(cfg["start_sleep"]))
    rc = int(cfg.get("start_rc", 0))
    if rc == 2:
        sys.stdout.write(json.dumps(cfg.get("start_response", {{"threadId": "thr-input-1", "status": "awaiting_input"}})) + "\\n")
        sys.exit(2)
    if rc != 0:
        sys.stderr.write(cfg.get("start_stderr", "simulated start failure\\n"))
        sys.exit(rc)
    mutate = cfg.get("mutate_source_file")
    if mutate:
        Path(mutate).write_text("# mutated during review\\n", encoding="utf-8")
    resp = cfg.get("start_response")
    if resp is None:
        resp = {{"threadId": "thr-t3-001", "status": "running"}}
    if isinstance(resp, dict) and resp.get("auto_build_output_from_stdin"):
        m = re.search(r"```json\\s*({{.*?}})\\s*```", stdin_text, re.DOTALL)
        req = json.loads(m.group(1))
        snap = req["snapshot"]
        verdict = {{
            "review_id": req["review_id"],
            "verdict": resp.get("verdict", "APPROVED"),
            "release_recommendation": resp.get("release_recommendation", "Looks good."),
            "base_ref": snap["base_ref"],
            "reviewed_revision": snap["head_commit"],
            "fingerprint": snap["fingerprint"],
            "worktree_id": snap["worktree_id"],
            "repo_root": snap["repo_root"],
            "model_requested": req["model_requested"],
            "model_observed": resp.get("forged_model", req["model_requested"]),
            "source_mode": "t3code",
            "source_verified": resp.get("forged_source_verified", True),
            "read_only_enforced": resp.get("forged_read_only", True),
            "reviewer_thread_id": resp.get("forged_thread_id", "forged-thread"),
            "round_number": req["round_number"],
            "findings": resp.get("findings", []),
            "followup_table": resp.get("followup_table", []),
            "proposed_tests": resp.get("proposed_tests", []),
            "checks_run": ["pytest -q"],
            "checks_skipped": [],
            "residual_risks": [],
            "limitations": [],
        }}
        out_env = {{k: v for k, v in resp.items() if k not in (
            "auto_build_output_from_stdin", "verdict", "release_recommendation",
            "forged_model", "forged_source_verified", "forged_read_only",
            "forged_thread_id", "findings", "followup_table", "proposed_tests",
        )}}
        out_env["output"] = verdict
        cfg_save = dict(cfg)
        cfg_save.setdefault("show_responses", []).append({{
            "threadId": out_env.get("threadId", "thr-t3-001"),
            "status": "completed",
            "provider": out_env.get("provider", cfg.get("observed_provider", "codex-main")),
            "model": out_env.get("model", cfg.get("observed_model", req["model_requested"])),
            "reasoningEffort": out_env.get("reasoningEffort", cfg.get("observed_effort", req["reasoning_effort"])),
            "sandbox": out_env.get("sandbox", cfg.get("observed_sandbox", "read-only")),
            "worktree": out_env.get("worktree", cfg.get("observed_worktree")),
            "output": verdict,
        }})
        STATE_PATH.write_text(json.dumps(cfg_save), encoding="utf-8")
        sys.stdout.write(json.dumps({{"threadId": out_env.get("threadId", "thr-t3-001"), "status": "running"}}) + "\\n")
        sys.exit(0)
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.exit(0)

if len(args) >= 2 and args[0] == "thread" and args[1] == "show":
    idx = int(cfg.get("show_idx", 0))
    responses = cfg.get("show_responses") or [{{"threadId": "thr-t3-001", "status": "running"}}]
    item = responses[min(idx, len(responses) - 1)]
    cfg["show_idx"] = idx + 1
    STATE_PATH.write_text(json.dumps(cfg), encoding="utf-8")
    rc = int(item.get("_rc", 0)) if isinstance(item, dict) else 0
    if rc == 2:
        sys.stdout.write(json.dumps({{k: v for k, v in item.items() if k != "_rc"}}) + "\\n")
        sys.exit(2)
    if rc != 0:
        sys.stderr.write("show failed\\n")
        sys.exit(rc)
    sys.stdout.write(json.dumps(item) + "\\n")
    sys.exit(0)

if len(args) >= 2 and args[0] == "thread" and args[1] == "configure":
    cf = cfg.get("configure_response")
    if cf is None:
        sys.exit(1)
    sys.stdout.write(json.dumps(cf) + "\\n")
    sys.exit(0)

sys.stderr.write(f"unexpected args: {{args}}\\n")
sys.exit(1)
""",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def _configure_t3(
    repo: Path,
    *,
    read_only: bool = True,
    fallback: str = "disabled",
    provider_instance: str = "codex-main",
    timeout_seconds: int = 30,
) -> ProjectConfig:
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        t3code=True,
        review=ReviewConfig(
            enabled=True,
            mode="t3code",
            transport="t3-cli",
            t3_provider_instance=provider_instance,
            read_only=read_only,
            fallback=fallback,
            timeout_seconds=timeout_seconds,
        ),
    )
    save_project_config(repo, cfg)
    return cfg


def _set_ctrl(state_file: Path, data: Dict[str, Any]) -> None:
    state_file.write_text(json.dumps(data), encoding="utf-8")


def _read_calls(calls_log: Path) -> list:
    return json.loads(calls_log.read_text(encoding="utf-8")) if calls_log.is_file() else []


def _thread_start_calls(calls_log: Path) -> list:
    return [c for c in _read_calls(calls_log) if c["args"][:2] == ["thread", "start"] and "--help" not in c["args"]]


def test_preflight_blocks_missing_binary_flags_provider_and_read_only(tmp_path: Path, monkeypatch):
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / "repo")
    calls_log = tmp_path / "calls.json"
    ctrl = tmp_path / "ctrl.json"

    # Missing binary
    monkeypatch.setenv("AG_INIT_T3_BIN", str(tmp_path / "does-not-exist"))
    cfg = _configure_t3(repo)
    pre_miss = preflight_t3_review(repo, cfg, use_cache=False)
    assert pre_miss["ok"] is False and pre_miss["status"] == "BLOCKED"

    # Installed v0.1.17-like flags (no --local, no --read-only)
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))
    _set_ctrl(ctrl, {"calls_log": str(calls_log), "version": "t3 v0.1.17"})

    # Default read_only=True + fallback=disabled -> BLOCKED, zero thread start
    pre_ro = preflight_t3_review(repo, cfg, use_cache=False)
    assert pre_ro["ok"] is False and pre_ro["status"] == "BLOCKED"
    assert "read-only" in pre_ro["reason"].lower()
    assert not _thread_start_calls(calls_log)

    # Explicit fallback=native -> routes to native-fallback with zero thread start
    cfg_fb = _configure_t3(repo, read_only=True, fallback="native")
    pre_fb = preflight_t3_review(repo, cfg_fb, use_cache=False)
    assert pre_fb["ok"] is True and pre_fb["route"] == "native-fallback"

    # Missing provider instance -> BLOCKED
    cfg_noprov = _configure_t3(repo, read_only=False, provider_instance="")
    pre_np = preflight_t3_review(repo, cfg_noprov, use_cache=False)
    assert pre_np["ok"] is False and pre_np["status"] == "BLOCKED"

    # Missing --output-schema -> BLOCKED
    _set_ctrl(ctrl, {"calls_log": str(calls_log), "start_flags": ["--provider", "--model", "--json"]})
    cfg_wr = _configure_t3(repo, read_only=False)
    pre_fl = preflight_t3_review(repo, cfg_wr, use_cache=False)
    assert pre_fl["ok"] is False and "output-schema" in pre_fl["reason"]


def test_clean_checkpoint_and_unreadable_file_fail_closed(tmp_path: Path, monkeypatch):
    t3_cli._CAP_CACHE.clear()
    ctrl = tmp_path / "ctrl.json"
    calls_log = tmp_path / "calls.json"
    _set_ctrl(ctrl, {"calls_log": str(calls_log), "start_flags": [
        "--base-dir", "--title", "--provider", "--model", "--option",
        "--worktree", "--output-schema", "--read-only", "--wait", "--json",
    ]})
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))

    # Unborn repo rejected
    unborn = _init_repo(tmp_path / "unborn", commit=False)
    cfg_u = _configure_t3(unborn, read_only=True)
    assert preflight_t3_review(unborn, cfg_u, use_cache=False)["status"] == "BLOCKED"

    # Dirty repo rejected with zero thread start
    dirty = _init_repo(tmp_path / "dirty")
    (dirty / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    cfg_d = _configure_t3(dirty, read_only=True)
    pre_d = preflight_t3_review(dirty, cfg_d, use_cache=False)
    assert pre_d["ok"] is False and "clean committed checkpoint" in pre_d["reason"].lower()
    assert not _thread_start_calls(calls_log)

    # Unreadable untracked file raises ReviewError in snapshot calculation
    (dirty / "secret.bin").write_bytes(b"locked")
    orig_read_bytes = Path.read_bytes

    def _boom(self: Path) -> bytes:
        if self.name == "secret.bin":
            raise OSError("permission denied")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _boom)
    with pytest.raises(ReviewError, match="Cannot hash untracked file"):
        compute_workspace_snapshot(dirty)


def test_dispatch_uses_stdin_no_local_unicode_spaces_and_base_dir_env(tmp_path: Path, monkeypatch):
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / "repo é spaces")
    rev_wt = tmp_path / "rev-wt-unicode"
    _git(repo, "worktree", "add", "--detach", str(rev_wt), "HEAD")
    ctrl = tmp_path / "ctrl.json"
    calls_log = tmp_path / "calls.json"
    base_dir = tmp_path / "t3-data"
    monkeypatch.setenv("AG_INIT_T3_BASE_DIR", str(base_dir))
    _set_ctrl(
        ctrl,
        {
            "calls_log": str(calls_log),
            "start_flags": [
                "--base-dir", "--title", "--provider", "--model", "--option",
                "--worktree", "--output-schema", "--read-only", "--wait", "--json",
            ],
            "start_response": {
                "auto_build_output_from_stdin": True,
                "threadId": "thr-unicode-1",
                "forged_source_verified": False,
                "forged_read_only": False,
                "forged_thread_id": "forged-999",
            },
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
            "observed_worktree": str(rev_wt),
        },
    )
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))

    cfg = _configure_t3(repo, read_only=True)
    # base_dir is env-only and never serialized in repo config
    assert str(base_dir) not in (repo / ".ag-init" / "config.yaml").read_text(encoding="utf-8")

    res = CliRunner().invoke(app, ["review", "--task", "unicode-check", "--tests-passed", "--json", "-p", str(repo)])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["status_info"]["status"] == "APPROVED"
    assert data["result"]["reviewer_thread_id"] == "thr-unicode-1"

    start_calls = _thread_start_calls(calls_log)
    assert len(start_calls) == 1
    args = start_calls[0]["args"]
    assert "--local" not in args
    assert "--worktree" in args
    assert "--base-dir" in args and str(base_dir) in args
    assert args[-1] == "-"
    assert start_calls[0]["has_stdin_prompt"] is True

    # Verify transport_evidence.json written alongside verdict
    rid = data["status_info"]["review_id"]
    ev_path = repo / ".ag-review" / rid / "transport_evidence.json"
    assert ev_path.is_file()
    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    assert ev["transport"] == "t3-cli"
    assert ev["reviewer_thread_id"] == "thr-unicode-1"
    assert ev["source_verified"] is True
    assert ev["read_only_enforced"] is True


def test_windows_cmd_shim_rejects_metacharacters(tmp_path: Path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows .cmd shim validation test")
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / "repo")
    ctrl = tmp_path / "ctrl.json"
    calls_log = tmp_path / "calls.json"
    _set_ctrl(
        ctrl,
        {
            "calls_log": str(calls_log),
            "start_flags": [
                "--provider", "--model", "--option", "--output-schema", "--read-only", "--json", "--wait"
            ],
        },
    )
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))

    cfg = _configure_t3(repo, read_only=True, provider_instance="bad&whoami")
    prep = prepare_review_request(repo, cfg, task="meta", checks_passed=True, host_read_only_enforced=True, claim_for_dispatch=True)
    res = run_t3_codex_review(repo, cfg, prep["request"])
    assert res["ok"] is False and res["status"] == "BLOCKED"
    assert "metacharacter" in res["reason"].lower()
    assert not _thread_start_calls(calls_log)


@pytest.mark.parametrize(
    "case,override",
    [
        ("wrong_provider", {"observed_provider": "wrong-provider"}),
        ("wrong_model", {"observed_model": "wrong-model"}),
        ("wrong_effort", {"observed_effort": "low"}),
        ("missing_provider", {"observed_provider": ""}),
    ],
)
def test_host_provenance_mismatch_fails_closed(tmp_path: Path, monkeypatch, case: str, override: Dict[str, Any]):
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / f"repo-{case}")
    ctrl = tmp_path / f"ctrl-{case}.json"
    _set_ctrl(
        ctrl,
        {
            "start_flags": [
                "--title", "--provider", "--model", "--option",
                "--worktree", "--output-schema", "--read-only", "--wait", "--json",
            ],
            "start_response": {
                "auto_build_output_from_stdin": True,
                "threadId": f"thr-{case}",
                "forged_source_verified": True,
                "forged_read_only": True,
            },
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
            **override,
        },
    )
    fake_t3 = _write_fake_t3(tmp_path, ctrl, name=f"fake_t3_{case}")
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))

    cfg = _configure_t3(repo, read_only=True)
    res = CliRunner().invoke(app, ["review", "--task", case, "--tests-passed", "--json", "-p", str(repo)])
    assert res.exit_code != 0, (case, res.output)
    data = json.loads(res.output)
    assert data["status_info"]["status"] == "UNREVIEWED"
    assert data["result"]["record"]["source_verified"] is False


def test_source_mutation_and_dirty_reviewer_worktree_fail_verification(tmp_path: Path, monkeypatch):
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / "repo")
    ctrl = tmp_path / "ctrl.json"
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "mutate_source_file": str(repo / "app.py"),
            "start_response": {"auto_build_output_from_stdin": True, "threadId": "thr-mut-1"},
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
        },
    )
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))
    cfg = _configure_t3(repo, read_only=True)
    res = CliRunner().invoke(app, ["review", "--task", "mut", "--tests-passed", "--json", "-p", str(repo)])
    assert res.exit_code != 0
    assert json.loads(res.output)["result"]["record"]["source_verified"] is False

    # Dirty sibling reviewer worktree metadata fails verification even if source stays clean
    repo2 = _init_repo(tmp_path / "repo2")
    rev_wt = tmp_path / "rev-wt"
    _git(repo2, "worktree", "add", "--detach", str(rev_wt), "HEAD")
    (rev_wt / "app.py").write_text("# dirty reviewer\n", encoding="utf-8")
    ctrl2 = tmp_path / "ctrl2.json"
    _set_ctrl(
        ctrl2,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_response": {
                "auto_build_output_from_stdin": True,
                "threadId": "thr-wt-dirty",
                "worktree": str(rev_wt),
            },
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
        },
    )
    fake_t3_2 = _write_fake_t3(tmp_path, ctrl2, name="fake_t3_wt")
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3_2))
    cfg2 = _configure_t3(repo2, read_only=True)
    res2 = CliRunner().invoke(app, ["review", "--task", "wt", "--tests-passed", "--json", "-p", str(repo2)])
    assert res2.exit_code != 0
    assert json.loads(res2.output)["result"]["record"]["source_verified"] is False


def test_lifecycle_awaiting_input_timeout_cancel_expiry_manual_record_and_reconcile(tmp_path: Path, monkeypatch):
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(tmp_path / "repo")
    ctrl = tmp_path / "ctrl.json"
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))
    cfg = _configure_t3(repo, read_only=True, timeout_seconds=10)

    # 1. Exit 2 -> awaiting_input, doctor warns t3_pending_uncertain, manual record rejected
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_rc": 2,
            "start_response": {"threadId": "thr-await-1", "status": "awaiting_input"},
        },
    )
    prep = prepare_review_request(repo, cfg, task="life", checks_passed=True, host_read_only_enforced=True, claim_for_dispatch=True)
    assert prep["request"]["status"] == "dispatched"
    assert prep["request"]["dispatch_attempts"] == 1
    assert prep["request"]["dispatch_attempt_token"]

    res_aw = run_t3_codex_review(repo, cfg, prep["request"])
    assert res_aw["ok"] is False and res_aw["reviewer_thread_id"] == "thr-await-1"
    st = derive_review_status(repo, cfg)
    assert st["pending_status"] == "awaiting_input"
    assert st["reviewer_thread_id"] == "thr-await-1"
    doc_codes = {f["code"] for f in run_doctor(repo)["findings"]}
    assert "t3_pending_uncertain" in doc_codes

    # Manual record cannot hijack active dispatched/awaiting_input T3 review
    forged = {
        "review_id": prep["review_id"],
        "verdict": "APPROVED",
        "release_recommendation": "hijack",
        "base_ref": prep["request"]["snapshot"]["base_ref"],
        "reviewed_revision": prep["request"]["snapshot"]["head_commit"],
        "fingerprint": prep["request"]["snapshot"]["fingerprint"],
        "worktree_id": prep["request"]["snapshot"]["worktree_id"],
        "repo_root": prep["request"]["snapshot"]["repo_root"],
        "model_requested": cfg.review.model,
        "model_observed": cfg.review.model,
        "source_mode": "t3code",
        "source_verified": True,
        "read_only_enforced": True,
        "reviewer_thread_id": "thr-await-1",
        "round_number": 1,
        "findings": [],
        "followup_table": [],
        "checks_run": [],
        "checks_skipped": [],
        "residual_risks": [],
        "limitations": [],
    }
    with pytest.raises(ReviewError, match="Cannot import advisory result"):
        record_review_result(repo, cfg, forged, trusted_adapter=False)

    # 2. Reconcile still_running -> leaves pending intact
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "show_responses": [{"threadId": "thr-await-1", "status": "running"}],
        },
    )
    assert reconcile_t3_review(repo, cfg)["action"] == "still_running"

    # 3. Cancel active external T3 dispatch -> cancelled_local, remote_stop_confirmed=False, warning present
    cancel = cancel_pending_review(repo, reason="user cancelled")
    assert cancel["cancelled"] is True
    assert cancel["cancellation_state"] == "cancelled_local"
    assert cancel["remote_stop_confirmed"] is False
    assert "warning" in cancel
    with pytest.raises(ReviewError, match="cancelled"):
        record_review_result(repo, cfg, forged, trusted_adapter=True)
    # R4: cancelled_local blocks new dispatch until remote stop is confirmed
    blocked_retry = prepare_review_request(repo, cfg, task="life2", checks_passed=True, host_read_only_enforced=True, claim_for_dispatch=True)
    assert blocked_retry["action"] == "pending_exists"
    assert blocked_retry["pending_status"] == "cancelled_local"
    # Explicitly confirm remote stop before retrying in step 4
    confirmed = cancel_pending_review(repo, reason="confirmed stopped", confirm_remote_stopped=True)
    assert confirmed["remote_stop_confirmed"] is True

    # 4. Timeout during poll -> unknown_remote, expiry does NOT clear active external pending
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_response": {"threadId": "thr-timeout-1", "status": "running"},
            "show_responses": [{"threadId": "thr-timeout-1", "status": "running"}],
        },
    )
    prep2 = prepare_review_request(repo, cfg, task="life2", checks_passed=True, host_read_only_enforced=True, claim_for_dispatch=True)
    res_to = run_t3_codex_review(repo, cfg, prep2["request"], timeout_seconds=0.15, poll_interval_seconds=0.05)
    assert res_to["status"] == "BLOCKED"
    assert load_review_state(repo)["pending_request"]["status"] == "unknown_remote"

    # Backdate created_at beyond TTL -> prepare_review_request MUST keep pending instead of clearing it
    state = load_review_state(repo)
    state["pending_request"]["created_at"] = "2020-01-01T00:00:00+00:00"
    save_review_state(repo, state)
    dup = prepare_review_request(repo, cfg, task="life2", checks_passed=True, host_read_only_enforced=True)
    assert dup["action"] == "pending_exists"
    assert load_review_state(repo)["pending_request"]["status"] == "unknown_remote"

    # 5. Reconcile cancelled clears pending cleanly
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "show_responses": [{"threadId": "thr-timeout-1", "status": "cancelled"}],
        },
    )
    rec_c = CliRunner().invoke(app, ["review", "reconcile", "--json", "-p", str(repo)])
    assert rec_c.exit_code != 0
    assert json.loads(rec_c.output)["action"] == "cancelled"
    assert load_review_state(repo)["pending_request"] is None

    # 6. Malformed/missing structured output -> UNREVIEWED & unknown_remote
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_response": {"threadId": "thr-noout-1", "status": "running"},
            "show_responses": [{"threadId": "thr-noout-1", "status": "completed", "provider": "codex-main", "model": cfg.review.model}],
        },
    )
    prep3 = prepare_review_request(repo, cfg, task="life3", checks_passed=True, host_read_only_enforced=True, claim_for_dispatch=True)
    res_no = run_t3_codex_review(repo, cfg, prep3["request"])
    assert res_no["ok"] is False and res_no["status"] == "UNREVIEWED"
    assert load_review_state(repo)["pending_request"]["status"] == "unknown_remote"


def test_migration_safety_and_timeout_excluded_from_policy(tmp_path: Path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    # Legacy config with t3code: true and NO transport key stays legacy-delegate
    cfg_path = repo / ".ag-init" / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "schema_version: 1\nruntimes: [antigravity, codex]\nt3code: true\n"
        "review:\n  enabled: true\n  mode: t3code\n  read_only: false\n",
        encoding="utf-8",
    )
    loaded = load_project_config(repo)
    assert loaded is not None
    assert loaded.review.transport == "legacy-delegate"

    # Changing timeout_seconds does not change effective review policy
    c1 = ProjectConfig(review=ReviewConfig(enabled=True, mode="t3code", transport="t3-cli", t3_provider_instance="p1", timeout_seconds=120))
    c2 = ProjectConfig(review=ReviewConfig(enabled=True, mode="t3code", transport="t3-cli", t3_provider_instance="p1", timeout_seconds=600))
    assert _effective_review_policy(c1) == _effective_review_policy(c2)

    # review enable --provider-instance auto-selects t3-cli
    res = CliRunner().invoke(
        app,
        ["review", "enable", "--mode", "t3code", "--provider-instance", "codex-host", "--timeout-seconds", "180", "--skip-upstream", "-p", str(repo)],
    )
    assert res.exit_code == 0, res.output
    updated = load_project_config(repo)
    assert updated is not None
    assert updated.review.transport == "t3-cli"
    assert updated.review.t3_provider_instance == "codex-host"
    assert updated.review.timeout_seconds == 180


def test_shipping_calculator_end_to_end_demo(tmp_path: Path, monkeypatch):
    """End-to-end demo: catch total > 5000 boundary bug, fix to >=, approve, invalidate, reject forgery."""
    t3_cli._CAP_CACHE.clear()
    repo = _init_repo(
        tmp_path / "shipping-demo",
        files={
            "shipping.py": (
                "def calculate_shipping(total_cents: int) -> int:\n"
                "    if total_cents > 5000:\n"
                "        return 0\n"
                "    return 599\n"
            ),
            "test_shipping.py": (
                "from shipping import calculate_shipping\n\n"
                "def test_under_threshold():\n"
                "    assert calculate_shipping(4999) == 599\n"
            ),
        },
    )
    base_sha = _git(repo, "rev-parse", "HEAD")
    # Make a change that leaves the boundary bug in place
    (repo / "shipping.py").write_text(
        "def calculate_shipping(total_cents: int) -> int:\n"
        "    # Free shipping at 50.00 EUR\n"
        "    if total_cents > 5000:\n"
        "        return 0\n"
        "    return 599\n",
        encoding="utf-8",
    )
    _git(repo, "add", "shipping.py")
    _git(repo, "commit", "-m", "feat: document free shipping threshold")
    rev_wt_1 = tmp_path / "rev-ship-1"
    _git(repo, "worktree", "add", "--detach", str(rev_wt_1), "HEAD")

    ctrl = tmp_path / "ctrl.json"
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_response": {
                "auto_build_output_from_stdin": True,
                "threadId": "thr-ship-1",
                "verdict": "CHANGES_REQUESTED",
                "release_recommendation": "Fix boundary check at 5000 cents.",
                "findings": [
                    {
                        "id": "SHIP-1",
                        "severity": "high",
                        "category": "regression",
                        "path": "shipping.py",
                        "line": 3,
                        "impact": "Orders of exactly 5000 cents are charged 599 cents instead of free shipping.",
                        "repro": "calculate_shipping(5000)",
                        "expected": "0",
                        "observed": "599",
                        "fix": "Use total_cents >= 5000.",
                        "status": "open",
                    }
                ],
                "proposed_tests": [
                    {
                        "path": "tests/test_shipping_boundary.py",
                        "description": "Verify exact 5000-cent free shipping threshold",
                        "content": "from shipping import calculate_shipping\n\ndef test_exact_threshold():\n    assert calculate_shipping(5000) == 0\n",
                    }
                ],
            },
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
            "observed_worktree": str(rev_wt_1),
        },
    )
    fake_t3 = _write_fake_t3(tmp_path, ctrl)
    monkeypatch.setenv("AG_INIT_T3_BIN", str(fake_t3))
    cfg = _configure_t3(repo, read_only=True)

    # Round 1: CHANGES_REQUESTED + boundary test written under .ag-review/
    r1 = CliRunner().invoke(
        app,
        ["review", "--task", "free-shipping", "--base", base_sha, "--tests-passed", "--checks-cmd", "pytest -q", "--json", "-p", str(repo)],
    )
    assert r1.exit_code != 0, r1.output
    d1 = json.loads(r1.output)
    assert d1["status_info"]["status"] == "CHANGES_REQUESTED"
    rid1 = d1["status_info"]["review_id"]
    assert (repo / ".ag-review" / rid1 / "tests" / "tests" / "test_shipping_boundary.py").is_file()

    # Fix boundary bug, add boundary test, commit clean checkpoint
    (repo / "shipping.py").write_text(
        "def calculate_shipping(total_cents: int) -> int:\n"
        "    # Free shipping at 50.00 EUR\n"
        "    if total_cents >= 5000:\n"
        "        return 0\n"
        "    return 599\n",
        encoding="utf-8",
    )
    (repo / "test_shipping.py").write_text(
        "from shipping import calculate_shipping\n\n"
        "def test_under_threshold():\n"
        "    assert calculate_shipping(4999) == 599\n\n"
        "def test_exact_threshold():\n"
        "    assert calculate_shipping(5000) == 0\n",
        encoding="utf-8",
    )
    _git(repo, "add", "shipping.py", "test_shipping.py")
    _git(repo, "commit", "-m", "fix: include 5000-cent boundary in free shipping")
    rev_wt_2 = tmp_path / "rev-ship-2"
    _git(repo, "worktree", "add", "--detach", str(rev_wt_2), "HEAD")

    # Round 2: APPROVED
    _set_ctrl(
        ctrl,
        {
            "start_flags": ["--title", "--provider", "--model", "--option", "--worktree", "--output-schema", "--read-only", "--json"],
            "start_response": {
                "auto_build_output_from_stdin": True,
                "threadId": "thr-ship-2",
                "verdict": "APPROVED",
                "release_recommendation": "Threshold fix and boundary test verified.",
                "followup_table": [
                    {"finding_id": "SHIP-1", "status": "fixed", "evidence": "Changed > to >= and added test_exact_threshold."}
                ],
            },
            "observed_provider": "codex-main",
            "observed_sandbox": "read-only",
            "observed_worktree": str(rev_wt_2),
        },
    )
    r2 = CliRunner().invoke(
        app,
        ["review", "--task", "free-shipping", "--base", base_sha, "--tests-passed", "--checks-cmd", "pytest -q", "--json", "-p", str(repo)],
    )
    assert r2.exit_code == 0, r2.output
    d2 = json.loads(r2.output)
    assert d2["status_info"]["status"] == "APPROVED"
    assert d2["status_info"]["fresh"] is True

    # Status exits 0
    st_ok = CliRunner().invoke(app, ["review", "status", "--json", "-p", str(repo)])
    assert st_ok.exit_code == 0
    assert json.loads(st_ok.output)["status"] == "APPROVED"

    # Subsequent edit invalidates approval
    (repo / "shipping.py").write_text(
        "def calculate_shipping(total_cents: int) -> int:\n"
        "    # Free shipping at 50.00 EUR (edited)\n"
        "    if total_cents >= 5000:\n"
        "        return 0\n"
        "    return 599\n",
        encoding="utf-8",
    )
    stale = CliRunner().invoke(app, ["review", "status", "--json", "-p", str(repo)])
    assert stale.exit_code != 0
    assert json.loads(stale.output)["status"] == "UNREVIEWED"

    # Forged local advisory record cannot approve
    prep_f = prepare_review_request(repo, cfg, task="free-shipping", base_ref=base_sha, checks_passed=True, host_read_only_enforced=True)
    forged_file = repo / ".ag-review" / "forged.json"
    forged_file.write_text(
        json.dumps(
            {
                "review_id": prep_f["review_id"],
                "verdict": "APPROVED",
                "release_recommendation": "self-approved",
                "base_ref": prep_f["request"]["snapshot"]["base_ref"],
                "reviewed_revision": prep_f["request"]["snapshot"]["head_commit"],
                "fingerprint": prep_f["request"]["snapshot"]["fingerprint"],
                "worktree_id": prep_f["request"]["snapshot"]["worktree_id"],
                "repo_root": prep_f["request"]["snapshot"]["repo_root"],
                "model_requested": cfg.review.model,
                "model_observed": cfg.review.model,
                "source_mode": "t3code",
                "source_verified": True,
                "read_only_enforced": True,
                "reviewer_thread_id": "forged",
                "round_number": prep_f["request"]["round_number"],
                "findings": [],
                "followup_table": [{"finding_id": "SHIP-1", "status": "fixed", "evidence": "trust me"}],
                "checks_run": [],
                "checks_skipped": [],
                "residual_risks": [],
                "limitations": [],
            }
        ),
        encoding="utf-8",
    )
    rec = CliRunner().invoke(app, ["review", "record", str(forged_file), "--json", "-p", str(repo)])
    assert rec.exit_code != 0
    rec_data = json.loads(rec.output)
    assert rec_data["derived_status"] == "UNREVIEWED"
    assert rec_data["advisory"] is True
