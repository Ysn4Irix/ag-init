"""Offline deterministic acceptance tests for ag-init's shared review engine."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.config import ProjectConfig, ReviewConfig, resolve_effective_config, save_project_config
from ag_init.review import (
    ReviewError,
    cancel_pending_review,
    compute_workspace_snapshot,
    derive_review_status,
    handle_antigravity_stop_hook,
    load_review_state,
    prepare_review_request,
    record_review_result,
    redact_secrets,
    save_review_state,
    worktree_lock,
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


def _init_git_repo(path: Path, *, commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    if commit:
        _git(path, "add", "app.py")
        _git(path, "commit", "-m", "initial")
    return path


def _make_verdict(
    request: dict,
    *,
    verdict: str = "APPROVED",
    findings: list | None = None,
    model_observed: str | None = None,
    source_mode: str = "t3code",
    source_verified: bool = True,
    read_only_enforced: bool = True,
    fingerprint: str | None = None,
    worktree_id: str | None = None,
    repo_root: str | None = None,
    proposed_tests: list | None = None,
    review_id: str | None = None,
) -> dict:
    snap = request["snapshot"]
    return {
        "review_id": review_id or request["review_id"],
        "verdict": verdict,
        "release_recommendation": "Release recommendation summary.",
        "base_ref": snap["base_ref"],
        "reviewed_revision": snap["head_commit"],
        "fingerprint": fingerprint or snap["fingerprint"],
        "worktree_id": worktree_id or snap["worktree_id"],
        "repo_root": repo_root or snap["repo_root"],
        "model_requested": request["model_requested"],
        "model_observed": model_observed or request["model_requested"],
        "source_mode": source_mode,
        "source_verified": source_verified,
        "read_only_enforced": read_only_enforced,
        "reviewer_thread_id": "thr-123",
        "round_number": request["round_number"],
        "findings": findings if findings is not None else [],
        "followup_table": [],
        "proposed_tests": proposed_tests or [],
        "checks_run": ["pytest -q"],
        "checks_skipped": [],
        "residual_risks": [],
        "limitations": [],
    }


def _sample_finding(fid: str = "F-1", severity: str = "high", status: str = "open") -> dict:
    return {
        "id": fid,
        "severity": severity,
        "category": "regression",
        "path": "app.py",
        "line": 2,
        "impact": "Returns wrong arithmetic result",
        "repro": "Call add(2, 3)",
        "expected": "5",
        "observed": "-1",
        "fix": "Change subtraction to addition",
        "status": status,
    }


def _write_fake_codex(tmp_path: Path, mode: str = "approve") -> Path:
    script = tmp_path / "fake_codex.py"
    script.write_text(
        f"""import json, re, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
out_path = args[args.index("-o") + 1]
model = args[args.index("-m") + 1]
workdir = args[args.index("-C") + 1]
m = re.search(r"```json\\s*({{.*?}})\\s*```", prompt, re.DOTALL)
req = json.loads(m.group(1))
snap = req["snapshot"]
mode = {mode!r}
if mode == "fail":
    sys.stderr.write("simulated codex error\\n")
    sys.exit(1)
if mode == "malformed":
    sys.stderr.write(f"OpenAI Codex v0.180.0\\n--------\\nworkdir: {{workdir}}\\nmodel: {{model}}\\nprovider: openai\\nsandbox: read-only\\nsession id: fake-1\\n--------\\n")
    open(out_path, "w", encoding="utf-8").write("{{not-json")
    sys.exit(0)
if mode != "no_headers":
    sys.stderr.write(f"OpenAI Codex v0.180.0\\n--------\\nworkdir: {{workdir}}\\nmodel: {{model}}\\nprovider: openai\\nsandbox: read-only\\nsession id: fake-1\\n--------\\n")
