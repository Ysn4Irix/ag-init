"""Offline regression checks for ag-init 0.6.14.

Optionally point AG_INIT_0613_CLI at a local 0.6.13 executable to build the
old install fixture. Otherwise the old installed mode is simulated.
No generated hook or helper program is executed.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ag_init.cli import app

HOOK = ".codex/hooks.json"
GUARD = ".codex/hooks/ag_init_guard.py"
INIT = ("--runtime", "antigravity,codex", "--codex-hooks", "--skip-upstream")
UPDATE = ("update", "--skip-upstream")
DISABLE = (*UPDATE, "--no-codex-hooks")


def run(root, *args, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "-p", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-650:])
    return res


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for env in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(env, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def doctor(root):
    return json.loads(run(root, "doctor", "--json", allowed=(0, 2, 3)).output)["findings"]


def group(target):
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": "python " + target}]}


@pytest.mark.parametrize(
    "target",
    [GUARD, ".codex/hooks/./ag_init_guard.py", "vendor/" + GUARD, "tools/ag_init_guard.py"],
)
def test_surviving_command_uses_actual_project_path(root, target):
    run(root, *INIT)
    own = root / GUARD
    user = root / target
    if user != own:
        user.parent.mkdir(parents=True)
        user.write_bytes(b"# separate project helper\n")
    file = root / HOOK
    config = json.loads(file.read_bytes())
    config["hooks"]["PreToolUse"].append(group(target))
    file.write_text(json.dumps(config), encoding="utf-8")
    before = file.read_bytes(), own.read_bytes(), user.read_bytes()
    preview = run(root, *DISABLE, "--dry-run", allowed=(0, 2))
    assert before == (file.read_bytes(), own.read_bytes(), user.read_bytes())
    result = run(root, *DISABLE, allowed=(0, 2))
    assert preview.exit_code == result.exit_code
    assert group(target) in json.loads(file.read_bytes())["hooks"]["PreToolUse"]
    assert user.is_file() and user.read_bytes() == before[2], "Surviving command lost its script"
    if user != own:
        assert result.exit_code == 0 and not own.exists(), "Independent script blocked disable"


@pytest.mark.parametrize("name", ["check.py", "ag_init_guard.py"])
def test_install_adds_guard_alongside_unrelated_pre_hook(root, name):
    target = "tools/" + name
    file = root / HOOK
    file.parent.mkdir()
    (root / "tools").mkdir()
    (root / target).write_bytes(b"# team helper\n")
    file.write_text(json.dumps({"hooks": {"PreToolUse": [group(target)]}}), encoding="utf-8")
    run(root, *INIT)
    run(root, *UPDATE)
    groups = json.loads(file.read_bytes())["hooks"]["PreToolUse"]
    assert group(target) in groups
    commands = [h["command"] for g in groups for h in g["hooks"]]
    assert commands.count("python " + GUARD) == 1, commands


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
def test_doctor_distinguishes_event_from_script_reference(root, event):
    run(root, *INIT)
    file = root / HOOK
    data = json.loads(file.read_bytes())
    data["hooks"][event] = data["hooks"].pop("PreToolUse")
    file.write_text(json.dumps(data), encoding="utf-8")
    assert yaml.safe_load((root / ".ag-init/config.yaml").read_bytes())["codex"]["hooks"]
    findings = doctor(root)
    if event == "PreToolUse":
        assert not [f for f in findings if f["code"] != "antigravity_guard_unverified_live"]
    else:
        assert any("hook" in str(f).lower() for f in findings), "Missing PreToolUse went unnoticed"


@pytest.mark.parametrize("link", ["none", "direct", "guide"])
def test_remove_antislop_checks_reachable_guides(root, link):
    from conftest import seed_legacy_antislop

    run(root, *INIT)
    seed_legacy_antislop(root)
    folder = root / ".agents/skills/team"
    folder.mkdir()
    target = root / ".agents/skills/antislop-ui/SKILL.md"
    core = root / ".agents/skills/antislop/SKILL.md"
    assert target.is_file() and core.is_file()
    ref = "Read [UI](../antislop-ui/SKILL.md)."
    body = ref if link == "direct" else "Follow [guide](guide.md)."
    (folder / "SKILL.md").write_text(
        "---\nname: team\ndescription: Team checks\n---\n" + body, encoding="utf-8"
    )
    (folder / "guide.md").write_text(ref if link == "guide" else "No dependencies.", encoding="utf-8")
    args = ("packages", "remove", "antislop-ai")
    preview = run(root, *args, "--dry-run", allowed=(0, 2))
    assert target.is_file() and core.is_file()
    result = run(root, *args, allowed=(0, 2))
    assert preview.exit_code == result.exit_code
    if link == "none":
        assert result.exit_code == 0 and not target.exists()
    else:
        assert target.is_file() and core.is_file(), "Retained team instructions lost Antislop UI or its core"


@pytest.mark.skipif(os.name != "posix", reason="POSIX owner execute bit")
@pytest.mark.parametrize("case", ["fresh", "old-install", "mode-only", "restore-identical", "restore-missing"])
def test_local_executable_lifecycle(root, case):
    legacy = os.environ.get("AG_INIT_0613_CLI") if case == "old-install" else None

    def setup(*args):
        if legacy:
            assert Path(legacy).is_absolute()
            subprocess.run([legacy, *args, "-p", str(root)], check=True, capture_output=True)
        else:
            run(root, *args)

    setup(*INIT)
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
    (src / "SKILL.md").write_bytes(b"---\nname: team-check\ndescription: Local checks\n---\nRun ./check.sh\n")
    helper = src / "check.sh"
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    helper.chmod(0o644 if case == "mode-only" else 0o755)
    setup("packages", "install", "team-check", "--skip-upstream")
    rel = spec["destination"] + "/check.sh"
    target = root / rel
    if case == "old-install":
        if not legacy:
            target.chmod(0o600)
        assert not (target.stat().st_mode & 0o100)
        run(root, *UPDATE)
        run(root, *UPDATE, "--strategy", "replace")
    elif case == "mode-only":
        assert not (target.stat().st_mode & 0o100)
        helper.chmod(0o755)
        run(root, *UPDATE, "--strategy", "replace")
    elif case.startswith("restore"):
        target.chmod(0o755)
        run(root, "packages", "remove", "team-check")
        assert not target.exists()
        manifests = [
            m
            for m in (root / ".ag-init-backups").glob("*/manifest.json")
            if any(e["rel_path"] == rel and e["existed"] for e in json.loads(m.read_bytes())["entries"])
        ]
        assert len(manifests) == 1
        if case == "restore-identical":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(helper.read_bytes())
            target.chmod(0o600)
        run(root, "backups", "restore", manifests[0].parent.name)
    assert target.read_bytes() == helper.read_bytes()
    assert target.stat().st_mode & 0o100, (case, oct(target.stat().st_mode & 0o777))
