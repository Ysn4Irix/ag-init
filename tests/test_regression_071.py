"""Offline 0.7.1 review contracts. Uses temporary Git projects and a simulated provider."""

import json
from pathlib import Path
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from ag_init import review as rv
from ag_init.cli import app
from ag_init.config import ProjectConfig, ReviewConfig, save_project_config
from ag_init.t3code import merge_t3_json


def git(root, *args):
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "demo é"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.chdir(root)
    git(root, "init", "-q")
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="native"),
    )
    save_project_config(root, cfg)
    (root / ".gitignore").write_text(".ag-review/\n")
    (root / "app.py").write_text("value = 1\n")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    (root / "app.py").write_text("value = 2\n")
    return root, cfg


def answer(req):
    snap = req["snapshot"]
    return dict(
        review_id=req["review_id"],
        verdict="APPROVED",
        release_recommendation="Offline fixture",
        base_ref=snap["base_ref"],
        reviewed_revision=snap["head_commit"],
        fingerprint=snap["fingerprint"],
        worktree_id=snap["worktree_id"],
        repo_root=snap["repo_root"],
        model_requested=req["model_requested"],
        model_observed=req["model_requested"],
        source_mode="t3code" if req["route"] == "t3code" else "native",
        source_verified=True,
        read_only_enforced=True,
        reviewer_thread_id="fixture",
        round_number=req["round_number"],
        findings=[],
        followup_table=[],
        proposed_tests=[],
        checklist=["Inspect the changed constant."],
        checks_run=[],
        checks_skipped=[],
        residual_risks=[],
        limitations=[],
    )


@pytest.fixture
def provider(monkeypatch):
    calls = []
    original = subprocess.run
    monkeypatch.setenv("AG_INIT_CODEX_BIN", sys.executable)

    def simulate(args, *a, **kw):
        if args[0] == "git":
            return original(args, *a, **kw)
        assert args[1] == "exec", args
        assert args[args.index("-s") + 1] == "read-only"
        req = json.loads(kw["input"].rsplit("```json", 1)[1].split("```")[0])
        calls.append(req)
        result = answer(req)
        Path(args[args.index("-o") + 1]).write_text(json.dumps(result))
        workdir = args[args.index("-C") + 1]
        headers = (
            "OpenAI Codex v0.180.0\n"
            "--------\n"
            f"workdir: {workdir}\n"
            f"model: {req['model_requested']}\n"
            "provider: openai\n"
            "sandbox: read-only\n"
            "session id: fixture-1\n"
            "--------\n"
        )
        return subprocess.CompletedProcess(args, 0, "", headers)

    monkeypatch.setattr(rv.subprocess, "run", simulate)
    return calls


def cli(*args):
    return CliRunner().invoke(app, ["review", *args, "--json"])


def approve(project):
    root, cfg = project
    req = rv.prepare_review_request(root, cfg, checks_passed=True)["request"]
    res = rv.run_native_codex_review(root, cfg, req)
    assert res["status"] == "APPROVED", res
    assert rv.derive_review_status(root, cfg)["exit_code"] == 0
    return req


@pytest.mark.parametrize("mode", ["native", "t3code"])
def test_local_result_alone_cannot_verify_source(project, mode):
    root, cfg = project
    cfg.review.mode = mode
    save_project_config(root, cfg)
    prep = cli("prepare", "--tests-passed")
    data = json.loads(prep.stdout)
    if mode == "t3code" and data["action"] == "blocked" and not data.get("request"):
        assert cli("ci").exit_code != 0
        return
    file = root / ".ag-review" / "sample.json"
    file.write_text(json.dumps(answer(data["request"])))
    result = cli("record", str(file))
    gate = cli("ci")
    assert gate.exit_code != 0, (data["action"], result.exit_code, gate.stdout)