if mode == "changes":
    payload = {{
        "review_id": req["review_id"],
        "verdict": "CHANGES_REQUESTED",
        "release_recommendation": "RAW_INJECTION_SHOULD_NOT_APPEAR_IN_REASON Fix add().",
        "base_ref": snap["base_ref"],
        "reviewed_revision": snap["head_commit"],
        "fingerprint": snap["fingerprint"],
        "worktree_id": snap["worktree_id"],
        "repo_root": snap["repo_root"],
        "model_requested": model,
        "model_observed": model,
        "source_mode": "native",
        "source_verified": True,
        "read_only_enforced": True,
        "round_number": req["round_number"],
        "findings": [{{
            "id": "F-1", "severity": "high", "category": "regression",
            "path": "app.py", "line": 2, "impact": "wrong math",
            "repro": "add(2,3)", "expected": "5", "observed": "-1",
            "fix": "use +", "status": "open"
        }}],
        "followup_table": [],
        "checks_run": ["fake-check"],
        "checks_skipped": [],
        "residual_risks": [],
        "limitations": []
    }}
else:
    payload = {{
        "review_id": req["review_id"],
        "verdict": "APPROVED",
        "release_recommendation": "All clear.",
        "base_ref": snap["base_ref"],
        "reviewed_revision": snap["head_commit"],
        "fingerprint": snap["fingerprint"],
        "worktree_id": snap["worktree_id"],
        "repo_root": snap["repo_root"],
        "model_requested": model,
        "model_observed": model,
        "source_mode": "native",
        "source_verified": True,
        "read_only_enforced": True,
        "round_number": req["round_number"],
        "findings": [],
        "followup_table": [],
        "checks_run": ["fake-check"],
        "checks_skipped": [],
        "residual_risks": [],
        "limitations": []
    }}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh)
