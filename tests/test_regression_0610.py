"""Offline follow-up regression checks for ag-init 0.6.10.

All commands operate on temporary projects. The traversal test injects a
PermissionError at one directory so it also works when pytest runs as root.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app

UI = ".agents/skills/antislop-ui/SKILL.md"
CORE = ".agents/skills/antislop/SKILL.md"


def invoke(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-350:])
    return result


@pytest.fixture
def root(tmp_path, monkeypatch):
    from conftest import seed_legacy_antislop

    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    invoke(project, "--codex", "--skip-upstream")
    seed_legacy_antislop(project)
    return project


def skill(root, folder, name, body):
    file = root / folder / name / "SKILL.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"---\nname: {name}\ndescription: Team checks\n---\n{body}\n", encoding="utf-8")
    return file


def preview_apply(root, args):
    preview = invoke(root, *args, "--dry-run", allowed=(0, 1, 2, 3))
    applied = invoke(root, *args, allowed=(0, 1, 2, 3))
    return preview.exit_code, applied.exit_code


@pytest.mark.parametrize("name", ["ag-plan", "ag-deploy"])
def test_lite_keeps_linked_workflow_or_blocks_change(root, name):
    team = skill(root, ".agents/skills", "team-release", f"Follow [workflow](../{name}/SKILL.md).")
    linked = team.parent / ".." / name / "SKILL.md"
    assert linked.is_file()
    codes = preview_apply(root, ("update", "--profile", "lite", "--skip-upstream"))
    assert team.is_file() and linked.is_file(), f"Profile broke team-release link, exits={codes}"
    if name == "ag-plan":
        assert codes == (0, 0)


@pytest.mark.parametrize("folder", [".agents/skills", ".agents/skills/team", ".codex/skills"])
def test_antislop_core_survives_for_retained_ui(root, folder):
    original = root / UI
    retained = root / folder / "antislop-ui/SKILL.md"
    if retained != original:
        retained.parent.mkdir(parents=True, exist_ok=True)
        original.rename(retained)
    else:
        retained.write_bytes(retained.read_bytes() + b"\n")
    saved = retained.read_bytes()
    codes = preview_apply(root, ("packages", "remove", "antislop-ai"))
    assert retained.read_bytes() == saved
    assert (root / CORE).is_file(), f"Retained UI lost shared core, exits={codes}"
    assert all(codes)


@pytest.mark.parametrize("denied", [False, True], ids=["readable", "directory-denied"])
def test_incomplete_inventory_cannot_authorize_removal(root, monkeypatch, denied):
    team = skill(root, ".agents/skills", "team-review", "Read [UI](../antislop-ui/SKILL.md).")
    original = os.scandir
    seen = []

    def scan(path):
        if isinstance(path, (str, bytes, os.PathLike)) and Path(os.fsdecode(path)).resolve() == team.parent.resolve():
            seen.append(True)
            if denied:
                raise PermissionError(13, "directory denied", str(path))
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scan)
        codes = preview_apply(root, ("packages", "remove", "antislop-ai"))
    assert seen and team.is_file()
    assert (root / UI).is_file() and (root / CORE).is_file(), f"Lost linked UI, exits={codes}"
    assert all(codes)


@pytest.mark.parametrize("available", [True, False], ids=["installed", "missing-source"])
def test_doctor_reports_declared_but_uninstalled_local_dependency(root, available):
    def spec(name, deps):
        return dict(
            source_type="local_skill",
            source="custom_skills/" + name,
            destination=".agents/skills/" + name,
            dependencies=deps,
            runtimes=["codex"],
            skills=[name],
            version="1.0.0",
        )

    registry = root / ".ag-init/packages.yaml"
    packages = {"team-review": spec("team-review", []), "team-base": spec("team-base", [])}

    def save():
        registry.write_text(json.dumps({"schema_version": 1, "packages": packages}), encoding="utf-8")

    skill(root, "custom_skills", "team-review", "Use the team standards.")
    save()
    invoke(root, "packages", "install", "team-review", "--skip-upstream")
    packages["team-review"]["dependencies"] = ["team-base"]
    if available:
        skill(root, "custom_skills", "team-base", "Our team standards.")
    save()
    update = invoke(root, "update", "--skip-upstream", allowed=(0, 1, 2, 3))
    installed = json.loads((root / ".ag-init/state.json").read_bytes())["packages"]
    assert "team-review" in installed
    assert ("team-base" in installed) == available
    result = invoke(root, "doctor", "--json", allowed=(0, 1, 2, 3))
    data = json.loads(result.output)
    if available:
        assert update.exit_code == result.exit_code == 0 and data["healthy"]
    else:
        assert update.exit_code != 0
        assert not data["healthy"] and result.exit_code != 0, data
        assert any("team-base" in f["message"] for f in data["findings"])
