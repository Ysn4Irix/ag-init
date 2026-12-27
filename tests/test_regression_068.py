"""Offline ag-init 0.6.8 regression checks for disposable projects.

All damaged-history cases alter only temporary files after a valid restore.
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

from ag_init import fs_ops as fs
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


@pytest.mark.parametrize("damage", ["intact", "missing", "changed"])
def test_restore_still_invalidates_old_ownership(root, damage):
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)
    bid = json.loads(run(root, "migrate", "--json").output)["backup_id"]
    run(root, "backups", "restore", bid)
    assert not (root / UI).exists()
    assert not (root / ".ag-init/state.json").exists()
    manifest = next(
        m
        for m in (root / ".ag-init-backups").glob("*/manifest.json")
        if json.loads(m.read_bytes())["reason"] == f"restore:{bid}"
    )
    saved = manifest.parent / "files/AGENTS.md"
    assert saved.is_file()
    if damage == "missing":
        saved.unlink()
    elif damage == "changed":
        saved.write_bytes(saved.read_bytes() + b"\n")
    independent = root / UI
    independent.parent.mkdir(parents=True, exist_ok=True)
    original = (skills / "antislop-ui/SKILL.md").read_bytes()
    independent.write_bytes(original)
    migration = run(root, "migrate", "--json", allowed=(0, 2))
    if migration.exit_code == 0:
        owned = UI in json.loads((root / ".ag-init/state.json").read_bytes())["managed_files"]
        run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
        assert independent.is_file(), f"Independent file removed, managed={owned}"
        assert not owned
    assert independent.read_bytes() == original


@pytest.mark.parametrize("fail", [False, True], ids=["normal", "final-write-fails"])
def test_snapshot_completion_is_part_of_apply(root, monkeypatch, fail):
    doc = root / "AGENTS.md"
    doc.write_bytes(b"original")
    added = root / "extra.md"
    plan = fs.ChangePlan(
        root=root,
        reason="update",
        entries=[
            fs.PlanEntry(rel_path=doc.name, action="update", content=b"changed"),
            fs.PlanEntry(rel_path=added.name, action="add", content=b"added"),
        ],
    )
    original_mark = fs._mark_snapshot_status

    def mark(snapshot, status):
        if fail and status == "completed":
            raise OSError("simulated completion write failure")
        original_mark(snapshot, status)

    monkeypatch.setattr(fs, "_mark_snapshot_status", mark)
    report = fs.apply_plan(plan)
    status = json.loads((report.backup_path / "manifest.json").read_bytes())["status"]
    if fail:
        assert report.error and report.rolled_back and status == "rolled_back"
        assert doc.read_bytes() == b"original" and not added.exists()
    else:
        assert not report.error and status == "completed"
        assert doc.read_bytes() == b"changed" and added.read_bytes() == b"added"


@pytest.mark.parametrize(
    "command",
    [("backups", "list", "--json"), ("status", "--json"), ("update", "--skip-upstream", "--dry-run")],
    ids=["list", "status", "update"],
)
def test_unreadable_historical_payload_is_isolated(root, monkeypatch, command):
    run(root, "--codex", "--skip-upstream")
    run(root, "update", "--skip-upstream", "--profile", "lite")
    blocked = next((root / ".ag-init-backups").glob("*/files/AGENTS.md"))
    real_hash = fs.sha256_file

    def restricted(path):
        if Path(path).resolve() == blocked.resolve():
            raise PermissionError("unreadable saved AGENTS.md")
        return real_hash(path)

    monkeypatch.setattr(fs, "sha256_file", restricted)
    result = run(root, *command, allowed=(0, 2) if command[0] == "update" else (0,))
    if command[0] == "backups":
        items = json.loads(result.output)
        assert any(item["restorable"] for item in items)
        assert not any(item["restorable"] and item["id"] == blocked.parents[1].name for item in items)
    elif command[0] == "status":
        assert json.loads(result.output)["backups"]["restorable_count"] >= 1


@pytest.mark.parametrize(
    "ref",
    [None, "../antislop-ui/SKILL.md", UI],
    ids=["no-dependent", "relative-link", "root-link"],
)
def test_antislop_removal_keeps_retained_ui_usable(root, ref):
    from conftest import seed_legacy_antislop

    run(root, "--codex", "--skip-upstream")
    seed_legacy_antislop(root)
    team = root / ".agents/skills/team-review/SKILL.md"
    if ref:
        team.parent.mkdir()
        team.write_text(
            "---\nname: team-review\ndescription: Team checks\n---\n"
            f"Follow [UI instructions]({ref}).\n",
            encoding="utf-8",
        )
        if ref.startswith(".."):
            assert (team.parent / ref).resolve() == root / UI
    args = ("packages", "remove", "antislop-ai")
    preview = run(root, *args, "--dry-run", allowed=(0, 2))
    assert (root / UI).exists() and (root / CORE).exists()
    applied = run(root, *args, allowed=(0, 2))
    if ref:
        assert team.is_file() and (root / UI).is_file(), "Retained skill lost its link target"
        assert (root / CORE).is_file(), "Retained Antislop UI requires the core"
        assert preview.exit_code == applied.exit_code == 2
    else:
        assert preview.exit_code == applied.exit_code == 0
        assert not (root / UI).exists() and not (root / CORE).exists()