""",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = tmp_path / "fake_codex.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / "fake_codex"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def test_snapshot_handles_unborn_dirty_unicode_spaces_and_sibling_worktree(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "repo", commit=False)
    unborn_snap = compute_workspace_snapshot(repo)
    assert unborn_snap.unborn is True
    assert unborn_snap.head_commit == "UNBORN"
    assert "app.py" in unborn_snap.untracked_files

    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")

    # Staged edit, unstaged edit, untracked Unicode/space file, excluded .ag-review/
    (repo / "staged file.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "staged file.py")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "note déploiement.txt").write_text("hello\n", encoding="utf-8")
    (repo / ".ag-review").mkdir()
    (repo / ".ag-review" / "ignored.json").write_text("{}", encoding="utf-8")

    snap1 = compute_workspace_snapshot(repo)
    assert "staged file.py" in snap1.staged_files
    assert "app.py" in snap1.unstaged_files
    assert "note déploiement.txt" in snap1.untracked_files
    assert all(not f.startswith(".ag-review/") for f in snap1.changed_files)

    # Modifying .ag-review/ must NOT change fingerprint
    (repo / ".ag-review" / "ignored.json").write_text('{"x": 2}', encoding="utf-8")
    assert compute_workspace_snapshot(repo).fingerprint == snap1.fingerprint

    # Modifying untracked file MUST change fingerprint
    (repo / "note déploiement.txt").write_text("updated\n", encoding="utf-8")
    assert compute_workspace_snapshot(repo).fingerprint != snap1.fingerprint

    # Sibling worktree must have distinct worktree_id and fingerprint
    sibling = tmp_path / "sibling"
    _git(repo, "worktree", "add", str(sibling), "-b", "other")
    sib_snap = compute_workspace_snapshot(sibling)
    assert sib_snap.worktree_id != snap1.worktree_id
    assert sib_snap.fingerprint != snap1.fingerprint


def test_t3_happy_path_round_trip_and_edit_invalidates_approval(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "repo")
    cfg = ProjectConfig(runtimes=["antigravity", "codex"], t3code=True, review=ReviewConfig(enabled=True, mode="t3code", read_only=False))
    save_project_config(repo, cfg)

    # Round 1: bug present -> CHANGES_REQUESTED with proposed regression test
    prep1 = prepare_review_request(repo, cfg, task="fix-add", checks_passed=True, host_read_only_enforced=True)
    assert prep1["action"] == "prepared"
    v1 = _make_verdict(
        prep1["request"],
        verdict="CHANGES_REQUESTED",
        findings=[_sample_finding("F-1", "high", "open")],
        proposed_tests=[{"path": "tests/test_add.py", "description": "regression", "content": "def test_add(): pass\n"}],
    )
    rec1 = record_review_result(repo, cfg, v1, trusted_adapter=True)
    assert rec1["derived_status"] == "CHANGES_REQUESTED"
    assert (repo / ".ag-review" / prep1["review_id"] / "tests" / "tests" / "test_add.py").is_file()
    assert derive_review_status(repo, cfg)["exit_code"] != 0

    # Fix bug -> fingerprint changes -> Round 2 APPROVED
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    prep2 = prepare_review_request(repo, cfg, task="fix-add", checks_passed=True, host_read_only_enforced=True)
    assert prep2["request"]["round_number"] == 2
    assert len(prep2["request"]["prior_findings"]) == 1
    v2 = _make_verdict(prep2["request"], verdict="APPROVED", findings=[])
    v2["followup_table"] = [{"finding_id": "F-1", "status": "fixed", "evidence": "add() now returns a + b"}]
    rec2 = record_review_result(repo, cfg, v2, trusted_adapter=True)
    assert rec2["derived_status"] == "APPROVED"

    st = derive_review_status(repo, cfg)
    assert st["status"] == "APPROVED"
    assert st["exit_code"] == 0
    assert st["fresh"] is True

    # CLI status --json exits 0 only on fresh verified APPROVED
    res = CliRunner().invoke(app, ["review", "status", "--json", "-p", str(repo)])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["status"] == "APPROVED"

    # Subsequent edit invalidates approval
    (repo / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
    stale = derive_review_status(repo, cfg)
    assert stale["status"] == "UNREVIEWED"
    assert stale["fresh"] is False
    assert stale["exit_code"] != 0

    # Optional CI gate fails when stale
    ci = CliRunner().invoke(app, ["review", "ci", "--json", "-p", str(repo)])
    assert ci.exit_code != 0


def test_read_only_enforcement_blocks_without_silent_fallback_and_no_duplicates(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "repo")
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        t3code=True,
        review=ReviewConfig(enabled=True, mode="t3code", read_only=True, fallback="disabled"),
    )
    save_project_config(repo, cfg)

    prep = prepare_review_request(repo, cfg, task="ro-check", checks_passed=True)
    assert prep["action"] == "blocked"
    assert prep["status"] == "BLOCKED"
    assert "read-only" in prep["reason"].lower()

    # Blocked route does NOT hold an in-flight request (switching to native fallback works immediately).
    cfg.review.fallback = "native"
    prep_fb = prepare_review_request(repo, cfg, task="ro-check", checks_passed=True)
    assert prep_fb["action"] == "prepared"

    # Duplicate call while an active prepared request exists does NOT create a second request.
    prep_dup = prepare_review_request(repo, cfg, task="ro-check", checks_passed=True)
    assert prep_dup["action"] == "pending_exists"
    assert prep_dup["request"]["review_id"] == prep_fb["review_id"]


def test_native_fallback_runs_fake_codex_read_only(tmp_path: Path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo")
    fake = _write_fake_codex(tmp_path, mode="approve")
    monkeypatch.setenv("AG_INIT_CODEX_BIN", str(fake))

    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        t3code=True,
        review=ReviewConfig(enabled=True, mode="t3code", read_only=True, fallback="native"),
    )
    save_project_config(repo, cfg)

    res = CliRunner().invoke(app, ["review", "--task", "fallback", "--tests-passed", "--json", "-p", str(repo)])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["status_info"]["status"] == "APPROVED"
    assert data["status_info"]["route"] == "native-fallback"


def test_native_missing_headers_fails_closed(tmp_path: Path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo")
    fake = _write_fake_codex(tmp_path, mode="no_headers")
    monkeypatch.setenv("AG_INIT_CODEX_BIN", str(fake))

    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="native", read_only=True),
    )
    save_project_config(repo, cfg)

    res = CliRunner().invoke(app, ["review", "--task", "no-hdr", "--tests-passed", "--json", "-p", str(repo)])
    assert res.exit_code != 0, res.output
    data = json.loads(res.output)
    assert data["status_info"]["status"] == "UNREVIEWED"
    assert data["result"]["record"]["source_verified"] is False
    assert data["result"]["record"]["read_only_enforced"] is False
    assert data["result"]["record"]["model_observed"] == "unobserved"


def test_invalid_tampered_wrong_model_unverified_and_traversal_rejected(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "repo")
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="t3code", read_only=True, require_passing_tests=True),
    )
    save_project_config(repo, cfg)

    # Wrong model -> UNREVIEWED
    prep = prepare_review_request(repo, cfg, task="sec", checks_passed=True, host_read_only_enforced=True)
    bad_model = _make_verdict(prep["request"], model_observed="other-model")
    rec_model = record_review_result(repo, cfg, bad_model, trusted_adapter=True)
    assert rec_model["derived_status"] == "UNREVIEWED"

    # Unverified source -> advisory, UNREVIEWED (even when raw JSON claims source_verified=True without trusted_adapter)
    prep2 = prepare_review_request(repo, cfg, task="sec2", checks_passed=True, host_read_only_enforced=True)
    unverified = _make_verdict(prep2["request"], source_verified=True)
    rec_unv = record_review_result(repo, cfg, unverified, trusted_adapter=False)
    assert rec_unv["derived_status"] == "UNREVIEWED"
    assert rec_unv["advisory"] is True

    # APPROVED verdict despite open high finding -> CHANGES_REQUESTED
    prep3 = prepare_review_request(repo, cfg, task="sec3", checks_passed=True, host_read_only_enforced=True)
    contradictory = _make_verdict(prep3["request"], verdict="APPROVED", findings=[_sample_finding("F-9", "high", "open")])
    rec_con = record_review_result(repo, cfg, contradictory, trusted_adapter=True)
    assert rec_con["derived_status"] == "CHANGES_REQUESTED"

    # Missing required test evidence -> UNREVIEWED
    prep4 = prepare_review_request(repo, cfg, task="sec4", checks_passed=None, host_read_only_enforced=True)
    rec_notest = record_review_result(repo, cfg, _make_verdict(prep4["request"], verdict="APPROVED"), trusted_adapter=True)
    assert rec_notest["derived_status"] == "UNREVIEWED"

    # Path traversal in proposed_tests -> rejected
    prep5 = prepare_review_request(repo, cfg, task="sec5", checks_passed=True, host_read_only_enforced=True)
    traversal = _make_verdict(
        prep5["request"],
        proposed_tests=[{"path": "../escape.py", "description": "bad", "content": "x"}],
    )
    with pytest.raises(ReviewError, match="traversing|Unsafe|invalid"):
        record_review_result(repo, cfg, traversal)

    # Stale review_id -> rejected
    with pytest.raises(ReviewError, match="Stale/mismatched"):
        record_review_result(repo, cfg, _make_verdict(prep5["request"], review_id="rev-wrong"))

    # Malformed payload -> rejected
    with pytest.raises(ReviewError, match="Invalid review verdict payload"):
        record_review_result(repo, cfg, {"broken": True})

    # Secret redaction check
    redacted = redact_secrets("token=sk-abcdefghijklmnop123456 Bearer eyJhbGciOiJIUzI1NiJ9.abcdef")
    assert "sk-abcdefghijklmnop" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted


def test_budget_no_progress_lock_and_cancel(tmp_path: Path):
    repo = _init_git_repo(tmp_path / "repo")
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="t3code", read_only=False, max_fix_rounds=1, skip_unchanged_code=False),
    )
    save_project_config(repo, cfg)
    snap = compute_workspace_snapshot(repo)

    # Exclusive lock blocks concurrent acquisition
    with worktree_lock(repo, snap.worktree_id):
        with pytest.raises(ReviewError, match="holds lock"):
            with worktree_lock(repo, snap.worktree_id):
                pass

    # Round 1 & Round 2 complete -> budget (1 + 1 = 2) exhausted on Round 3
    p1 = prepare_review_request(repo, cfg, task="budget", checks_passed=True, host_read_only_enforced=True)
    record_review_result(repo, cfg, _make_verdict(p1["request"], verdict="CHANGES_REQUESTED", findings=[_sample_finding("F-1")]), trusted_adapter=True)
    p2 = prepare_review_request(repo, cfg, task="budget", checks_passed=True, host_read_only_enforced=True)
    record_review_result(repo, cfg, _make_verdict(p2["request"], verdict="CHANGES_REQUESTED", findings=[_sample_finding("F-1")]), trusted_adapter=True)
    p3 = prepare_review_request(repo, cfg, task="budget", checks_passed=True, host_read_only_enforced=True)
    assert p3["action"] == "blocked"
    assert p3["status"] == "BLOCKED"

    # Cancel prevents late response from being recorded
    p4 = prepare_review_request(repo, cfg, task="cancel-me", checks_passed=True, host_read_only_enforced=True)
    cancel = cancel_pending_review(repo, reason="user stopped thread")
    assert cancel["cancelled"] is True
    with pytest.raises(ReviewError, match="cancelled"):
        record_review_result(repo, cfg, _make_verdict(p4["request"]))

    # State history survives restart
    state = load_review_state(repo)
    assert len(state["history"]) == 3


def test_native_antigravity_stop_hook_skips_unsafe_events_and_uses_fixed_reason(tmp_path: Path, monkeypatch):
    repo = _init_git_repo(tmp_path / "repo")
    fake = _write_fake_codex(tmp_path, mode="changes")
    monkeypatch.setenv("AG_INIT_CODEX_BIN", str(fake))

    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="native", require_passing_tests=False),
    )
    save_project_config(repo, cfg)

    # Skips cancellations, errors, subagents, active background tasks, reentrant executionNum > 0
    for skip_payload in (
        {"terminationReason": "MAX_INVOCATIONS"},
        {"terminationReason": "NO_TOOL_CALL", "cancelled": True},
        {"terminationReason": "NO_TOOL_CALL", "error": "boom"},
        {"terminationReason": "NO_TOOL_CALL", "isSubagent": True},
        {"terminationReason": "NO_TOOL_CALL", "parentConversationId": "parent-1"},
        {"terminationReason": "NO_TOOL_CALL", "activeBackgroundTasks": ["t1"]},
        {"terminationReason": "NO_TOOL_CALL", "executionNum": 1},
    ):
        assert handle_antigravity_stop_hook(skip_payload, repo, config=cfg) == {"decision": "allow"}

    # Normal top-level idle turn triggers fake Codex and returns fixed continuation reason
    decision = handle_antigravity_stop_hook(
        {"conversationId": "conv-1", "terminationReason": "NO_TOOL_CALL", "executionNum": 0},
        repo,
        config=cfg,
        checks_passed=True,
    )
    assert decision["decision"] == "continue"
    assert "RAW_INJECTION_SHOULD_NOT_APPEAR_IN_REASON" not in decision["reason"]
    assert ".ag-review/" in decision["reason"]
    assert "review.md" in decision["reason"]

    # T3 mode never fires native Stop hook
    cfg.review.mode = "t3code"
    assert handle_antigravity_stop_hook(
        {"conversationId": "conv-2", "terminationReason": "NO_TOOL_CALL", "executionNum": 0},
        repo,
        config=cfg,
    ) == {"decision": "allow"}


def test_personal_defaults_precedence(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / "personal-cfg"
    cfg_dir.mkdir()
    (cfg_dir / "defaults.yaml").write_text(
        "t3code: true\nreview:\n  enabled: false\n  mode: native\n  model: custom-default-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(cfg_dir))

    proj = tmp_path / "proj"
    proj.mkdir()
    cfg, _ = resolve_effective_config(proj)
    assert cfg.t3code is True
    assert cfg.review.mode == "native"
    assert cfg.review.model == "custom-default-model"

    # CLI override wins over personal defaults
    cfg_cli, _ = resolve_effective_config(proj, t3code=False, review_mode="t3code", review_model="gpt-6.3-astra")
    assert cfg_cli.t3code is False
    assert cfg_cli.review.mode == "t3code"
    assert cfg_cli.review.model == "gpt-6.3-astra"
