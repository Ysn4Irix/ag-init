"""Regression tests covering all 6 findings from the ag-init 0.6.1 regression review."""

from __future__ import annotations
from legacy_antislop_helpers import (
    copy_legacy_antislop_fixture as copy_bundled_skills,
    write_legacy_antislop_pointer as update_antislop_pointer,
)

import json
import shutil
from pathlib import Path

import yaml
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.config import CONFIG_REL_PATH, load_project_config, load_project_state
from ag_init.fs_ops import (
    EXIT_CONFLICT,
    EXIT_OK,
    ChangePlan,
    PlanEntry,
    apply_plan,
)
from ag_init.runner import (
    copy_bundled_codex,
)

runner = CliRunner()


# Finding 1 (P0): Migration must not overwrite a custom workflow skill via duplicate plan mutations
def test_061_f1_migration_preserves_custom_ag_plan_skill_and_flags_conflict(tmp_path: Path):
    proj = tmp_path / "f1"
    (proj / ".codex" / "skills" / "ag-plan").mkdir(parents=True)
    (proj / ".codex" / "workflows").mkdir(parents=True)
    custom_md = "---\nname: ag-plan\ndescription: Local plan\n---\n# Project-only procedure\n"
    (proj / ".codex" / "skills" / "ag-plan" / "SKILL.md").write_text(custom_md, encoding="utf-8")
    (proj / ".codex" / "workflows" / "plan.md").write_text("# Plan\n", encoding="utf-8")

    # Dry run reports conflict and leaves target untouched
    dry = runner.invoke(app, ["migrate", "-p", str(proj), "--dry-run", "--json"])
    assert dry.exit_code == EXIT_CONFLICT
    assert not (proj / ".agents" / "skills" / "ag-plan" / "SKILL.md").exists()

    # Apply moves the custom file, never overwrites it with default wrapper, and exits 2
    res = runner.invoke(app, ["migrate", "-p", str(proj), "--json"])
    assert res.exit_code == EXIT_CONFLICT
    data = json.loads(res.stdout)
    assert data["add"].count(".agents/skills/ag-plan/SKILL.md") == 1
    assert (proj / ".agents" / "skills" / "ag-plan" / "SKILL.md").read_text(encoding="utf-8") == custom_md
    assert any(c["path"] == ".agents/skills/ag-plan/SKILL.md" for c in data["conflicts"])


def test_061_f1_apply_plan_coalesces_identical_and_rejects_conflicting_writes(tmp_path: Path):
    # Identical writes coalesce cleanly
    p_same = ChangePlan(
        root=tmp_path,
        reason="same",
        entries=[
            PlanEntry(rel_path="x.txt", action="add", content=b"abc"),
            PlanEntry(rel_path="./x.txt", action="add", content=b"abc"),
        ],
    )
    r_same = apply_plan(p_same)
    assert r_same.exit_code == EXIT_OK
    assert r_same.applied == ["x.txt"]

    # Conflicting writes rejected BEFORE any mutation/removal
    keep = tmp_path / "keep.txt"
    keep.write_bytes(b"stay")
    p_diff = ChangePlan(
        root=tmp_path,
        reason="diff",
        entries=[
            PlanEntry(rel_path="keep.txt", action="remove"),
            PlanEntry(rel_path="y.txt", action="add", content=b"one"),
            PlanEntry(rel_path="y.txt", action="add", content=b"two"),
        ],
    )
    r_diff = apply_plan(p_diff)
    assert r_diff.exit_code == EXIT_CONFLICT
    assert keep.read_bytes() == b"stay"
    assert not (tmp_path / "y.txt").exists()