@pytest.mark.parametrize(
    "field,value",
    [
        ("round_number", 9),
        ("reviewed_revision", "different-revision"),
        ("source_mode", "t3code"),
        ("release_recommendation", 123),
    ],
)
def test_request_binding_and_schema(project, provider, monkeypatch, field, value):
    root, cfg = project
    req = rv.prepare_review_request(root, cfg, checks_passed=True)["request"]
    original = answer
    monkeypatch.setitem(globals(), "answer", lambda r: {**original(r), field: value})
    result = rv.run_native_codex_review(root, cfg, req)
    assert result["status"] != "APPROVED", field
    assert rv.derive_review_status(root, cfg)["exit_code"] != 0


def test_later_failed_checks_revoke_approval(project, provider):
    approve(project)
    result = cli("--tests-failed")
    gate = cli("ci")
    assert result.exit_code != 0 and gate.exit_code != 0, (result.stdout, gate.stdout)


def test_revised_policy_invalidates_previous_approval(project, provider):
    root, cfg = project
    approve(project)
    cfg.review.reasoning_effort = "medium"
    assert rv.derive_review_status(root, cfg)["exit_code"] != 0


def test_edit_invalidates_previous_approval(project, provider):
    root, cfg = project
    approve(project)
    (root / "app.py").write_text("value = 3\n")
    assert rv.derive_review_status(root, cfg)["exit_code"] != 0


def test_unchanged_pass_is_reused(project, provider):
    approve(project)
    assert cli("--tests-passed").exit_code == 0
    assert len(provider) == 1


def test_followup_still_open_blocks_approval(project, provider, monkeypatch):
    root, cfg = project
    original = answer
    finding = dict(
        id="F1",
        severity="high",
        category="regression",
        path="app.py",
        line=1,
        impact="Wrong constant",
        repro="Read value",
        expected="1",
        observed="2",
        fix="Restore value",
        status="open",
    )
    monkeypatch.setitem(
        globals(),
        "answer",
        lambda r: {**original(r), "verdict": "CHANGES_REQUESTED", "findings": [finding]},
    )
    first = rv.prepare_review_request(root, cfg, checks_passed=True)["request"]
    assert rv.run_native_codex_review(root, cfg, first)["status"] == "CHANGES_REQUESTED"
    (root / "app.py").write_text("value = 2  # checked\n")
    follow = dict(finding_id="F1", status="still_open", evidence="Value is still 2.")
    monkeypatch.setitem(globals(), "answer", lambda r: {**original(r), "followup_table": [follow]})
    second = rv.prepare_review_request(root, cfg, checks_passed=True)["request"]
    assert second["prior_findings"][0]["id"] == "F1"
    assert rv.run_native_codex_review(root, cfg, second)["status"] != "APPROVED"


def test_skill_fallback_sequence_runs_once(project, provider):
    root, cfg = project
    cfg.review.mode = "t3code"
    cfg.review.fallback = "native"
    save_project_config(root, cfg)
    prepared = cli("prepare", "--tests-passed")
    assert prepared.exit_code == 0, prepared.output
    result = cli()
    assert len(provider) == 1, result.output
    assert result.exit_code == 0


def test_blocked_route_does_not_hold_an_inflight_request(project):
    root, cfg = project
    cfg.review.mode = "t3code"
    assert rv.prepare_review_request(root, cfg)["action"] == "blocked"
    cfg.review.fallback = "native"
    assert rv.prepare_review_request(root, cfg)["action"] == "prepared"


def test_clean_stop_skips_provider(project, provider):
    root, cfg = project
    (root / "app.py").write_text("value = 1\n")
    assert not git(root, "status", "--porcelain")
    rv.handle_antigravity_stop_hook({"conversationId": "planning"}, root, config=cfg)
    assert not provider


def test_cancelled_stop_skips_provider(project, provider):
    root, cfg = project
    rv.handle_antigravity_stop_hook({"cancelled": True}, root, config=cfg)
    assert not provider


def test_missing_base_cannot_be_treated_as_a_valid_review(project):
    root, cfg = project
    try:
        out = rv.prepare_review_request(root, cfg, base_ref="nonexistent-review-base")
    except rv.ReviewError:
        return
    assert out["action"] != "prepared"


