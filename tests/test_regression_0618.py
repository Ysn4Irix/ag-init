"""Offline ag-init 0.6.18 regression checks.

Each test operates in a disposable project. Hook commands are JSON data.
Neither the launchers nor the guard script are executed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.adapters.codex import _parse_hook_command
from ag_init.cli import app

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


UV = "uv run --offline --no-project "
DIR = "--directory .codex/hooks "
SCRIPT = "python ag_init_guard.py"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("python3 " + GUARD, id="direct-control"),
        pytest.param("env -C vendor python3 check.py && python3 " + GUARD, id="and-list"),
        pytest.param("env -C vendor python3 check.py | python3 " + GUARD, id="pipe"),
        pytest.param('env -C vendor python3 "$PWD/' + GUARD + '"', id="pwd-control"),
        pytest.param(UV + "-p 3.12 " + DIR + SCRIPT, id="uv-short-first"),
        pytest.param(UV + "--python 3.12 " + DIR + SCRIPT, id="uv-long-first"),
        pytest.param("env -C .. python3 project/" + GUARD, id="from-parent"),
        pytest.param("env -C .. env -C project python3 " + GUARD, id="return-to-project"),
        pytest.param("env -C .codex env -C hooks " + SCRIPT, id="nested-control"),
    ],
)
def test_disable_keeps_post_tool_use_dependency(project, command):
    run(project, *INIT)
    vendor = project / "vendor"
    vendor.mkdir()
    (vendor / "check.py").write_bytes(b"# team check\n")
    hook, guard = project / HOOK, project / GUARD
    data = json.loads(hook.read_bytes())
    post = group(command)
    data["hooks"]["PostToolUse"] = [post]
    hook.write_text(json.dumps(data), encoding="utf-8")
    before = hook.read_bytes(), guard.read_bytes()
    preview = run(project, *OFF, "--dry-run", allowed=(0, 2))
    assert before == (hook.read_bytes(), guard.read_bytes())
    result = run(project, *OFF, allowed=(0, 2))
    assert result.exit_code == preview.exit_code
    assert json.loads(hook.read_bytes())["hooks"]["PostToolUse"] == [post]
    assert guard.is_file(), f"Surviving command lost its input: {command}"
    assert guard.read_bytes() == before[1]


@pytest.mark.parametrize("option", ["-p", "--python"])
def test_existing_pre_tool_use_is_not_duplicated(project, option):
    command = UV + DIR + option + " 3.12 " + SCRIPT
    hook = project / HOOK
    hook.parent.mkdir()
    existing = group(command)
    hook.write_text(json.dumps({"hooks": {"PreToolUse": [existing]}}), encoding="utf-8")
    run(project, *INIT)
    run(project, "update", "--codex-hooks", "--skip-upstream")
    assert (project / GUARD).is_file()
    groups = json.loads(hook.read_bytes())["hooks"]["PreToolUse"]
    assert groups == [existing]


def test_an_independent_sibling_does_not_block_cleanup(project):
    run(project, *INIT)
    other = project.parent / "sibling" / GUARD
    other.parent.mkdir(parents=True)
    other.write_bytes(b"# independent script\n")
    hook = project / HOOK
    data = json.loads(hook.read_bytes())
    post = group("env -C .. python3 sibling/" + GUARD)
    data["hooks"]["PostToolUse"] = [post]
    hook.write_text(json.dumps(data), encoding="utf-8")
    run(project, *OFF)
    assert json.loads(hook.read_bytes())["hooks"]["PostToolUse"] == [post]
    assert other.read_bytes() == b"# independent script\n"
    assert not (project / GUARD).exists()


def test_disable_idempotent_doctor_dangling_and_cleanup_after_removal(project):
    run(project, *INIT)
    hook, guard = project / HOOK, project / GUARD
    data = json.loads(hook.read_bytes())
    post = group("env -C vendor python3 check.py && python3 " + GUARD)
    data["hooks"]["PostToolUse"] = [post]
    hook.write_text(json.dumps(data), encoding="utf-8")
    orig_guard = guard.read_bytes()

    first = run(project, *OFF, allowed=(2,))
    second = run(project, *OFF, allowed=(2,))
    assert first.exit_code == second.exit_code == 2
    assert guard.read_bytes() == orig_guard

    guard.unlink()
    doc = run(project, "doctor", "--json", allowed=(0, 2, 3))
    findings = json.loads(doc.output)["findings"]
    assert any(f["code"] == "dangling_codex_hook" for f in findings), findings

    guard.write_bytes(orig_guard)
    after = json.loads(hook.read_bytes())
    after["hooks"].pop("PostToolUse")
    hook.write_text(json.dumps(after), encoding="utf-8")
    run(project, *OFF, allowed=(0,))
    assert not guard.exists()


def test_shell_parser_edge_cases(project):
    # Quoted operator stays inside the vendor command and does not split into a new command.
    quoted = _parse_hook_command(
        'env -C vendor python3 check.py --sep "&&" --file ' + GUARD,
        project_dir=project,
    )
    assert not quoted["references_managed"]
    assert not quoted["references_ambiguous"]

    # Unclosed quote referencing guard script is conservatively ambiguous, never invokes_managed.
    unclosed = _parse_hook_command(
        'env -C vendor python3 "check.py && python3 ' + GUARD,
        project_dir=project,
    )
    assert unclosed["parse_uncertain"]
    assert unclosed["references_ambiguous"]
    assert not unclosed["invokes_managed"]

    # Compound PreToolUse command does not claim to be the standalone managed invocation.
    compound = _parse_hook_command(
        "env -C vendor python3 check.py && python3 " + GUARD,
        project_dir=project,
    )
    assert compound["references_managed"]
    assert not compound["invokes_managed"]

    # `--` stops uv option parsing so `-p` after `--` is not consumed as a Python version flag.
    after_double_dash = _parse_hook_command(
        UV + DIR + "-- -p 3.12 " + SCRIPT,
        project_dir=project,
    )
    assert after_double_dash["references_managed"]
    assert not after_double_dash["invokes_managed"]

    # `--project` remains distinct from `--directory` when combined with `-p`.
    project_flag = _parse_hook_command(
        UV + "--directory vendor --project .codex/hooks -p 3.12 " + SCRIPT,
        project_dir=project,
    )
    assert not project_flag["references_managed"]
    assert not project_flag["invokes_managed"]
    assert not project_flag["references_ambiguous"]

    # `cd` before a sequential command marks later relative guard refs ambiguous.
    after_cd = _parse_hook_command("cd .codex/hooks && python3 ag_init_guard.py", project_dir=project)
    assert after_cd["references_ambiguous"]
    assert not after_cd["invokes_managed"]
