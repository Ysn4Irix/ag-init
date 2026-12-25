"""Offline regression checks for ag-init 0.6.15.

All changes use temporary projects. No generated hook or helper runs.
"""

from __future__ import annotations

import json
import os
import stat

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.fs_ops import create_backup_snapshot

HOOK = ".codex/hooks.json"
GUARD = ".codex/hooks/ag_init_guard.py"
INIT = ("--runtime", "antigravity,codex", "--codex-hooks", "--skip-upstream")
OFF = ("update", "--no-codex-hooks", "--skip-upstream")


def run(project, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(project)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-600:])
    return result


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(var, str(home))
    root = tmp_path / "project folder"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def command_group(command):
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell path forms")
@pytest.mark.parametrize("prefix", ["relative", "absolute", "$PWD", "${PWD}"])
def test_disable_keeps_shared_project_script(project, prefix):
    run(project, *INIT)
    path = project / HOOK
    script = project / GUARD
    target = {"relative": GUARD, "absolute": str(script)}.get(prefix, prefix + "/" + GUARD)
    other = command_group(f'python "{target}"')
    config = json.loads(path.read_bytes())
    config["hooks"]["PostToolUse"] = [other]
    path.write_text(json.dumps(config), encoding="utf-8")
    before = path.read_bytes(), script.read_bytes()
    preview = run(project, *OFF, "--dry-run", allowed=(0, 2))
    assert before == (path.read_bytes(), script.read_bytes())
    actual = run(project, *OFF, allowed=(0, 2))
    assert preview.exit_code == actual.exit_code
    assert json.loads(path.read_bytes())["hooks"]["PostToolUse"] == [other]
    assert script.is_file() and script.read_bytes() == before[1], "Surviving PostToolUse lost its script"


@pytest.mark.parametrize("file_arg", ["README.md", GUARD])
def test_checker_input_is_not_a_guard_invocation(project, file_arg):
    path = project / HOOK
    path.parent.mkdir()
    (project / "tools").mkdir()
    (project / "tools/check.py").write_bytes(b"print('check only')\n")
    (project / "README.md").write_text("Project", encoding="utf-8")
    check = command_group("python tools/check.py --file " + file_arg)
    path.write_text(json.dumps({"hooks": {"PreToolUse": [check]}}), encoding="utf-8")
    run(project, *INIT)
    run(project, "update", "--codex-hooks", "--skip-upstream")
    groups = json.loads(path.read_bytes())["hooks"]["PreToolUse"]
    assert check in groups
    commands = [h["command"] for g in groups for h in g["hooks"]]
    assert commands.count("python " + GUARD) == 1, commands


@pytest.mark.parametrize("form", ["plain", "anchor", "titled", "reference", "unlinked"])
def test_preserve_antislop_reached_via_guide(project, form):
    from conftest import seed_legacy_antislop

    run(project, *INIT)
    seed_legacy_antislop(project)
    skill = project / ".agents/skills/team"
    skill.mkdir()
    body = {
        "plain": "[guide](guide.md)",
        "anchor": "[guide](guide.md#hello)",
        "titled": '[guide](guide.md "Team docs")',
        "reference": "[guide][notes]\n\n[notes]: guide.md",
        "unlinked": "No guide needed.",
    }[form]
    (skill / "SKILL.md").write_text(
        "---\nname: team\ndescription: Team checks\n---\n" + body + "\n", encoding="utf-8"
    )
    (skill / "guide.md").write_text(
        "# Hello\nRead [UI](../antislop-ui/SKILL.md).\nBack [link](SKILL.md).\n", encoding="utf-8"
    )
    ui = skill.parent / "antislop-ui/SKILL.md"
    core = skill.parent / "antislop/SKILL.md"
    args = ("packages", "remove", "antislop-ai")
    preview = run(project, *args, "--dry-run", allowed=(0, 2))
    assert ui.is_file() and core.is_file()
    actual = run(project, *args, allowed=(0, 2))
    assert preview.exit_code == actual.exit_code
    if form == "unlinked":
        assert actual.exit_code == 0 and not ui.exists()
    else:
        assert ui.is_file() and core.is_file(), "Team guide lost the Antislop UI dependency"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
@pytest.mark.parametrize("before,changed", [(0o750, False), (0o640, False), (0o700, False), (0o700, True)])
def test_restore_matches_saved_mode(project, before, changed):
    helper = project / "team-check.sh"
    original = b"#!/bin/sh\nexit 0\n"
    helper.write_bytes(original)
    helper.chmod(0o750)
    snapshot = create_backup_snapshot(project, [helper.name], "team helper")
    assert snapshot.entries[0].mode == 0o750
    if changed:
        helper.write_bytes(b"# revised\n")
    helper.chmod(before)
    run(project, "backups", "restore", snapshot.id, "--dry-run")
    assert stat.S_IMODE(helper.stat().st_mode) == before
    run(project, "backups", "restore", snapshot.id)
    assert helper.read_bytes() == original
    assert stat.S_IMODE(helper.stat().st_mode) == 0o750
