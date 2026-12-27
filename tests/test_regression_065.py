"""Offline ag-init 0.6.5 review regression checks. All mutations use pytest temp directories.

AG_INIT_061_CLI and AG_INIT_063_CLI may point to absolute paths of historical
executables. Without them the corresponding cases model their file layouts.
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
    for key in ("HOME", "CODEX_HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def run(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    assert result.exit_code in allowed, (result.output[-800:], repr(result.exception))
    return result.output


def legacy(root):
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)


def test_manual_ui_reinstall_supersedes_old_migration(root):
    legacy(root)
    run(root, "migrate")
    ui = root / ".agents/skills/antislop-ui/SKILL.md"
    original = ui.read_bytes()
    run(root, "packages", "remove", "antislop-ai")
    assert not ui.exists()
    ui.parent.mkdir(parents=True, exist_ok=True)
    ui.write_bytes(original)
    run(root, "migrate", allowed=(0, 2))
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert ui.exists() and ui.read_bytes() == original, "An old snapshot claimed a later independent install"


def test_migration_cannot_reclaim_a_disabled_hook(root):
    config = root / ".ag-init/config.yaml"
    config.parent.mkdir()
    config.write_text("schema_version: 1\nruntimes: [codex]\ncodex:\n  hooks: true\n", encoding="utf-8")
    run(root, "migrate")
    hooks = root / ".codex/hooks.json"
    original = hooks.read_bytes()
    run(root, "update", "--skip-upstream", "--no-codex-hooks")
    assert not hooks.exists() or b"ag_init_guard.py" not in hooks.read_bytes()
    run(root, "migrate", allowed=(0, 2))
    hooks.parent.mkdir(parents=True, exist_ok=True)
    hooks.write_bytes(original)
    run(root, "update", "--skip-upstream", allowed=(0, 2))
    assert hooks.exists() and json.loads(hooks.read_bytes()) == json.loads(original)


def test_hook_upgrade_retains_ownership_through_profile_change(root):
    args = ["--codex", "--codex-hooks", "--skip-upstream"]
    if os.environ.get("AG_INIT_063_CLI"):
        subprocess.run([os.environ["AG_INIT_063_CLI"], *args, "-p", str(root)], check=True)
    else:
        run(root, *args)
        state = root / ".ag-init/state.json"
        data = json.loads(state.read_bytes())
        data.pop("codex_hook_registration_owned", None)
        state.write_text(json.dumps(data), encoding="utf-8")
    run(root, "update", "--skip-upstream", "--profile", "lite")
    run(root, "update", "--skip-upstream", "--no-codex-hooks")
    hooks = root / ".codex/hooks.json"
    assert not hooks.exists() or b"ag_init_guard.py" not in hooks.read_bytes()


def test_nested_workflow_keeps_its_source(root):
    wrapper = root / ".agents/skills/codex/ag-plan/SKILL.md"
    wrapper.parent.mkdir(parents=True)
    source = ".agents/workflows/plan.md"
    original = f"---\nname: ag-plan\ndescription: Project planner\n---\nRead {source} before planning.\n"
    wrapper.write_text(original, encoding="utf-8")
    run(root, "--codex", "--skip-upstream")
    assert (root / source).is_file()
    run(root, "packages", "remove", "ag-kit", allowed=(0, 2))
    assert wrapper.read_text(encoding="utf-8") == original
    assert (root / source).is_file(), "A retained nested workflow lost its source"


def test_keep_project_text_on_line_with_removed_skill_link(root):
    legacy(root)
    run(root, "migrate")
    doc = root / "AGENTS.md"
    marker = "<!-- antislop:end -->"
    custom = "Keep contrast at 4.5:1."
    line = custom + " Audit with `.agents/skills/antislop-ui/SKILL.md` during release."
    text = doc.read_text(encoding="utf-8")
    assert marker in text
    doc.write_text(text.replace(marker, line + "\n" + marker), encoding="utf-8")
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert custom in doc.read_text(encoding="utf-8")


def test_missing_backup_history_does_not_give_false_clean_migration(root):
    legacy(root)
    if os.environ.get("AG_INIT_061_CLI"):
        subprocess.run([os.environ["AG_INIT_061_CLI"], "migrate", "-p", str(root)], check=True)
    else:
        run(root, "migrate")
        (root / ".ag-init/state.json").unlink()
        skill = root / ".agents/skills/clean-code/SKILL.md"
        skill.write_text(rewrite_codex_references(skill.read_text(encoding="utf-8")), encoding="utf-8")
    shutil.move(root / ".ag-init-backups", root.parent / "history")
    summary = json.loads(run(root, "migrate", "--json", allowed=(0, 2)))
    skill = root / ".agents/skills/clean-code/SKILL.md"
    stale = ".codex/skills/frontend-design/scripts/ux_audit.py" in skill.read_text(encoding="utf-8")
    assert not stale or summary["conflicts"] or summary["warnings"], "Broken references were left without a diagnostic"


def test_invalid_manifest_shape_is_handled_without_a_traceback(root):
    run(root, "--codex", "--skip-upstream")
    path = root / ".ag-init-backups/incomplete/manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    result = CliRunner().invoke(app, ["migrate", "--dry-run", "-p", str(root)])
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(result.exception)
