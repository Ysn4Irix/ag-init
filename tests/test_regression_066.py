"""Offline ag-init 0.6.6 review regression cases. All projects are temporary.

For exact historical fixtures, optionally set AG_INIT_061_CLI and AG_INIT_063_CLI
to absolute paths of the older executables. The default uses local simulations.
Only a dry run is used for the malformed restore.
"""

from __future__ import annotations
from legacy_antislop_helpers import (
    copy_legacy_antislop_fixture as copy_bundled_skills,
    write_legacy_antislop_pointer as update_antislop_pointer,
)

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.runner import (
    copy_bundled_codex,
    rewrite_codex_references,
)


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
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code in allowed, (result.exit_code, result.output[-650:])
    return result.output


def historical(root, variable, *args):
    exe = Path(os.environ[variable])
    assert exe.is_absolute() and exe.is_file()
    subprocess.run([str(exe), *args, "-p", str(root)], check=True)


def legacy(root):
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)


def manifest(root, data):
    path = root / ".ag-init-backups/damaged/manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_restore_rejects_null_existence_before_planning_removal(root):
    target = root / "AGENTS.md"
    target.write_text("Keep project instructions", encoding="utf-8")
    manifest(root, {"entries": [{"rel_path": "AGENTS.md", "existed": None}]})
    run(root, "backups", "restore", "damaged", "--dry-run", allowed=(1, 3))
    assert target.read_text(encoding="utf-8") == "Keep project instructions"


def test_bad_entry_does_not_hide_valid_backups(root):
    run(root, "--codex", "--skip-upstream")
    manifest(root, {"entries": [None]})
    items = json.loads(run(root, "backups", "list", "--json"))
    assert any(item["restorable"] and item["id"] != "damaged" for item in items)
    assert not any(item["restorable"] and item["id"] == "damaged" for item in items)


def test_custom_antislop_bullet_survives_removal(root):
    legacy(root)
    run(root, "migrate")
    doc = root / "AGENTS.md"
    marker = "<!-- antislop:end -->"
    requirement = "Enforce our 44px minimum target size on mobile"
    line = f"- {requirement}: `.agents/skills/antislop-ui/SKILL.md`"
    original = doc.read_text(encoding="utf-8")
    assert marker in original
    doc.write_text(original.replace(marker, line + "\n" + marker), encoding="utf-8")
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert requirement in doc.read_text(encoding="utf-8")


@pytest.mark.parametrize("first", [("migrate",), ("packages", "remove", "antislop-ai")])
def test_older_hook_ownership_survives_first_state_writer(root, first):
    args = ("--codex", "--codex-hooks", "--skip-upstream")
    if os.environ.get("AG_INIT_063_CLI"):
        historical(root, "AG_INIT_063_CLI", *args)
    else:
        run(root, *args)
        state = root / ".ag-init/state.json"
        data = json.loads(state.read_bytes())
        data.pop("codex_hook_registration_owned", None)
        state.write_text(json.dumps(data), encoding="utf-8")
    hooks = root / ".codex/hooks.json"
    assert b"ag_init_guard.py" in hooks.read_bytes()
    run(root, *first)
    run(root, "update", "--no-codex-hooks", "--skip-upstream")
    assert not hooks.exists() or b"ag_init_guard.py" not in hooks.read_bytes()


@pytest.mark.parametrize("opts", [("--dry-run",), ()])
def test_retained_dependency_conflict_propagates_to_exit_code(root, opts):
    run(root, "--codex", "--skip-upstream")
    wrapper = root / ".agents/skills/codex/local-plan/SKILL.md"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(
        "---\nname: local-plan\ndescription: Local planning\n---\n"
        "Read .agents/workflows/plan.md before planning.\n",
        encoding="utf-8",
    )
    out = run(root, "packages", "remove", "ag-kit", *opts, allowed=(2,))
    assert (root / ".agents/workflows/plan.md").exists()
    assert "Removed package files cleanly" not in out


def test_partial_legacy_state_without_history_reports_unresolved_paths(root):
    legacy(root)
    doc = root / ".agents/skills/clean-code/SKILL.md"
    if os.environ.get("AG_INIT_061_CLI"):
        historical(root, "AG_INIT_061_CLI", "migrate")
    else:
        run(root, "migrate")
        (root / ".ag-init/state.json").unlink()
        doc.write_text(rewrite_codex_references(doc.read_text(encoding="utf-8")), encoding="utf-8")
    run(root, "update", "--skip-upstream", allowed=(0, 2))
    assert (root / ".ag-init/state.json").exists()
    shutil.move(root / ".ag-init-backups", root.parent / "unavailable")
    result = json.loads(run(root, "migrate", "--json", allowed=(0, 2)))
    stale = ".codex/skills/frontend-design/scripts/ux_audit.py" in doc.read_text(encoding="utf-8")
    assert not stale or result["warnings"] or result["conflicts"], "Partial state hid unresolved legacy paths"
