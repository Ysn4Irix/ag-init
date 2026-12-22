"""Offline ag-init 0.6.17 regression checks.

Each test operates in a disposable project. Hook commands are JSON data.
Neither the launchers nor the guard script are executed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.workspace import _resolve_local_markdown_refs

HOOK = ".codex/hooks.json"
GUARD = ".codex/hooks/ag_init_guard.py"
INIT = ("--runtime", "antigravity,codex", "--codex-hooks", "--skip-upstream")
OFF = ("update", "--no-codex-hooks", "--skip-upstream")


def run(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-650:])
    return result


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "project"
    root.mkdir()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.chdir(root)
    return root


def group(command):
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}


@pytest.mark.parametrize(
    "launcher",
    [
        "python3 vendor/",
        "env -C vendor python3 ",
        "uv run --directory vendor python ",
    ],
)
def test_install_distinguishes_same_relative_path_in_another_directory(project, launcher):
    vendor = project / "vendor" / GUARD
    vendor.parent.mkdir(parents=True)
    vendor.write_bytes(b"# independent vendor check\n")
    hook = project / HOOK
    hook.parent.mkdir()
    team = group(launcher + GUARD)
    hook.write_text(json.dumps({"hooks": {"PreToolUse": [team]}}), encoding="utf-8")
    run(project, *INIT)
    run(project, "update", "--codex-hooks", "--skip-upstream")
    groups = json.loads(hook.read_bytes())["hooks"]["PreToolUse"]
    assert team in groups
    assert vendor.read_bytes() == b"# independent vendor check\n"
    commands = [h["command"] for g in groups for h in g["hooks"]]
    assert commands.count("python " + GUARD) == 1, commands
    assert (project / GUARD).is_file()


@pytest.mark.parametrize(
    "command",
    [
        "python3 " + GUARD,
        "env -C .codex/hooks python3 ag_init_guard.py",
        "uv run --directory .codex/hooks python ag_init_guard.py",
        "env -C .codex python3 hooks/ag_init_guard.py",
    ],
)
def test_disable_keeps_the_actual_post_tool_use_target(project, command):
    run(project, *INIT)
    hook, guard = project / HOOK, project / GUARD
    data = json.loads(hook.read_bytes())
    post = group(command)
    data["hooks"]["PostToolUse"] = [post]
    hook.write_text(json.dumps(data), encoding="utf-8")
    before = hook.read_bytes(), guard.read_bytes()
    preview = run(project, *OFF, "--dry-run", allowed=(0, 2))
    assert before == (hook.read_bytes(), guard.read_bytes())
    result = run(project, *OFF, allowed=(0, 2))
    assert preview.exit_code == result.exit_code
    assert json.loads(hook.read_bytes())["hooks"]["PostToolUse"] == [post]
    assert guard.is_file(), f"Surviving command lost its input: {command}"
    assert guard.read_bytes() == before[1]


@pytest.mark.parametrize("launcher", ["env -C . python3 ", "uv run --directory . python "])
def test_current_directory_launcher_does_not_duplicate_guard(project, launcher):
    run(project, *INIT)
    hook = project / HOOK
    data = json.loads(hook.read_bytes())
    cmd = launcher + GUARD
    data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = cmd
    hook.write_text(json.dumps(data), encoding="utf-8")
    run(project, "update", "--codex-hooks", "--skip-upstream", allowed=(0, 2))
    groups = json.loads(hook.read_bytes())["hooks"]["PreToolUse"]
    assert [h["command"] for g in groups for h in g["hooks"]] == [cmd]


@pytest.mark.parametrize(
    "body,filename",
    [
        ('[guide](déploiement.md "Team docs")', "déploiement.md"),
        ("[guide][notes]\n\n[notes]: team%20guide.md#intro", "team guide.md"),
        ("[literal](team%2520guide.md)", "team%20guide.md"),
        ("`./team%20guide.md`", "team%20guide.md"),
    ],
)
def test_markdown_url_and_literal_filesystem_path(body, filename):
    folder = Path(".agents/skills/team")
    actual = _resolve_local_markdown_refs((folder / "SKILL.md").as_posix(), body)
    assert actual == {(folder / filename).as_posix()}
