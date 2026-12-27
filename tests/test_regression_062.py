"""Independent ag-init 0.6.2 review regression cases plus extended matcher/version/ownership checks."""

from __future__ import annotations
from legacy_antislop_helpers import (
    copy_legacy_antislop_fixture as copy_bundled_skills,
    write_legacy_antislop_pointer as update_antislop_pointer,
)

import json
import re
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.config import load_project_state
from ag_init.fs_ops import EXIT_CONFLICT, EXIT_OK
from ag_init.runner import (
    copy_bundled_codex,
    get_bundled_agents_dir,
)
from conftest import LEGACY_ANTISLOP_FIXTURE_DIR as get_fixture_dir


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


def run(root: Path, *args: str, allowed: tuple[int, ...] = (0,)) -> str:
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    assert result.exit_code in allowed, (result.output, repr(result.exception))
    return result.output


def legacy(root: Path) -> None:
    copy_bundled_codex(root, strategy="merge")
    skills = root / ".codex/skills"
    copy_bundled_skills(skills)
    update_antislop_pointer(root / "AGENTS.md", skills)


def place_ui(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(get_fixture_dir / "antislop-ui/SKILL.md", path)


# Review test 1 (P0)
def test_preinstalled_antislop_ui_is_not_adopted_then_removed(root: Path) -> None:
    rel = ".agents/skills/antislop-ui/SKILL.md"
    ui = root / rel
    place_ui(ui)
    original = ui.read_bytes()
    run(root, "--codex", "--skip-upstream")
    assert rel not in load_project_state(root).managed_files
    run(root, "migrate", allowed=(0, 2))
    run(root, "packages", "remove", "antislop-ai", allowed=(0, 2))
    assert ui.is_file() and ui.read_bytes() == original, "Pre-existing UI skill was lost"


# Extra check for Finding 1: same sequence with clean-code and ag-kit
def test_preinstalled_clean_code_is_not_adopted_then_removed(root: Path) -> None:
    rel = ".agents/skills/clean-code/SKILL.md"
    cc = root / rel
    cc.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(get_bundled_agents_dir() / "skills/clean-code/SKILL.md", cc)
    original = cc.read_bytes()
    run(root, "--codex", "--skip-upstream")
    assert rel not in load_project_state(root).managed_files
    run(root, "migrate", allowed=(0, 2))
    run(root, "packages", "remove", "ag-kit", allowed=(0, 2))
    assert cc.is_file() and cc.read_bytes() == original, "Pre-existing clean-code skill was lost"


# Review test 2 (P0)
def test_antigravity_init_preserves_unowned_codex_hook(root: Path) -> None:
    path = root / ".codex/hooks.json"
    path.parent.mkdir()
    command = {"type": "command", "command": "python .codex/hooks/ag_init_guard.py", "timeout": 10}
    group = {"matcher": "MyTool", "hooks": [command]}
    original = {"hooks": {"PreToolUse": [group]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    run(root, "--runtime", "antigravity", "--skip-upstream")
    assert json.loads(path.read_text(encoding="utf-8")) == original


# Extra check for Finding 2: changing only the parent matcher of a managed hook preserves it & flags conflict
def test_managed_hook_with_custom_matcher_is_preserved_on_disable(root: Path) -> None:
    run(root, "--codex", "--skip-upstream", "--codex-hooks")
    hooks_path = root / ".codex/hooks.json"
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"][0]["matcher"] = "CustomShellOnly"
    hooks_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    run(root, "update", "--skip-upstream", "--no-codex-hooks", allowed=(EXIT_CONFLICT,))
    after = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert after["hooks"]["PreToolUse"][0]["matcher"] == "CustomShellOnly"
    assert "ag_init_guard.py" in json.dumps(after)
    assert (root / ".codex/hooks/ag_init_guard.py").is_file()


# Review test 3 (High)
def test_unresolved_pointer_does_not_break_other_antislop_links(root: Path) -> None:
    legacy(root)
    shutil.rmtree(root / ".codex/skills/antislop-code")
    doc = root / "AGENTS.md"

    def working() -> set[str]:
        paths = re.findall(
            r"`(\.(?:codex|agents)/skills/antislop[\w.-]*/SKILL\.md)`",
            doc.read_text(encoding="utf-8"),
        )
        return {Path(p).parent.name for p in paths if (root / p).is_file()}

    before = working()
    assert len(before) == 5
    run(root, "migrate", allowed=(EXIT_CONFLICT,))
    assert before <= working(), "Migration broke references that worked before the conflict"


# Review test 4 (High)
def test_conflict_keeps_skill_and_local_dependencies_together(root: Path) -> None:
    for prefix in (".agents", ".codex"):
        doc = root / prefix / "skills/one/SKILL.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(
            f"---\nname: one\ndescription: {prefix} version\n---\nRead ./references/local.md\n",
            encoding="utf-8",
        )
    ref = root / ".codex/skills/one/references/local.md"
    ref.parent.mkdir()
    ref.write_text("Legacy-only reference", encoding="utf-8")
    run(root, "migrate", allowed=(EXIT_CONFLICT,))
    assert ref.is_file(), "The retained legacy skill lost its local dependency"


# Review test 5 (High)
def test_migrate_respects_previous_ag_kit_removal(root: Path) -> None:
    legacy(root)
    run(root, "migrate")
    # Extra Finding 5 check: legacy .codex/VERSION preserved immediately after migration!
    assert load_project_state(root).packages["ag-kit"].version == "2026.8.31"
    run(root, "packages", "remove", "ag-kit")
    assert "ag-kit" not in load_project_state(root).packages
    assert not list(root.glob(".agents/agent/*.md"))
    run(root, "migrate", allowed=(EXIT_OK, EXIT_CONFLICT))
    assert "ag-kit" not in load_project_state(root).packages
    assert not list(root.glob(".agents/agent/*.md"))


# Review test 6 (High)
def test_migrate_does_not_restore_intentionally_deleted_workflow(root: Path) -> None:
    legacy(root)
    run(root, "migrate")
    workflow = root / ".agents/workflows/plan.md"
    workflow.unlink()
    run(root, "migrate", allowed=(EXIT_OK, EXIT_CONFLICT))
    assert not workflow.exists(), "Stale legacy copy overrode a managed local deletion"


# Review test 7 (Medium)
def test_partial_antislop_install_does_not_claim_six_skills(root: Path) -> None:
    place_ui(root / ".codex/skills/antislop-ui/SKILL.md")
    run(root, "migrate", allowed=(EXIT_OK, EXIT_CONFLICT))
    state = load_project_state(root)
    if "antislop-ai" in state.packages:
        actual = {
            p.parent.name
            for location in (".codex", ".agents")
            for p in root.glob(f"{location}/skills/antislop*/SKILL.md")
        }
        assert set(state.packages["antislop-ai"].skills) <= actual