# Finding 2 (P0): Disabling the guard preserves sibling hooks, separate groups, similar names, and flags modified guard
def test_061_f2_disable_hooks_preserves_siblings_similar_names_and_flags_modified_guard(tmp_path: Path):
    proj = tmp_path / "f2"
    assert runner.invoke(app, ["--path", str(proj), "--skip-upstream", "--codex", "--codex-hooks"]).exit_code == EXIT_OK

    hooks_path = proj / ".codex" / "hooks.json"
    hdata = json.loads(hooks_path.read_text(encoding="utf-8"))
    # Append sibling command into the exact same matcher group + similar filename in another group
    hdata["hooks"]["PreToolUse"][0]["hooks"].append(
        {"type": "command", "command": "python scripts/user_audit.py"}
    )
    hdata["hooks"]["PreToolUse"].append(
        {
            "matcher": "Bash",
            "hooks": [{"type": "command", "command": "python scripts/my_ag_init_guard.py", "timeout": 5}],
        }
    )
    hooks_path.write_text(json.dumps(hdata, indent=2) + "\n", encoding="utf-8")

    res = runner.invoke(app, ["update", "-p", str(proj), "--skip-upstream", "--no-codex-hooks"])
    assert res.exit_code == EXIT_OK, res.output
    assert hooks_path.is_file()
    after = json.loads(hooks_path.read_text(encoding="utf-8"))
    raw_after = json.dumps(after)
    assert "user_audit.py" in raw_after
    assert "my_ag_init_guard.py" in raw_after
    assert "python .codex/hooks/ag_init_guard.py" not in raw_after
    assert not (proj / ".codex" / "hooks" / "ag_init_guard.py").exists()

    # Modified guard must be preserved and flagged as conflict (exit 2), keeping guard script on disk
    proj2 = tmp_path / "f2_mod"
    assert runner.invoke(app, ["--path", str(proj2), "--skip-upstream", "--codex", "--codex-hooks"]).exit_code == EXIT_OK
    hooks2 = proj2 / ".codex" / "hooks.json"
    hd2 = json.loads(hooks2.read_text(encoding="utf-8"))
    hd2["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
    hooks2.write_text(json.dumps(hd2, indent=2) + "\n", encoding="utf-8")

    res2 = runner.invoke(app, ["update", "-p", str(proj2), "--skip-upstream", "--no-codex-hooks"])
    assert res2.exit_code == EXIT_CONFLICT
    assert "ag_init_guard.py" in hooks2.read_text(encoding="utf-8")
    assert (proj2 / ".codex" / "hooks" / "ag_init_guard.py").is_file()


# Finding 3 & Finding 4 (High): 0.5.0 migration records state baseline, enables update/lite/remove, and migrates scripts
def test_061_f3_f4_050_migration_lifecycle_and_script_paths(tmp_path: Path):
    base = tmp_path / "base050"
    base.mkdir()
    copy_bundled_codex(base, strategy="merge")
    copy_bundled_skills(base / ".codex" / "skills")
    update_antislop_pointer(base / "AGENTS.md", base / ".codex" / "skills")

    mig = runner.invoke(app, ["migrate", "-p", str(base)])
    assert mig.exit_code == EXIT_OK, mig.output
    assert (base / ".ag-init" / "state.json").is_file()

    # Finding 4: Scripts migrated & references resolve in .agents/
    assert (base / ".agents" / "scripts" / "auto_preview.py").is_file()
    assert (base / ".agents" / "scripts" / "verify_all.py").is_file()
    preview_md = (base / ".agents" / "workflows" / "preview.md").read_text(encoding="utf-8")
    assert ".agents/scripts/auto_preview.py" in preview_md
    clean_code_md = (base / ".agents" / "skills" / "clean-code" / "SKILL.md").read_text(encoding="utf-8")
    assert ".codex/skills/frontend-design/scripts/ux_audit.py" not in clean_code_md

    # Branch A: update --skip-upstream succeeds cleanly (exit 0) and repeat is also exit 0
    copy_a = tmp_path / "copy_update"
    shutil.copytree(base, copy_a)
    up1 = runner.invoke(app, ["update", "-p", str(copy_a), "--skip-upstream"])
    assert up1.exit_code == EXIT_OK, up1.output
    up2 = runner.invoke(app, ["update", "-p", str(copy_a), "--skip-upstream"])
    assert up2.exit_code == EXIT_OK, up2.output

    # Branch B: update --profile lite shrinks 13 -> 6 workflows with exit 0
    copy_b = tmp_path / "copy_lite"
    shutil.copytree(base, copy_b)
    lite = runner.invoke(app, ["update", "-p", str(copy_b), "--skip-upstream", "--profile", "lite"])
    assert lite.exit_code == EXIT_OK, lite.output
    assert len(list((copy_b / ".agents" / "skills").glob("ag-*/SKILL.md"))) == 6

    # Branch C: packages remove ag-kit cleans all 20 TOMLs and 13 workflows
    copy_c = tmp_path / "copy_remove"
    shutil.copytree(base, copy_c)
    rem = runner.invoke(app, ["packages", "remove", "ag-kit", "-p", str(copy_c)])
    assert rem.exit_code == EXIT_OK, rem.output
    assert list((copy_c / ".codex" / "agents").glob("*.toml")) == []
    assert list((copy_c / ".agents" / "skills").glob("ag-*/SKILL.md")) == []


# Finding 4 (partial migration): Custom legacy AGENTS.md defers moving referenced Antislop skills so links stay valid
def test_061_f4_custom_legacy_agents_md_defers_antislop_moves(tmp_path: Path):
    proj = tmp_path / "f4_partial"
    copy_bundled_skills(proj / ".codex" / "skills")
    update_antislop_pointer(proj / "AGENTS.md", proj / ".codex" / "skills")
    with open(proj / "AGENTS.md", "a", encoding="utf-8") as handle:
        handle.write(
            "\n<!-- ag-kit:codex:start -->\n"
            "Codex must keep our custom convention.\n"
            "<!-- ag-kit:codex:end -->\n"
        )

    res = runner.invoke(app, ["migrate", "-p", str(proj)])
    assert res.exit_code == EXIT_CONFLICT
    # Preserved AGENTS.md still points to .codex/skills/antislop-ui/SKILL.md -> file must STILL exist there!
    assert (proj / ".codex" / "skills" / "antislop-ui" / "SKILL.md").is_file()
    assert ".codex/skills/antislop-ui/SKILL.md" in (proj / "AGENTS.md").read_text(encoding="utf-8")


# Finding 5 (High): Two differently located skills colliding after a planned move must be caught
def test_061_f5_prospective_collision_after_move_exits_conflict(tmp_path: Path):
    proj = tmp_path / "f5"
    (proj / ".codex" / "skills" / "my-review").mkdir(parents=True)
    (proj / ".agents" / "skills" / "org" / "review").mkdir(parents=True)
    skill_text = "---\nname: team-review\ndescription: Review helper\n---\n# Review\n"
    (proj / ".codex" / "skills" / "my-review" / "SKILL.md").write_text(skill_text, encoding="utf-8")
    (proj / ".agents" / "skills" / "org" / "review" / "SKILL.md").write_text(skill_text, encoding="utf-8")

    res = runner.invoke(app, ["migrate", "-p", str(proj), "--json"])
    assert res.exit_code == EXIT_CONFLICT
    data = json.loads(res.stdout)
    assert any("team-review" in c["reason"] for c in data["conflicts"])


# Finding 6 (Medium): Existing antigravity-only config + empty .codex/ dir must NOT activate Codex silently
def test_061_f6_empty_codex_dir_does_not_activate_codex_when_config_exists(tmp_path: Path):
    proj = tmp_path / "f6"
    assert runner.invoke(app, ["--path", str(proj), "--runtime", "antigravity", "--skip-upstream"]).exit_code == EXIT_OK
    (proj / ".codex").mkdir()

    res = runner.invoke(app, ["migrate", "-p", str(proj)])
    assert res.exit_code == EXIT_OK, res.output
    cfg = load_project_config(proj)
    assert cfg is not None
    assert cfg.runtimes == ["antigravity"]
    assert not (proj / ".codex" / "agents").exists()
    assert not (proj / ".agents" / "skills" / "ag-plan" / "agents" / "openai.yaml").exists()
