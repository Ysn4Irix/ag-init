"""Offline review regression checks for ag-init 0.6.9.

Each case uses a temporary workspace. Only a valid snapshot is restored.
The permission test simulates a read error for one retained local skill.
"""

from __future__ import annotations
from legacy_antislop_helpers import (
    copy_legacy_antislop_fixture as copy_bundled_skills,
    write_legacy_antislop_pointer as update_antislop_pointer,
)

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.runner import copy_bundled_codex

UI = ".agents/skills/antislop-ui/SKILL.md"
CORE = ".agents/skills/antislop/SKILL.md"


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(key, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def run(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-450:])
    return result


@pytest.mark.parametrize("damage", ["payload", "invalid-json", "missing-manifest"])
def test_incomplete_restore_history_never_reclaims_independent_ui(root, damage):
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)
    bid = json.loads(run(root, "migrate", "--json").output)["backup_id"]
    run(root, "backups", "restore", bid)
    assert not (root / UI).exists() and not (root / ".ag-init/state.json").exists()
    manifest = next(
        m
        for m in (root / ".ag-init-backups").glob("*/manifest.json")
        if json.loads(m.read_bytes())["reason"] == f"restore:{bid}"
    )
    assert (manifest.parent / "files/AGENTS.md").is_file()
    if damage == "payload":
        (manifest.parent / "files/AGENTS.md").unlink()
    elif damage == "invalid-json":
        manifest.write_text("{", encoding="utf-8")
    else:
        manifest.unlink()
    standalone = root / UI
    standalone.parent.mkdir(exist_ok=True, parents=True)
    original = (skills / "antislop-ui/SKILL.md").read_bytes()
    standalone.write_bytes(original)
    result = run(root, "migrate", "--json", allowed=(0, 2, 3))
    if result.exit_code == 0:
        managed = UI in json.loads((root / ".ag-init/state.json").read_bytes())["managed_files"]
        run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
        assert standalone.is_file(), f"Independent file removed, managed={managed}"
        assert not managed
    assert standalone.read_bytes() == original


def write_skill(path, name, body):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Team workflow\n---\n{body}\n", encoding="utf-8")


def install_team(root, *, declared, linked):
    source = "custom_skills/team-review"
    write_skill(
        root / source / "SKILL.md",
        "team-review",
        "Follow [UI](../antislop-ui/SKILL.md)." if linked else "Use the registered UI dependency.",
    )
    pkgs = {
        "team-review": dict(
            source_type="local_skill",
            source=source,
            version="1.0.0",
            runtimes=["codex"],
            destination=".agents/skills/team-review",
            skills=["team-review"],
            dependencies=["antislop-ai"] if declared else [],
        )
    }
    if declared:
        pkgs["antislop-ai"] = dict(
            source_type="local_skill",
            source=".agents/skills",
            version="3.2.21",
            runtimes=["codex"],
            destination=".agents/skills",
            skills=["antislop", "antislop-ui"],
        )
    (root / ".ag-init/packages.yaml").write_text(
        json.dumps({"schema_version": 1, "packages": pkgs}), encoding="utf-8"
    )
    run(root, "packages", "install", "team-review", "--skip-upstream")
    team = root / ".agents/skills/team-review/SKILL.md"
    assert team.is_file()
    return team


def remove(root, *targets):
    args = ("packages", "remove", *targets)
    preview = run(root, *args, "--dry-run", allowed=(0, 2, 3))
    assert (root / UI).is_file() and (root / CORE).is_file()
    applied = run(root, *args, allowed=(0, 2, 3))
    return preview.exit_code, applied.exit_code


@pytest.mark.parametrize("together", [False, True], ids=["keep-dependent", "remove-both"])
def test_explicit_package_dependency(root, together):
    from conftest import seed_legacy_antislop

    run(root, "--codex", "--skip-upstream")
    seed_legacy_antislop(root)
    team = install_team(root, declared=True, linked=False)
    targets = ("team-review", "antislop-ai") if together else ("antislop-ai",)
    codes = remove(root, *targets)
    update = run(root, "update", "--skip-upstream", allowed=(0, 2, 3))
    assert update.exit_code == 0, (codes, update.output[-240:])
    if together:
        assert codes == (0, 0) and not team.exists() and not (root / UI).exists()
    else:
        assert all(codes) and team.is_file() and (root / UI).is_file()


@pytest.mark.parametrize("variant", ["direct", "chain", "edited", "unreadable"])
def test_retained_skills_keep_ui_and_core(root, monkeypatch, variant):
    from conftest import seed_legacy_antislop

    run(root, "--codex", "--skip-upstream")
    seed_legacy_antislop(root)
    targets = ["antislop-ai"]
    wrapper = root / ".agents/skills/project-review/SKILL.md"
    if variant == "chain":
        team = install_team(root, declared=False, linked=True)
        targets.insert(0, "team-review")
        write_skill(wrapper, "project-review", "Read [team](../team-review/SKILL.md).")
    elif variant == "edited":
        with (root / UI).open("a", encoding="utf-8") as stream:
            stream.write("\n## Team convention\nUse wide touch targets.\n")
    else:
        write_skill(wrapper, "project-review", "Follow [UI](../antislop-ui/SKILL.md).")
    original = (root / UI).read_bytes()
    if variant == "unreadable":
        real_read = Path.read_text

        def restricted(path, *args, **kwargs):
            if path == wrapper:
                raise PermissionError("unreadable team skill")
            return real_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", restricted)
    codes = remove(root, *targets)
    if variant == "chain":
        assert team.is_file()
    assert (root / UI).is_file(), f"Retained skill lost Antislop UI, exits={codes}"
    assert (root / UI).read_bytes() == original
    assert (root / CORE).is_file(), f"Retained UI lost its required core, exits={codes}"
    assert all(codes)
