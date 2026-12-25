"""Offline ag-init 0.6.16 regression checks.

Only disposable projects are changed. Hook commands are inspected as data.
No invocation of env, uv or the generated guard is needed.
"""

from __future__ import annotations

import json
import shutil

import pytest
from typer.testing import CliRunner

from ag_init.cli import app

HOOK = ".codex/hooks.json"
GUARD = ".codex/hooks/ag_init_guard.py"
INIT = ("--runtime", "antigravity,codex", "--codex-hooks", "--skip-upstream")
OFF = ("update", "--no-codex-hooks", "--skip-upstream")


def run(root, *args, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "-p", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-600:])
    return res


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    parent = tmp_path_factory.mktemp("ag-review")
    home = parent / "home"
    home.mkdir()
    root = parent / "baseline"
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        for var in ("HOME", "USERPROFILE", "CODEX_HOME"):
            patch.setenv(var, str(home))
        patch.chdir(root)
        run(root, *INIT)
    return root


@pytest.fixture
def project(baseline, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(var, str(home))
    root = shutil.copytree(baseline, tmp_path / "example")
    monkeypatch.chdir(root)
    return root


def group(cmd):
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": cmd}]}


@pytest.mark.parametrize("operation", ["remove", "lite"])
@pytest.mark.parametrize("filename", ["guide.md", "déploiement.md", "team guide.md"])
def test_guide_target_is_a_local_filename(project, operation, filename):
    folder = project / ".agents/skills/team"
    folder.mkdir()
    href = filename.replace(" ", "%20")
    (folder / "SKILL.md").write_text(
        "---\nname: team\ndescription: Team checks\n---\nFollow [guide](" + href + ").\n",
        encoding="utf-8",
    )
    if operation == "remove":
        from conftest import seed_legacy_antislop

        seed_legacy_antislop(project)
        target = "antislop-ui"
        args = ("packages", "remove", "antislop-ai")
    else:
        target = "ag-deploy"
        args = ("update", "--profile", "lite", "--skip-upstream")
    (folder / filename).write_text(f"Use [instructions](../{target}/SKILL.md).", encoding="utf-8")
    required = folder.parent / target / "SKILL.md"
    assert required.is_file()
    preview = run(project, *args, "--dry-run", allowed=(0, 2))
    assert required.is_file()
    actual = run(project, *args, allowed=(0, 2))
    assert preview.exit_code == actual.exit_code
    assert (folder / filename).is_file()
    assert required.is_file(), f"Retained {filename} lost {target}"
    if operation == "lite":
        assert (required.parent / "agents/openai.yaml").is_file()
    else:
        assert (folder.parent / "antislop/SKILL.md").is_file()


@pytest.mark.parametrize("launcher", ["python3", "env python3", "uv run python"])
def test_wrapped_guard_is_not_duplicated(project, launcher):
    path = project / HOOK
    obj = json.loads(path.read_bytes())
    custom = launcher + " " + GUARD
    obj["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = custom
    path.write_text(json.dumps(obj), encoding="utf-8")
    run(project, "update", "--codex-hooks", "--skip-upstream", allowed=(0, 2))
    actual = json.loads(path.read_bytes())["hooks"]["PreToolUse"]
    commands = [h["command"] for item in actual for h in item["hooks"]]
    assert commands == [custom], "Duplicate guard invocations: " + repr(commands)


@pytest.mark.parametrize("separator", [" ", "="])
def test_disable_preserves_checker_input(project, separator):
    path = project / HOOK
    obj = json.loads(path.read_bytes())
    tools = project / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "check.py").write_text(
        "import argparse\nfrom pathlib import Path\np = argparse.ArgumentParser()\n"
        "p.add_argument('--file', type=Path)\np.parse_args().file.read_bytes()\n",
        encoding="utf-8",
    )
    post = group("python tools/check.py --file" + separator + GUARD)
    obj["hooks"]["PostToolUse"] = [post]
    path.write_text(json.dumps(obj), encoding="utf-8")
    before = (project / GUARD).read_bytes()
    preview = run(project, *OFF, "--dry-run", allowed=(0, 2))
    assert (project / GUARD).read_bytes() == before
    actual = run(project, *OFF, allowed=(0, 2))
    assert actual.exit_code == preview.exit_code
    assert json.loads(path.read_bytes())["hooks"]["PostToolUse"] == [post]
    assert (project / GUARD).is_file(), "User checker lost its input file"


@pytest.mark.parametrize("target", ["tools/ag_init_guard.py", '"$TOOLS/ag_init_guard.py"', GUARD])
def test_doctor_does_not_assume_independent_script_is_local_guard(project, monkeypatch, target):
    run(project, *OFF)
    assert not (project / GUARD).exists()
    tools = project / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "ag_init_guard.py").write_text("# Team helper\n", encoding="utf-8")
    monkeypatch.setenv("TOOLS", str(tools))
    data = {"hooks": {"PostToolUse": [group("python " + target)]}}
    (project / HOOK).write_text(json.dumps(data), encoding="utf-8")
    result = run(project, "doctor", "--json", allowed=(0, 2, 3))
    findings = json.loads(result.output)["findings"]
    errors = [f for f in findings if f["code"] == "dangling_codex_hook"]
    assert bool(errors) == (target == GUARD), findings
