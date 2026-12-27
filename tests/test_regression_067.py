"""Offline checks for ag-init 0.6.7 review regressions.

All projects live in pytest temporary directories. Damaged backups are previewed
only. Set AG_INIT_063_CLI to an absolute 0.6.3 executable to test actual old
state. Without it the tests simulate the missing field in current state.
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


UI = ".agents/skills/antislop-ui/SKILL.md"


@pytest.mark.parametrize("restore_first", [False, True], ids=["control", "restored"])
def test_independent_ui_survives_remigration_and_removal(root, restore_first):
    legacy(root)
    initial = (root / "AGENTS.md").read_bytes()
    if restore_first:
        snapshot = json.loads(run(root, "migrate", "--json"))["backup_id"]
        run(root, "backups", "restore", snapshot)
        assert (root / "AGENTS.md").read_bytes() == initial
        assert not (root / ".ag-init/state.json").exists()
        assert not (root / UI).exists()
    # A separate installation before the next migration, identical in both cases.
    standalone = root / UI
    standalone.parent.mkdir(parents=True, exist_ok=True)
    original = (root / ".codex/skills/antislop-ui/SKILL.md").read_bytes()
    standalone.write_bytes(original)
    run(root, "migrate")
    state = json.loads((root / ".ag-init/state.json").read_bytes())
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert standalone.is_file(), f"Independent UI removed, managed={UI in state['managed_files']}"
    assert standalone.read_bytes() == original
    assert UI not in state["managed_files"]
    assert (root / ".agents/skills/antislop/SKILL.md").is_file()


def test_inconsistent_snapshot_cannot_schedule_instruction_deletion(root):
    doc = root / "AGENTS.md"
    doc.write_text("Team instructions\n", encoding="utf-8", newline="\n")
    run(root, "--codex", "--skip-upstream")
    current = doc.read_bytes()
    manifest = next((root / ".ag-init-backups").glob("*/manifest.json"))
    data = json.loads(manifest.read_bytes())
    item = next(e for e in data["entries"] if e["rel_path"] == "AGENTS.md")
    assert item["existed"] is True and item["sha256"] and item["backup_file"]
    assert (manifest.parent / item["backup_file"]).read_bytes() == b"Team instructions\n"
    item["existed"] = False
    manifest.write_text(json.dumps(data), encoding="utf-8")
    preview = CliRunner().invoke(app, ["backups", "preview", manifest.parent.name, "--json", "-p", str(root)])
    assert doc.read_bytes() == current
    if preview.exit_code == 0:
        assert "AGENTS.md" not in set(json.loads(preview.output)["remove"]), "Deletion despite saved bytes"
    assert preview.exit_code in (1, 3) and isinstance(preview.exception, SystemExit)
    run(root, "backups", "restore", manifest.parent.name, "--dry-run", allowed=(1, 3))


@pytest.mark.parametrize(
    "first",
    [(), ("migrate",), ("update", "--profile", "lite", "--skip-upstream"), ("packages", "remove", "antislop-ai")],
    ids=["direct", "migrate", "profile", "remove"],
)
def test_unknown_hook_ownership_still_warns_on_disable(root, first):
    args = ("--codex", "--codex-hooks", "--skip-upstream")
    if os.environ.get("AG_INIT_063_CLI"):
        historical(root, "AG_INIT_063_CLI", *args)
    else:
        run(root, *args)
        state = root / ".ag-init/state.json"
        data = json.loads(state.read_bytes())
        data.pop("codex_hook_registration_owned", None)
        state.write_text(json.dumps(data), encoding="utf-8")
    shutil.move(str(root / ".ag-init-backups"), str(root.parent / "held-history"))
    hooks = root / ".codex/hooks.json"
    assert b"ag_init_guard.py" in hooks.read_bytes()
    if first:
        run(root, *first)
    msg = run(root, "update", "--no-codex-hooks", "--skip-upstream", allowed=(0, 2))
    if hooks.exists() and b"ag_init_guard.py" in hooks.read_bytes():
        assert (root / ".codex/hooks/ag_init_guard.py").is_file()
        assert "remains registered" in " ".join(msg.split()), "Guard retained without actionable warning"


@pytest.mark.parametrize("opts", [("--dry-run",), ()], ids=["preview", "apply"])
def test_retained_team_skill_references_antislop_ui(root, opts):
    from conftest import seed_legacy_antislop

    run(root, "--codex", "--skip-upstream")
    seed_legacy_antislop(root)
    assert (root / UI).is_file()
    wrapper = root / ".agents/skills/team-review/SKILL.md"
    wrapper.parent.mkdir()
    wrapper.write_text(
        "---\nname: team-review\ndescription: Team checks\n---\n"
        f"Follow the instructions at `{UI}`.\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["packages", "remove", "antislop-ai", *opts, "-p", str(root)])
    assert wrapper.is_file() and (root / UI).is_file(), "Retained skill has a broken reference"
    assert result.exit_code == 2 and isinstance(result.exception, SystemExit)
    assert "Removed package files cleanly" not in result.output
