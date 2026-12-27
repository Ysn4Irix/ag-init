"""Independent regression checks for ag-init 0.6.4 review findings 1-5."""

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
from conftest import LEGACY_ANTISLOP_FIXTURE_DIR


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "CODEX_HOME"):
        monkeypatch.setenv(name, str(home))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def run(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> str:
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    assert result.exit_code in allowed, (result.output[-1400:], repr(result.exception))
    return result.output


def put(root: Path, rel: str, contents: str) -> Path:
    path = root / rel
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(contents, encoding="utf-8")
    return path


def legacy(root: Path) -> None:
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)


def migrated_061(root: Path) -> None:
    legacy(root)
    old_cli = os.environ.get("AG_INIT_061_CLI")
    if old_cli:
        assert Path(old_cli).is_absolute()
        subprocess.run([old_cli, "migrate", "-p", str(root)], check=True)
    else:
        run(root, "migrate")
        (root / ".ag-init/state.json").unlink()
        doc = root / ".agents/skills/clean-code/SKILL.md"
        doc.write_text(rewrite_codex_references(doc.read_text(encoding="utf-8")), encoding="utf-8")
    assert not (root / ".ag-init/state.json").exists()


# Finding 1 (High)
def test_custom_codex_role_is_not_evidence_of_061_import(root: Path) -> None:
    put(root, ".ag-init/config.yaml", "schema_version: 1\nruntimes: [codex]\n")
    put(
        root,
        ".codex/agents/team.toml",
        'name = "team"\ndescription = "Project role"\ndeveloper_instructions = "Follow local rules."\n',
    )
    ui = root / ".agents/skills/antislop-ui/SKILL.md"
    ui.parent.mkdir(parents=True)
    shutil.copyfile(LEGACY_ANTISLOP_FIXTURE_DIR / "antislop-ui/SKILL.md", ui)
    original = ui.read_bytes()
    run(root, "migrate", allowed=(0, 2))
    state_path = root / ".ag-init/state.json"
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if "antislop-ai" in state["packages"]:
            run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert ui.is_file() and ui.read_bytes() == original, "Lost an independent UI skill"


# Finding 2 (High)
@pytest.mark.parametrize("origin", ["old_state", "current_migration"])
def test_disabled_installer_hook_is_unregistered(root: Path, origin: str) -> None:
    if origin == "old_state":
        run(root, "--codex", "--codex-hooks", "--skip-upstream")
        path = root / ".ag-init/state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state.pop("codex_hook_registration_owned", None)
        path.write_text(json.dumps(state), encoding="utf-8")
    else:
        put(root, ".ag-init/config.yaml", "schema_version: 1\nruntimes: [codex]\ncodex:\n  hooks: true\n")
        run(root, "migrate")
    hooks = root / ".codex/hooks.json"
    assert "ag_init_guard.py" in hooks.read_text(encoding="utf-8")
    run(root, "update", "--skip-upstream", "--no-codex-hooks")
    assert not hooks.exists() or "ag_init_guard.py" not in hooks.read_text(encoding="utf-8")


# Finding 3 (High)
def test_recovery_after_an_update_attempt(root: Path) -> None:
    migrated_061(root)
    run(root, "update", "--skip-upstream", allowed=(0, 2))
    run(root, "migrate")
    run(root, "update", "--skip-upstream")


# Finding 4 (High)
def test_recovered_roles_keep_their_sources_or_are_retired(root: Path) -> None:
    migrated_061(root)
    run(root, "migrate")
    run(root, "update", "--skip-upstream")
    run(root, "packages", "remove", "ag-kit", allowed=(0, 2))
    pairs = [
        (".codex/agents/debugger.toml", ".agents/agent/debugger.md"),
        (".agents/skills/ag-plan/SKILL.md", ".agents/workflows/plan.md"),
    ]
    broken = [
        wrapper
        for wrapper, source in pairs
        if (root / wrapper).is_file()
        and source in (root / wrapper).read_text(encoding="utf-8")
        and not (root / source).is_file()
    ]
    assert not broken, f"Dangling generated references: {broken}"


# Finding 5 (Medium)
def test_custom_project_instruction_inside_antislop_block_survives_removal(root: Path) -> None:
    legacy(root)
    run(root, "migrate")
    doc = root / "AGENTS.md"
    marker = "<!-- antislop:end -->"
    custom = "Use our project design tokens for every screen."
    text = doc.read_text(encoding="utf-8")
    assert marker in text
    doc.write_text(text.replace(marker, custom + "\n" + marker), encoding="utf-8")
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert custom in doc.read_text(encoding="utf-8")
    assert f"\n{marker}" in doc.read_text(encoding="utf-8")