def test_native_start_failure_is_retryable(project, provider, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(rv, "resolve_codex_binary", lambda: None)
        assert cli("--tests-passed").exit_code != 0
    result = cli("--tests-passed")
    assert len(provider) == 1, result.output


def test_t3_disable_removes_last_owned_action():
    initial = json.dumps({"scripts": [], "$schema": "https://t3.codes/schema/t3.json"})
    added, _, _, _, owned = merge_t3_json(initial, include_doctor=True, include_review_actions=False)
    after, _, _, _, _ = merge_t3_json(
        added, include_doctor=False, include_review_actions=False, owned_action_names=owned
    )
    assert not after or not json.loads(after).get("scripts")


def test_dirty_worktree_identity_control(project):
    root, _ = project
    old = rv.compute_workspace_snapshot(root)
    (root / "new file.py").write_text("x = 1\n")
    assert old.fingerprint != rv.compute_workspace_snapshot(root).fingerprint


def test_disabled_prepare_does_not_write_review_artifacts(project):
    root, cfg = project
    cfg.review.enabled = False
    save_project_config(root, cfg)
    result = cli("prepare")
    assert result.exit_code != 0 and not (root / ".ag-review").exists()


def test_false_setting_cannot_opt_in_through_truthiness():
    from ag_init.config import ConfigError

    try:
        config = ReviewConfig.from_dict({"enabled": "false"})
    except ConfigError:
        return
    assert not config.enabled


def test_switching_branches_invalidates_approval(project, provider):
    root, cfg = project
    approve(project)
    git(root, "switch", "-c", "different-task")
    assert rv.derive_review_status(root, cfg)["exit_code"] != 0


def test_new_test_evidence_can_recover_after_missing_checks(project, provider):
    root, cfg = project
    req = rv.prepare_review_request(root, cfg, checks_passed=None)["request"]
    res = rv.run_native_codex_review(root, cfg, req)
    assert res["status"] != "APPROVED"
    recovered = cli("--tests-passed", "--checks-cmd", "pytest -q")
    assert recovered.exit_code == 0, recovered.output


def test_redaction_applies_to_state_as_well_as_request(project):
    root, cfg = project
    marker = "EXAMPLE_DUMMY_VALUE_071"
    rv.prepare_review_request(root, cfg, task="demo password=" + marker)
    artifacts = list((root / ".ag-review").rglob("*.json"))
    assert artifacts
    assert not [file.name for file in artifacts if marker in file.read_text()]


def test_native_hook_respects_auto_fix_off(project, provider, monkeypatch):
    root, cfg = project
    cfg.review.auto_fix = False
    original = answer
    monkeypatch.setitem(globals(), "answer", lambda r: {**original(r), "verdict": "CHANGES_REQUESTED"})
    decision = rv.handle_antigravity_stop_hook(
        {"conversationId": "implementation"}, root, config=cfg, checks_passed=True
    )
    assert len(provider) == 1
    assert "address verified in-scope blockers" not in decision.get("reason", "")


def test_new_task_does_not_inherit_previous_task_findings(project, provider, monkeypatch):
    root, cfg = project
    original = answer
    item = dict(
        id="F1",
        severity="low",
        category="regression",
        path="app.py",
        line=1,
        impact="Style",
        repro="Read value",
        expected="1",
        observed="2",
        fix="Update value",
        status="open",
    )
    monkeypatch.setitem(globals(), "answer", lambda r: {**original(r), "findings": [item]})
    first = rv.prepare_review_request(root, cfg, task="report export", checks_passed=True)
    assert rv.run_native_codex_review(root, cfg, first["request"])["ok"]
    second = rv.prepare_review_request(root, cfg, task="unrelated documentation")
    assert not second["request"]["prior_findings"]


def test_native_cancellation_leaves_no_pending_request(project, provider):
    root, cfg = project
    rv.handle_antigravity_stop_hook({"cancelled": True}, root, config=cfg)
    assert not rv.load_review_state(root)["pending_request"]
