"""Regression tests covering all 9 findings from the ag-init 0.6.0 implementation review."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml
from typer.testing import CliRunner

from ag_init import _toml
from ag_init.cli import app
from ag_init.config import CONFIG_REL_PATH, load_project_state
from ag_init.fs_ops import (
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    ChangePlan,
    PlanEntry,
    apply_plan,
)
from ag_init.registry import scan_skill_inventory
from ag_init.runner import (
    copy_bundled_codex,
)
from legacy_antislop_helpers import (
    copy_legacy_antislop_fixture as copy_bundled_skills,
    write_legacy_antislop_pointer as update_antislop_pointer,
)

runner = CliRunner()


# Finding 1: Migration must never discard custom instructions that mention "codex" or "ag-kit"
def test_finding1_migration_preserves_custom_legacy_codex_block(tmp_path: Path):
    proj = tmp_path / "f1"
    proj.mkdir()
    custom_block = (
        "<!-- ag-kit:codex:start -->\n"
        "Codex must keep our custom project convention (even mentioning ag-kit).\n"
        "<!-- ag-kit:codex:end -->\n"
    )
    (proj / "AGENTS.md").write_text(custom_block, encoding="utf-8")

    res = runner.invoke(app, ["migrate", "-p", str(proj)])
    assert res.exit_code == EXIT_CONFLICT
    assert (proj / "AGENTS.md").read_text(encoding="utf-8") == custom_block

    # Also test a custom suffix appended to an otherwise recognized bullet prefix
    proj2 = tmp_path / "f1b"
    proj2.mkdir()
    suffixed_block = (
        "<!-- ag-kit:codex:start -->\n"
        "## ag-kit (Codex Runtime)\n"
        "This workspace uses AG Kit resources projected under `.codex/` for Codex CLI:\n"
        "- **Core Rules**: `.codex/rules/core-protocol.md` and `.codex/rules/universal-rules.md` — ALSO NEVER DELETE PROD\n"
        "- **Specialist Agents**: `.codex/agents/`\n"
        "- **Workflows**: `.codex/workflows/`\n"
        "- **Skills**: `.codex/skills/` (auto-discovered by Codex CLI)\n"
        "- **Project Memory**: Read `.codex/memory/MEMORY.md` at session start when present\n"
        "<!-- ag-kit:codex:end -->\n"
    )
    (proj2 / "AGENTS.md").write_text(suffixed_block, encoding="utf-8")

    res2 = runner.invoke(app, ["migrate", "-p", str(proj2)])
    assert res2.exit_code == EXIT_CONFLICT
    assert "ALSO NEVER DELETE PROD" in (proj2 / "AGENTS.md").read_text(encoding="utf-8")


# Finding 2: --strategy replace must never overwrite untracked files or adopt matching bytes silently
def test_finding2_replace_respects_ownership_and_no_silent_adoption(tmp_path: Path):
    proj = tmp_path / "f2"
    skill_md = proj / ".agents" / "skills" / "clean-code" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("UNIQUE USER TEXT — DO NOT OVERWRITE\n", encoding="utf-8")

    res = runner.invoke(app, ["update", "-p", str(proj), "--skip-upstream", "--strategy", "replace"])
    assert res.exit_code == EXIT_CONFLICT
    assert skill_md.read_text(encoding="utf-8") == "UNIQUE USER TEXT — DO NOT OVERWRITE\n"

    # Untracked file whose bytes happen to match bundled content must NOT be adopted for future deletion
    proj2 = tmp_path / "f2b"
    bundled_ver = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "ag_init"
        / "templates"
        / "agents_template"
        / "VERSION"
    )
    target_ver = proj2 / ".agents" / "VERSION"
    target_ver.parent.mkdir(parents=True)
    target_ver.write_bytes(bundled_ver.read_bytes())

    res2 = runner.invoke(app, ["--path", str(proj2), "--skip-upstream"])
    assert res2.exit_code == EXIT_OK
    state = load_project_state(proj2)
    assert ".agents/VERSION" not in state.managed_files


# Finding 3: Double failure (write failure + rollback failure) must NOT report rolled_back=True
def test_finding3_double_failure_reports_incomplete_rollback(tmp_path: Path):
    file_a = tmp_path / "a.txt"
    file_a.write_bytes(b"v1")

    plan = ChangePlan(
        root=tmp_path,
        reason="double-fail",
        entries=[
            PlanEntry(rel_path="a.txt", action="update", content=b"v2"),
            PlanEntry(rel_path="b.txt", action="add", content=b"new"),
        ],
    )

    real_replace = __import__("ag_init.fs_ops", fromlist=["atomic_write_bytes"]).atomic_write_bytes
    calls = {"a_count": 0}

    def flaky_writer(path: Path, data: bytes) -> None:
        if path.name == "a.txt":
            calls["a_count"] += 1
            path.write_bytes(data)
            return
        raise OSError("boom on b.txt")

    import ag_init.fs_ops as fs_ops_mod

    def fail_restore(path: Path, data: bytes, *, mode: int | None = None) -> None:
        if path.name == "a.txt":
            raise OSError("permission denied restoring a.txt")
        if mode is not None:
            real_replace(path, data, mode=mode)
        else:
            real_replace(path, data)

    orig_atomic = fs_ops_mod.atomic_write_bytes
    try:
        fs_ops_mod.atomic_write_bytes = fail_restore  # type: ignore[assignment]
        report = apply_plan(plan, writer=flaky_writer)
    finally:
        fs_ops_mod.atomic_write_bytes = orig_atomic  # type: ignore[assignment]

    assert report.exit_code == EXIT_ERROR
    assert report.rolled_back is False
    assert report.backup_id is not None
    assert len(report.rollback_failures) == 1
    assert report.rollback_failures[0]["path"] == "a.txt"
    assert "permission denied restoring a.txt" in report.rollback_failures[0]["reason"]
    assert "rollback incomplete" in (report.error or "").lower()
    assert file_a.read_bytes() == b"v2"


# Finding 4: Real 0.5.0 Codex layout (.codex/agents, .codex/workflows, .codex/skills) migrates cleanly
def test_finding4_real_050_codex_project_migrates_with_20_roles_13_workflows_and_antislop_links(tmp_path: Path):
    proj = tmp_path / "legacy050"
    proj.mkdir()
    # Reproduce 0.5.0 layout directly using legacy helpers
    copy_bundled_codex(proj, strategy="merge")
    copy_bundled_skills(proj / ".codex" / "skills")
    update_antislop_pointer(proj / "AGENTS.md", proj / ".codex" / "skills")

    # Sanity check pre-migration 0.5.0 state
    assert (proj / ".codex" / "agents" / "orchestrator.md").is_file()
    assert (proj / ".codex" / "workflows" / "plan.md").is_file()
    assert ".codex/skills/antislop-ui/SKILL.md" in (proj / "AGENTS.md").read_text(encoding="utf-8")
    assert not (proj / ".agents").exists()

    mig1 = runner.invoke(app, ["migrate", "-p", str(proj)])
    assert mig1.exit_code == EXIT_OK, mig1.output

    toml_files = sorted((proj / ".codex" / "agents").glob("*.toml"))
    assert len(toml_files) == 20
    for tf in toml_files:
        parsed = _toml.loads(tf.read_text(encoding="utf-8"))
        assert parsed["name"] == tf.stem

    wf_skills = sorted((proj / ".agents" / "skills").glob("ag-*/SKILL.md"))
    assert len(wf_skills) == 13

    agents_md = (proj / "AGENTS.md").read_text(encoding="utf-8")
    assert ".codex/skills/antislop" not in agents_md
    for name in ("antislop", "antislop-ui", "antislop-copywriting", "antislop-human", "antislop-layoutmobile", "antislop-code"):
        ref = f".agents/skills/{name}/SKILL.md"
        assert ref in agents_md
        assert (proj / ref).is_file()

    # Second migration must be a complete no-op with exit 0
    mig2 = runner.invoke(app, ["migrate", "-p", str(proj), "--json"])
    assert mig2.exit_code == EXIT_OK, mig2.output
    summary2 = json.loads(mig2.stdout)
    assert summary2["add"] == []
    assert summary2["update"] == []
    assert summary2["remove"] == []
    assert summary2["conflicts"] == []


# Finding 5: Disabling hooks, switching full -> lite, and excluding rules clean up stale artifacts
def test_finding5_reconcile_hooks_profile_and_excluded_rules(tmp_path: Path):
    proj = tmp_path / "f5"
    res = runner.invoke(app, ["--path", str(proj), "--skip-upstream", "--codex", "--codex-hooks"])
    assert res.exit_code == EXIT_OK, res.output
    assert (proj / ".codex" / "hooks.json").is_file()
    assert (proj / ".codex" / "hooks" / "ag_init_guard.py").is_file()
    assert len(list((proj / ".agents" / "skills").glob("ag-*/SKILL.md"))) == 13

    # Add a custom user hook alongside ag-init's hook to verify selective removal
    hooks_path = proj / ".codex" / "hooks.json"
    hdata = json.loads(hooks_path.read_text(encoding="utf-8"))
    hdata["hooks"]["PreToolUse"].append({"matcher": "Edit", "hooks": [{"type": "command", "command": "echo user-hook"}]})
    hooks_path.write_text(json.dumps(hdata, indent=2) + "\n", encoding="utf-8")

    # Disable hooks + switch full -> lite + exclude github-cicd
    res2 = runner.invoke(
        app,
        ["init", "-p", str(proj), "--skip-upstream", "--no-codex-hooks", "--profile", "lite", "--exclude-rule", "github-cicd"],
    )
    assert res2.exit_code == EXIT_OK, res2.output
    assert not (proj / ".codex" / "hooks" / "ag_init_guard.py").exists()
    remaining_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert "ag_init_guard.py" not in json.dumps(remaining_hooks)
    assert "user-hook" in json.dumps(remaining_hooks)
    assert len(list((proj / ".agents" / "skills").glob("ag-*/SKILL.md"))) == 6
    assert "<!-- ag-init:rule:github-cicd:start -->" not in (proj / "AGENTS.md").read_text(encoding="utf-8")


# Finding 6: packages install preserves Codex listings; packages remove ag-kit cleans derived runtime:codex files
def test_finding6_package_ops_reconcile_post_command_state(tmp_path: Path):
    proj = tmp_path / "f6"
    assert runner.invoke(app, ["--path", str(proj), "--skip-upstream", "--codex"]).exit_code == EXIT_OK

    # Installing an optional skill must preserve existing Codex role & workflow listings in AGENTS.md
    res_inst = runner.invoke(app, ["packages", "install", "gh-ci-repair", "-p", str(proj), "--skip-upstream"])
    assert res_inst.exit_code == EXIT_OK, res_inst.output
    md_after_inst = (proj / "AGENTS.md").read_text(encoding="utf-8")
    assert "20 roles" in md_after_inst
    assert "`$ag-plan`" in md_after_inst

    # Removing ag-kit must remove unmodified derived .codex/agents/*.toml and .agents/skills/ag-*/
    res_rem = runner.invoke(app, ["packages", "remove", "ag-kit", "-p", str(proj)])
    assert res_rem.exit_code == EXIT_OK, res_rem.output
    assert list((proj / ".codex" / "agents").glob("*.toml")) == []
    assert list((proj / ".agents" / "skills").glob("ag-*/SKILL.md")) == []
    assert "`$ag-plan`" not in (proj / "AGENTS.md").read_text(encoding="utf-8")
    # Unrelated optional skill survives!
    assert (proj / ".agents" / "skills" / "gh-ci-repair" / "SKILL.md").is_file()


# Finding 7: Offline installation enforces pinned_packages before writing
def test_finding7_offline_pin_mismatch_preserves_workspace_and_fails(tmp_path: Path):
    proj = tmp_path / "f7"
    (proj / ".ag-init").mkdir(parents=True)
    (proj / ".ag-init" / "config.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "pinned_packages": {"ag-kit": "2026.7.26"}}, sort_keys=False),
        encoding="utf-8",
    )

    res = runner.invoke(app, ["--path", str(proj), "--skip-upstream"])
    assert res.exit_code == EXIT_ERROR
    assert "2026.7.26" in res.stdout
    assert not (proj / ".agents" / "VERSION").exists()

    # Matching pin succeeds offline
    (proj / ".ag-init" / "config.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "pinned_packages": {"ag-kit": "2026.8.31"}}, sort_keys=False),
        encoding="utf-8",
    )
    res_ok = runner.invoke(app, ["--path", str(proj), "--skip-upstream"])
    assert res_ok.exit_code == EXIT_OK, res_ok.output
    assert (proj / ".agents" / "VERSION").read_text(encoding="utf-8").strip() == "2026.8.31"


# Finding 8: Recursive frontmatter-aware skill inventory catches nested skills & duplicate workflows
def test_finding8_recursive_inventory_and_mixed_fork_dedup(tmp_path: Path):
    full = tmp_path / "f8_full"
    lite = tmp_path / "f8_lite"
    assert runner.invoke(app, ["--path", str(full), "--skip-upstream", "--codex", "--profile", "full"]).exit_code == EXIT_OK
    assert runner.invoke(app, ["--path", str(lite), "--skip-upstream", "--codex", "--profile", "lite"]).exit_code == EXIT_OK

    full_m = json.loads(runner.invoke(app, ["measure", "-p", str(full), "--json"]).stdout)
    lite_m = json.loads(runner.invoke(app, ["measure", "-p", str(lite), "--json"]).stdout)
    # Exact match to Codex CLI discovery (47 top + 11 nested + 1 impeccable + 3 default builtin + 13/6 workflows)
    assert full_m["skills"]["discovered_entries"] == 75
    assert full_m["skills"]["unique_names"] == 75
    assert lite_m["skills"]["discovered_entries"] == 68
    assert lite_m["skills"]["unique_names"] == 68

    # Mixed-fork nested workflow wrapper .agents/skills/codex/custom-dir-name/SKILL.md must be detected and not duplicated
    proj_mf = tmp_path / "f8_mf"
    assert runner.invoke(app, ["--path", str(proj_mf), "--skip-upstream", "--runtime", "antigravity,codex"]).exit_code == EXIT_OK
    # Remove generated top-level ag-plan to simulate a mixed-fork nested wrapper instead
    import shutil as _shutil

    _shutil.rmtree(proj_mf / ".agents" / "skills" / "ag-plan")
    nested = proj_mf / ".agents" / "skills" / "codex" / "custom-dir-name" / "SKILL.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("---\nname: ag-plan\ndescription: Nested fork workflow\n---\n# Nested\n", encoding="utf-8")

    # Migrate with codex configured -> must skip generating duplicate top-level ag-plan wrapper!
    mig_res = runner.invoke(app, ["migrate", "-p", str(proj_mf)])
    assert not (proj_mf / ".agents" / "skills" / "ag-plan" / "SKILL.md").exists()
    assert "ag-plan" in mig_res.stdout


# Finding 9: Workflow skills are curated cleanly — no scraped examples, Y/N prompts, or conflicting output paths
def test_finding9_workflow_skills_are_curated_and_consistent(tmp_path: Path):
    proj = tmp_path / "f9"
    assert runner.invoke(app, ["--path", str(proj), "--skip-upstream", "--codex"]).exit_code == EXIT_OK

    orch = (proj / ".agents" / "skills" / "ag-orchestrate" / "SKILL.md").read_text(encoding="utf-8")
    assert "Vue 3" not in orch
    assert "students" not in orch
    assert "(Y/N)" not in orch
    assert "at least 3 distinct participating agents" in orch.lower()
    assert "ag-coordinate" in orch.lower()

    plan_md = (proj / ".agents" / "skills" / "ag-plan" / "SKILL.md").read_text(encoding="utf-8")
    assert "in project root" not in plan_md.lower()
    assert "docs/plans/<task-slug>.md" in plan_md
    assert "## Approval Boundary" in plan_md
