"""Independent offline regression checks for ag-init 0.6.3 plus 0.6.1 recovery test."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.config import load_project_state
from ag_init.fs_ops import EXIT_OK
from ag_init.runner import (
    copy_bundled_agents,
    copy_bundled_codex,
    copy_bundled_skills,
    rewrite_codex_references,
    update_antislop_pointer,
)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(key, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def run(project: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> None:
    result = CliRunner().invoke(app, [*args, "-p", str(project)])
    assert result.exit_code in allowed, (result.output, repr(result.exception))


def migrate_legacy(root: Path) -> None:
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)
    run(root, "migrate")


# Finding 1 (High)
@pytest.mark.parametrize("rel", [".codex/agents/debugger.toml", ".agents/skills/ag-plan/SKILL.md"])
def test_matching_preexisting_artifact_stays_user_owned(root: Path, rel: str) -> None:
    donor = root.parent / "donor"
    donor.mkdir()
    run(donor, "--codex", "--skip-upstream")
    dest = root / rel
    dest.parent.mkdir(parents=True)
    shutil.copyfile(donor / rel, dest)
    before = dest.read_bytes()
    run(root, "--codex", "--skip-upstream")
    assert rel not in load_project_state(root).managed_files
    run(root, "migrate", allowed=(0, 2))
    run(root, "packages", "remove", "ag-kit", allowed=(0, 2))
    assert dest.is_file() and dest.read_bytes() == before, "Migration adopted a pre-existing file"


# Finding 2 (High)
def test_unowned_hook_entry_survives_enable_disable(root: Path) -> None:
    donor = root.parent / "donor"
    donor.mkdir()
    run(donor, "--codex", "--codex-hooks", "--skip-upstream")
    hooks = root / ".codex/hooks.json"
    hooks.parent.mkdir()
    shutil.copyfile(donor / ".codex/hooks.json", hooks)
    original = json.loads(hooks.read_text(encoding="utf-8"))
    run(root, "--codex", "--codex-hooks", "--skip-upstream", allowed=(0, 2))
    run(root, "update", "--no-codex-hooks", "--skip-upstream", allowed=(0, 2))
    assert hooks.is_file() and json.loads(hooks.read_text(encoding="utf-8")) == original


def switch_runtime(root: Path) -> None:
    run(root, "--codex", "--codex-hooks", "--skip-upstream")
    run(root, "update", "--runtime", "antigravity", "--no-codex-hooks", "--skip-upstream")


# Finding 3 (High)
def test_switch_runtime_removes_disabled_hook_registration(root: Path) -> None:
    switch_runtime(root)
    hooks = root / ".codex/hooks.json"
    assert not hooks.exists() or "ag_init_guard.py" not in hooks.read_text(encoding="utf-8")


def test_switch_runtime_removes_managed_codex_instructions(root: Path) -> None:
    switch_runtime(root)
    assert not list(root.glob(".codex/agents/*.toml"))
    assert "<!-- ag-init:runtime:codex:start -->" not in (root / "AGENTS.md").read_text(encoding="utf-8")


# Finding 4 (High): Recovery of a 0.6.1-migrated project (config exists with codex, NO state.json, stale script ref)
def test_061_migrated_project_recovery_translates_refs_and_clears_update_conflicts(root: Path) -> None:
    # Build a 0.6.1-like post-migration workspace: config.yaml with codex, NO state.json,
    # real generated .codex/agents/debugger.toml present, and stale .codex/ ref in clean-code/SKILL.md
    donor = root.parent / "donor061"
    donor.mkdir()
    run(donor, "--codex", "--skip-upstream")
    copy_bundled_agents(root)
    copy_bundled_skills(root / ".agents" / "skills")
    (root / ".codex" / "agents").mkdir(parents=True)
    shutil.copyfile(donor / ".codex" / "agents" / "debugger.toml", root / ".codex" / "agents" / "debugger.toml")
    (root / ".ag-init").mkdir(parents=True)
    (root / ".ag-init" / "config.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "runtimes": ["codex"], "profile": "full"}, sort_keys=False),
        encoding="utf-8",
    )
    cc = root / ".agents" / "skills" / "clean-code" / "SKILL.md"
    cc.write_text(rewrite_codex_references(cc.read_text(encoding="utf-8")), encoding="utf-8")
    assert ".codex/skills/frontend-design/scripts/ux_audit.py" in cc.read_text(encoding="utf-8")
    assert not (root / ".ag-init" / "state.json").exists()

    run(root, "migrate")
    assert (root / ".ag-init" / "state.json").is_file()
    assert ".codex/skills/frontend-design/scripts/ux_audit.py" not in cc.read_text(encoding="utf-8")
    run(root, "update", "--skip-upstream")
    run(root, "update", "--skip-upstream")


# Finding 5 (Medium)
def test_pre_063_managed_deletion_survives_migration(root: Path) -> None:
    migrate_legacy(root)
    path = root / ".ag-init/state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state.pop("imported_legacy_paths", None)
    rel = ".agents/workflows/plan.md"
    assert rel in state["managed_files"]
    path.write_text(json.dumps(state), encoding="utf-8")
    (root / rel).unlink()
    run(root, "migrate", allowed=(0, 2))
    assert not (root / rel).exists(), "Old state still contains a baseline for this deleted file"


def test_migration_preserves_deleted_generated_skill(root: Path) -> None:
    migrate_legacy(root)
    rel = ".agents/skills/ag-plan/SKILL.md"
    assert rel in load_project_state(root).managed_files
    (root / rel).unlink()
    run(root, "migrate", allowed=(0, 2))
    assert not (root / rel).exists(), "A deleted managed wrapper was recreated"


# Finding 6 (Medium)
def test_antislop_removal_cleans_migrated_pointers(root: Path) -> None:
    migrate_legacy(root)
    document = root / "AGENTS.md"
    ref = ".agents/skills/antislop-ui/SKILL.md"
    assert ref in document.read_text(encoding="utf-8") and (root / ref).is_file()
    run(root, "packages", "remove", "antislop-ai")
    run(root, "update", "--skip-upstream")
    assert not (root / ref).exists()
    assert ref not in document.read_text(encoding="utf-8"), "Missing skill still advertised in AGENTS.md"
