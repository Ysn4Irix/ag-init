"""Offline regression checks for ag-init 0.6.13. All mutations use disposable projects.

No generated hook or skill command is executed.
"""

from __future__ import annotations

import json
import os

import pytest
import yaml
from typer.testing import CliRunner

from ag_init.cli import app

HOOK = ".codex/hooks.json"
GUARD = ".codex/hooks/ag_init_guard.py"
OFF = ("update", "--skip-upstream", "--no-codex-hooks")
ON = ("update", "--skip-upstream", "--codex-hooks")


def run(root, *args, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "--path", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-600:])
    return res


def diagnose(root):
    result = run(root, "doctor", "--json", allowed=(0, 2, 3))
    return json.loads(result.output)["findings"]


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / "test-home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(var, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    run(project, "--runtime", "antigravity,codex", "--codex-hooks", "--skip-upstream")
    return project


@pytest.mark.parametrize("other", ["ordinary", "shared", "same-filename"])
def test_disable_respects_actual_post_tool_use_target(root, other):
    file, guard = root / HOOK, root / GUARD
    config = json.loads(file.read_bytes())
    path = {"ordinary": "tools/check.py", "shared": GUARD, "same-filename": "tools/ag_init_guard.py"}[other]
    if other != "shared":
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text("print('ok')\n", encoding="utf-8")
    post = [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python " + path}]}]
    config["hooks"]["PostToolUse"] = post
    file.write_text(json.dumps(config), encoding="utf-8")
    before = file.read_bytes(), guard.read_bytes()
    preview = run(root, *OFF, "--dry-run", allowed=(0, 2))
    assert before == (file.read_bytes(), guard.read_bytes())
    actual = run(root, *OFF, allowed=(0, 2))
    assert preview.exit_code == actual.exit_code
    assert json.loads(file.read_bytes())["hooks"]["PostToolUse"] == post
    assert (root / path).is_file(), "Surviving PostToolUse command lost its script"
    if other != "shared":
        assert actual.exit_code == 0 and not guard.exists()
        assert not [x for x in diagnose(root) if x["code"] == "dangling_codex_hook"]


@pytest.mark.parametrize("missing", ["neither", "registration", "both"])
def test_enabled_guard_missing_registration_is_visible(root, missing):
    hook = root / HOOK
    if missing != "neither":
        hook.unlink()
    if missing == "both":
        (root / GUARD).unlink()
    run(root, *ON, allowed=(0, 2))
    cfg = yaml.safe_load((root / ".ag-init/config.yaml").read_bytes())
    findings = diagnose(root)
    if missing == "neither":
        assert not [f for f in findings if f["code"] != "antigravity_guard_unverified_live"] and hook.exists()
    elif cfg["codex"]["hooks"] and not hook.exists():
        assert any("hook" in str(f).lower() for f in findings), "Missing enabled registration went unnoticed"


def test_doctor_repair_advice_matches_preserved_script_deletion(root):
    script = root / GUARD
    script.unlink()
    before = diagnose(root)
    finding = next((f for f in before if f["code"] == "dangling_codex_hook"), None)
    assert finding is not None, "Doctor failed to report a missing registered script"
    result = run(root, *ON, allowed=(0, 2))
    if not script.exists():
        assert "re-enable `--codex-hooks`" not in finding["fix"], (
            "The suggested re-enable command preserved the deletion",
            result.exit_code,
            diagnose(root),
        )


@pytest.mark.parametrize("link", ["none", "direct", "guide"])
def test_lite_transition_preserves_required_deployment_workflow(root, link):
    folder = root / ".agents/skills/team-release"
    folder.mkdir()
    dest = root / ".agents/skills/ag-deploy/SKILL.md"
    assert dest.is_file()
    ref = "Use [deployment](../ag-deploy/SKILL.md)."
    body = ref if link == "direct" else "Follow [guide](guide.md)."
    (folder / "SKILL.md").write_text(
        "---\nname: team-release\ndescription: Team release checklist\n---\n" + body, encoding="utf-8"
    )
    (folder / "guide.md").write_text(ref if link == "guide" else "No actions.", encoding="utf-8")
    args = ("update", "--skip-upstream", "--profile", "lite")
    preview = run(root, *args, "--dry-run", allowed=(0, 2))
    assert dest.is_file()
    result = run(root, *args, allowed=(0, 2))
    assert preview.exit_code == result.exit_code
    if link == "none":
        assert not dest.exists() and result.exit_code == 0
    else:
        assert dest.is_file(), "A retained release checklist now links to a deleted workflow"
        assert (dest.parent / "agents/openai.yaml").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
@pytest.mark.parametrize("action", ["ordinary", "install", "restore"])
def test_local_skill_preserves_owner_execute_bit(root, action):
    spec = dict(
        source_type="local_skill",
        source="custom_skills/team-check",
        destination=".agents/skills/team-check",
        skills=["team-check"],
        runtimes=["antigravity", "codex"],
        version="1.0.0",
    )
    (root / ".ag-init/packages.yaml").write_text(
        json.dumps({"schema_version": 1, "packages": {"team-check": spec}}), encoding="utf-8"
    )
    src = root / spec["source"]
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: team-check\ndescription: Local checks\n---\nRun ./run.sh\n", encoding="utf-8"
    )
    helper = src / "run.sh"
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    helper.chmod(0o644 if action == "ordinary" else 0o755)
    run(root, "packages", "install", "team-check", "--skip-upstream")
    rel = spec["destination"] + "/run.sh"
    target = root / rel
    if action == "restore":
        target.chmod(0o755)
        run(root, "packages", "remove", "team-check")
        assert not target.exists()
        manifests = [
            m
            for m in (root / ".ag-init-backups").glob("*/manifest.json")
            if any(e["rel_path"] == rel and e["existed"] for e in json.loads(m.read_bytes())["entries"])
        ]
        assert len(manifests) == 1
        run(root, "backups", "restore", manifests[0].parent.name)
    assert target.read_bytes() == helper.read_bytes()
    assert target.stat().st_mode & 0o100 == helper.stat().st_mode & 0o100
