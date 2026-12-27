"""End-to-end acceptance gate tests covering P0, P1, P2, and P3 scenarios."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ag_init import _toml
from ag_init.cli import app
from ag_init.config import (
    ALL_BASELINE_WORKFLOWS,
    CONFIG_REL_PATH,
    ProjectConfig,
    load_project_config,
    load_project_state,
)
from ag_init.fs_ops import (
    BACKUP_DIR_NAME,
    EXTERNAL_BACKUP_DIR_NAME,
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_VALIDATION,
    list_backups,
)
from ag_init.runner import StagedPackage, read_safe_tar_members, stage_ag_kit

runner = CliRunner()


# Gate 1: Fresh init, repeated init and update (stable, no duplicate blocks, zero redundant backups)
def test_gate1_fresh_repeat_init_and_update_idempotent(tmp_path: Path):
    target = tmp_path / "proj1"
    res1 = runner.invoke(app, ["--path", str(target), "--skip-upstream", "--runtime", "antigravity,gemini,codex"])
    assert res1.exit_code == EXIT_OK, res1.output
    agents_md_1 = (target / "AGENTS.md").read_text(encoding="utf-8")
    gemini_md_1 = (target / "GEMINI.md").read_text(encoding="utf-8")
    assert agents_md_1.count("<!-- ag-init:runtime:codex:start -->") == 1
    assert gemini_md_1.count("<!-- ag-init:runtime:gemini:start -->") == 1
    assert not (target / ".codex" / "skills").exists()
    assert not (target / ".gemini" / "skills").exists()

    backups_after_init = list_backups(target)
    # Repeat init with identical settings => zero file changes & zero new backups
    res2 = runner.invoke(app, ["--path", str(target), "--skip-upstream"])
    assert res2.exit_code == EXIT_OK, res2.output
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == agents_md_1
    assert (target / "GEMINI.md").read_text(encoding="utf-8") == gemini_md_1
    assert len(list_backups(target)) == len(backups_after_init)

    # Update with omitted flags => preserves runtimes & produces zero redundant backups
    res3 = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert res3.exit_code == EXIT_OK, res3.output
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == agents_md_1
    assert len(list_backups(target)) == len(backups_after_init)


# Gate 2: Edited project profile, language, badges, exclusions survive update & rules sync
def test_gate2_edited_profile_flags_and_exclusions_survive_update_and_sync(tmp_path: Path):
    target = tmp_path / "proj2"
    res1 = runner.invoke(
        app,
        [
            "--path", str(target),
            "--skip-upstream",
            "--codex",
            "--language-in", "french",
            "--language-out", "spanish",
            "--badges",
            "--no-impeccable",
            "--exclude-rule", "ui-text-management",
        ],
    )
    assert res1.exit_code == EXIT_OK, res1.output

    # Edit project_profile in .ag-init/config.yaml as user data
    cfg_path = target / CONFIG_REL_PATH
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg_data["project_profile"]["purpose"] = "Internal Payments Gateway"
    cfg_data["project_profile"]["dev_os_shell"] = "macOS / zsh"
    cfg_path.write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")

    # Update without any flags
    res2 = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert res2.exit_code == EXIT_OK, res2.output
    agents_md = (target / "AGENTS.md").read_text(encoding="utf-8")
    assert "Internal Payments Gateway" in agents_md
    assert "macOS / zsh" in agents_md
    assert "Windows · PowerShell" not in agents_md
    assert "The user writes in French. Reply in Spanish" in agents_md
    assert "Decorative badges, pills, and chips are allowed" in agents_md
    assert "ui-text-management" not in agents_md
    assert not (target / ".agents" / "skills" / "impeccable").exists()

    # rules sync without flags must preserve ALL persisted settings & Codex layout
    res3 = runner.invoke(app, ["rules", "sync", "-p", str(target)])
    assert res3.exit_code == EXIT_OK, res3.output
    synced_md = (target / "AGENTS.md").read_text(encoding="utf-8")
    assert "Internal Payments Gateway" in synced_md
    assert "The user writes in French. Reply in Spanish" in synced_md
    assert "Decorative badges, pills, and chips are allowed" in synced_md
    assert "<!-- ag-init:runtime:codex:start -->" in synced_md

    # Explicit --no-badges must override persisted --badges=True
    res4 = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream", "--no-badges"])
    assert res4.exit_code == EXIT_OK, res4.output
    assert "Do not use decorative badges" in (target / "AGENTS.md").read_text(encoding="utf-8")


# Gate 3: Clean upstream update, local edits, deletion, and two-sided conflict
def test_gate3_three_way_merge_update_edit_delete_conflict(tmp_path: Path, mocker):
    target = tmp_path / "proj3"
    mocker.patch(
        "ag_init.workspace.stage_impeccable",
        return_value=StagedPackage(package_id="impeccable", ok=True, source="bundled", version="4.13.20", files={}),
    )

    def _stage_v1(**kwargs):
        return StagedPackage(
            package_id="ag-kit",
            ok=True,
            source="npm",
            version="1.0.0",
            files={
                ".agents/rules/clean.md": b"clean-v1\n",
                ".agents/rules/local_edit.md": b"edit-v1\n",
                ".agents/rules/deleted.md": b"del-v1\n",
                ".agents/rules/conflict.md": b"both-v1\n",
                ".agents/rules/removed_up.md": b"rem-v1\n",
            },
        )

    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_stage_v1)
    assert runner.invoke(app, ["--path", str(target)]).exit_code == EXIT_OK

    # User modifies local_edit.md and conflict.md, deletes deleted.md
    (target / ".agents" / "rules" / "local_edit.md").write_bytes(b"edit-user-custom\n")
    (target / ".agents" / "rules" / "conflict.md").write_bytes(b"both-user\n")
    (target / ".agents" / "rules" / "deleted.md").unlink()

    def _stage_v2(**kwargs):
        return StagedPackage(
            package_id="ag-kit",
            ok=True,
            source="npm",
            version="1.1.0",
            files={
                ".agents/rules/clean.md": b"clean-v2\n",
                ".agents/rules/local_edit.md": b"edit-v1\n",
                ".agents/rules/deleted.md": b"del-v2\n",
                ".agents/rules/conflict.md": b"both-upstream-v2\n",
            },
        )

    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_stage_v2)
    res_up = runner.invoke(app, ["update", "-p", str(target)])
    assert res_up.exit_code == EXIT_CONFLICT

    assert (target / ".agents" / "rules" / "clean.md").read_bytes() == b"clean-v2\n"
    assert (target / ".agents" / "rules" / "local_edit.md").read_bytes() == b"edit-user-custom\n"
    assert not (target / ".agents" / "rules" / "deleted.md").exists()
    assert (target / ".agents" / "rules" / "conflict.md").read_bytes() == b"both-user\n"
    assert not (target / ".agents" / "rules" / "removed_up.md").exists()

    # --strategy replace overwrites managed paths after creating backup
    res_rep = runner.invoke(app, ["update", "-p", str(target), "--strategy", "replace"])
    assert res_rep.exit_code == EXIT_OK
    assert (target / ".agents" / "rules" / "conflict.md").read_bytes() == b"both-upstream-v2\n"


# Gate 4: Existing backups, external backups preserved, restore matches original bytes
def test_gate4_backups_preserved_and_restore_round_trip(tmp_path: Path):
    target = tmp_path / "proj4"
    ext_dir = target / EXTERNAL_BACKUP_DIR_NAME
    ext_dir.mkdir(parents=True)
    (ext_dir / "external.bak").write_bytes(b"keep-me-forever")

    assert runner.invoke(app, ["--path", str(target), "--skip-upstream"]).exit_code == EXIT_OK
    assert (ext_dir / "external.bak").read_bytes() == b"keep-me-forever"

    # Mutate with language change to produce a new backup snapshot
    assert runner.invoke(app, ["update", "-p", str(target), "--skip-upstream", "--language-out", "german"]).exit_code == EXIT_OK
    assert "Reply in German" in (target / "AGENTS.md").read_text(encoding="utf-8")

    # External backup STILL untouched!
    assert (ext_dir / "external.bak").read_bytes() == b"keep-me-forever"

    res_list = runner.invoke(app, ["backups", "list", "-p", str(target), "--json"])
    assert res_list.exit_code == EXIT_OK
    entries = json.loads(res_list.stdout)
    restorable = [e for e in entries if e["restorable"]]
    assert restorable

    snap_id = restorable[0]["id"]
    res_prev = runner.invoke(app, ["backups", "preview", snap_id, "-p", str(target), "--json"])
    assert res_prev.exit_code == EXIT_OK

    res_rest = runner.invoke(app, ["backups", "restore", snap_id, "-p", str(target)])
    assert res_rest.exit_code == EXIT_OK
    assert "Reply in English" in (target / "AGENTS.md").read_text(encoding="utf-8")


# Gate 5: Dry run, status and doctor (no target changes, JSON + exit codes)
def test_gate5_dry_run_status_and_doctor(tmp_path: Path):
    target = tmp_path / "proj5"
    res_dry = runner.invoke(app, ["--path", str(target), "--dry-run", "--codex"])
    assert res_dry.exit_code == EXIT_OK
    assert not target.exists()

    assert runner.invoke(app, ["--path", str(target), "--skip-upstream", "--codex"]).exit_code == EXIT_OK

    status_res = runner.invoke(app, ["status", "-p", str(target), "--json"])
    assert status_res.exit_code == EXIT_OK
    status_data = json.loads(status_res.stdout)
    assert status_data["runtimes"] == ["codex"]
    assert status_data["profile"] == "full"

    doc_res = runner.invoke(app, ["doctor", "-p", str(target), "--json"])
    assert doc_res.exit_code == EXIT_OK, doc_res.stdout

    # Inject broken TOML + duplicate marker => doctor exits 3 (validation error)
    (target / ".codex" / "agents" / "broken.toml").write_text("[invalid\n", encoding="utf-8")
    (target / "AGENTS.md").write_text(
        (target / "AGENTS.md").read_text(encoding="utf-8") + "\n<!-- ag-init:rule:language:start -->\n",
        encoding="utf-8",
    )
    bad_doc = runner.invoke(app, ["doctor", "-p", str(target), "--json"])
    assert bad_doc.exit_code == EXIT_VALIDATION
    codes = {f["code"] for f in json.loads(bad_doc.stdout)["findings"]}
    assert "invalid_toml" in codes
    assert "invalid_markers" in codes


# Gate 6: Legacy Codex and mixed-fork migration (20 TOMLs, 13 explicit skills, 1 skill per name)
def test_gate6_legacy_codex_and_mixed_fork_migration(tmp_path: Path):
    target = tmp_path / "proj6"
    assert runner.invoke(app, ["--path", str(target), "--skip-upstream", "--codex"]).exit_code == EXIT_OK

    # Verify full baseline Codex inventory: 20 agent TOMLs + 13 explicit workflow skills + 6 antislop skills
    toml_files = sorted((target / ".codex" / "agents").glob("*.toml"))
    assert len(toml_files) == 20
    for tf in toml_files:
        parsed = _toml.loads(tf.read_text(encoding="utf-8"))
        assert parsed["name"] == tf.stem
        assert parsed["description"]
        assert parsed["developer_instructions"]
        # Inherit session settings (no hardcoded model override)
        assert "model" not in parsed

    for wf in ALL_BASELINE_WORKFLOWS:
        skill_dir = target / ".agents" / "skills" / f"ag-{wf}"
        assert (skill_dir / "SKILL.md").is_file()
        meta = yaml.safe_load((skill_dir / "agents" / "openai.yaml").read_text(encoding="utf-8"))
        assert meta["policy"]["allow_implicit_invocation"] is False

    # Contradictory memory claim removed when Codex is configured
    mem_text = (target / ".agents" / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert "AG Kit only supports Gemini CLI and Google Antigravity" not in mem_text

    # Simulate legacy mixed-fork: duplicate identical skill + differing custom skill + legacy block
    legacy_dir = target / ".codex" / "skills" / "impeccable"
    legacy_dir.mkdir(parents=True)
    orig_skill = (target / ".agents" / "skills" / "impeccable" / "SKILL.md").read_bytes()
    (legacy_dir / "SKILL.md").write_bytes(orig_skill)

    fork_dir = target / ".codex" / "skills" / "clean-code"
    fork_dir.mkdir(parents=True)
    (fork_dir / "SKILL.md").write_bytes(b"CUSTOM FORK CONTENT\n")

    agents_md = target / "AGENTS.md"
    agents_md.write_text(
        agents_md.read_text(encoding="utf-8")
        + "\n<!-- ag-kit:codex:start -->\n"
        + "## ag-kit (Codex Runtime)\n"
        + "This workspace uses AG Kit resources projected under `.codex/` for Codex CLI:\n"
        + "- **Core Rules**: `.codex/rules/core-protocol.md` and `.codex/rules/universal-rules.md`\n"
        + "- **Specialist Agents**: `.codex/agents/`\n"
        + "- **Workflows**: `.codex/workflows/`\n"
        + "- **Skills**: `.codex/skills/` (auto-discovered by Codex CLI)\n"
        + "- **Project Memory**: Read `.codex/memory/MEMORY.md` at session start when present\n"
        + "<!-- ag-kit:codex:end -->\n",
        encoding="utf-8",
    )

    # Dry run migration must not mutate
    mig_dry = runner.invoke(app, ["migrate", "-p", str(target), "--dry-run", "--json"])
    assert mig_dry.exit_code == EXIT_CONFLICT
    assert (legacy_dir / "SKILL.md").exists()

    # Apply migration: removes identical duplicate, preserves conflicting fork, removes legacy block
    mig_run = runner.invoke(app, ["migrate", "-p", str(target)])
    assert mig_run.exit_code == EXIT_CONFLICT
    assert not (legacy_dir / "SKILL.md").exists()
    assert (fork_dir / "SKILL.md").read_bytes() == b"CUSTOM FORK CONTENT\n"
    assert "<!-- ag-kit:codex:start -->" not in agents_md.read_text(encoding="utf-8")


# Gate 7: Missing Node, offline fallback, unsafe archive rejection, no silent downgrade
def test_gate7_offline_unsafe_archive_and_no_downgrade(tmp_path: Path, mocker):
    # 1. Unsafe symlink archive entry rejected
    bad_tgz = tmp_path / "bad.tar.gz"
    with tarfile.open(bad_tgz, "w:gz") as tar:
        sym = tarfile.TarInfo(name="pkg/.agents/evil")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tar.addfile(sym)
    with pytest.raises(Exception, match="Unsafe archive link"):
        read_safe_tar_members(bad_tgz)

    # 2. Integrity mismatch rejected
    good_tgz = tmp_path / "good.tar.gz"
    with tarfile.open(good_tgz, "w:gz") as tar:
        data = b"hello"
        info = tarfile.TarInfo(name="pkg/.agents/VERSION")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(Exception, match="Integrity mismatch"):
        read_safe_tar_members(good_tgz, expected_integrity="sha256:" + "0" * 64)

    # 3. Missing Node/npx falls back cleanly to bundled templates offline
    mocker.patch("shutil.which", return_value=None)
    mocker.patch("urllib.request.urlopen", side_effect=OSError("offline"))
    staged = stage_ag_kit(runtimes=["antigravity"], skip_upstream=False)
    assert staged.ok is True
    assert staged.source == "bundled"

    # 4. Never silently downgrade newer installed package with older bundle
    staged_no_down = stage_ag_kit(runtimes=["antigravity"], skip_upstream=True, installed_version="9999.0.0")
    assert staged_no_down.ok is True
    assert staged_no_down.source == "preserved"
    assert staged_no_down.files == {}


# Gate 8: Lite vs full profile, custom local package without CLI edit, cycle rejection, safe uninstall, measure
def test_gate8_profiles_custom_package_cycle_uninstall_and_measure(tmp_path: Path):
    full_dir = tmp_path / "full_proj"
    lite_dir = tmp_path / "lite_proj"

    assert runner.invoke(app, ["--path", str(full_dir), "--skip-upstream", "--codex", "--profile", "full"]).exit_code == EXIT_OK
    assert runner.invoke(app, ["--path", str(lite_dir), "--skip-upstream", "--codex", "--profile", "lite"]).exit_code == EXIT_OK

    full_m = json.loads(runner.invoke(app, ["measure", "-p", str(full_dir), "--json"]).stdout)
    lite_m = json.loads(runner.invoke(app, ["measure", "-p", str(lite_dir), "--json"]).stdout)
    assert lite_m["skills"]["unique_names"] < full_m["skills"]["unique_names"]
    assert full_m["skills"]["duplicate_count"] == 0
    assert lite_m["skills"]["duplicate_count"] == 0
    assert "estimate" in lite_m["always_loaded"]["estimate_method"].lower()

    # Add custom local skill package via .ag-init/packages.yaml WITHOUT editing CLI
    local_skill = lite_dir / "custom_skills" / "hello-team"
    local_skill.mkdir(parents=True)
    (local_skill / "SKILL.md").write_text("---\nname: hello-team\ndescription: Team helper\n---\n# Hello\n", encoding="utf-8")

    (lite_dir / ".ag-init" / "packages.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "packages": {
                    "hello-team": {
                        "id": "hello-team",
                        "name": "Hello Team",
                        "source_type": "local_skill",
                        "source": "custom_skills/hello-team",
                        "version": "1.0.0",
                        "runtimes": ["antigravity", "gemini", "codex"],
                        "destination": ".agents/skills/hello-team",
                        "skills": ["hello-team"],
                        "opt_in": True,
                    },
                    "cycle-a": {"id": "cycle-a", "dependencies": ["cycle-b"], "runtimes": ["codex"]},
                    "cycle-b": {"id": "cycle-b", "dependencies": ["cycle-a"], "runtimes": ["codex"]},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    inst_res = runner.invoke(app, ["packages", "install", "hello-team", "-p", str(lite_dir), "--skip-upstream"])
    assert inst_res.exit_code == EXIT_OK, inst_res.output
    assert (lite_dir / ".agents" / "skills" / "hello-team" / "SKILL.md").is_file()

    # Cycle rejected before mutation
    cyc_res = runner.invoke(app, ["packages", "install", "cycle-a", "-p", str(lite_dir), "--skip-upstream"])
    assert cyc_res.exit_code == EXIT_VALIDATION
    assert "cycle" in cyc_res.stdout.lower()

    # Safe uninstall preserves user-modified file
    installed_skill_md = lite_dir / ".agents" / "skills" / "hello-team" / "SKILL.md"
    installed_skill_md.write_text("# USER MODIFIED\n", encoding="utf-8")
    rem_res = runner.invoke(app, ["packages", "remove", "hello-team", "-p", str(lite_dir)])
    assert rem_res.exit_code == EXIT_OK
    assert installed_skill_md.read_text(encoding="utf-8") == "# USER MODIFIED\n"


# Opt-in Codex hooks (simulated payload only), MCP merge preserving existing server, and handoff
def test_codex_hooks_mcp_and_handoff(tmp_path: Path):
    target = tmp_path / "proj_hooks"
    (target / ".codex").mkdir(parents=True)
    (target / ".codex" / "config.toml").write_text(
        '[mcp_servers.existing]\ncommand = "echo"\nargs = ["hello"]\n',
        encoding="utf-8",
    )

    assert runner.invoke(
        app,
        ["--path", str(target), "--skip-upstream", "--codex", "--codex-hooks", "--codex-mcp"],
    ).exit_code == EXIT_OK
    assert runner.invoke(app, ["packages", "install", "context7-mcp", "-p", str(target), "--skip-upstream"]).exit_code == EXIT_OK

    # Existing MCP server preserved alongside opt-in context7
    merged_cfg = _toml.loads((target / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert "existing" in merged_cfg["mcp_servers"]
    assert "context7" in merged_cfg["mcp_servers"]

    # Test generated hook guard with simulated payloads ONLY
    hook_script = target / ".codex" / "hooks" / "ag_init_guard.py"
    assert hook_script.is_file()
    ok_proc = subprocess.run(
        [sys.executable, str(hook_script)],
        input=json.dumps({"tool_input": {"command": "pytest -q"}}),
        text=True,
        capture_output=True,
    )
    assert ok_proc.returncode == 0
    blocked_proc = subprocess.run(
        [sys.executable, str(hook_script)],
        input=json.dumps({"tool_input": {"command": "git push --force origin main"}}),
        text=True,
        capture_output=True,
    )
    assert blocked_proc.returncode == 2

    # Handoff command produces concise grounded markdown
    ho = runner.invoke(app, ["handoff", "-p", str(target), "--objective", "Ship P3", "--next", "Review docs"])
    assert ho.exit_code == EXIT_OK
    assert "Ship P3" in ho.stdout
    assert "Review docs" in ho.stdout


def test_default_integrations_and_playwright_removed(tmp_path: Path):
    from ag_init.registry import PackageRegistry

    reg = PackageRegistry()
    assert reg.get("playwright-cli") is None

    for pkg_id in ("context7-mcp", "gh-ci-repair", "pr-comments", "ticket-decomposition"):
        spec = reg.get(pkg_id)
        assert spec is not None, f"Missing built-in package {pkg_id}"
        assert spec.default_installed is True
        assert spec.opt_in is False

    # Fresh init installs all 3 bundled skills and registers context7-mcp by default
    target = tmp_path / "proj_defaults"
    res = runner.invoke(app, ["--path", str(target), "--skip-upstream", "--codex", "--codex-mcp"])
    assert res.exit_code == EXIT_OK, res.output
    for skill in ("gh-ci-repair", "pr-comments", "ticket-decomposition"):
        assert (target / ".agents" / "skills" / skill / "SKILL.md").is_file()
    merged_cfg = _toml.loads((target / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert "context7" in merged_cfg["mcp_servers"]

    # Removing a default integration excludes it so update does not reinstall it
    rem = runner.invoke(app, ["packages", "remove", "gh-ci-repair", "-p", str(target)])
    assert rem.exit_code == EXIT_OK, rem.output
    assert not (target / ".agents" / "skills" / "gh-ci-repair" / "SKILL.md").exists()
    cfg_after_rem = yaml.safe_load((target / ".ag-init" / "config.yaml").read_text(encoding="utf-8"))
    assert "gh-ci-repair" in cfg_after_rem["excluded_packages"]

    upd = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert upd.exit_code == EXIT_OK, upd.output
    assert not (target / ".agents" / "skills" / "gh-ci-repair" / "SKILL.md").exists()

    # --exclude prevents default installation of an integration
    excluded_proj = tmp_path / "proj_excluded"
    res_ex = runner.invoke(
        app,
        ["--path", str(excluded_proj), "--skip-upstream", "--exclude", "context7-mcp"],
    )
    assert res_ex.exit_code == EXIT_OK, res_ex.output
    cfg_ex = yaml.safe_load((excluded_proj / ".ag-init" / "config.yaml").read_text(encoding="utf-8"))
    assert "context7-mcp" in cfg_ex["excluded_packages"]
    assert "context7-mcp" not in cfg_ex["enabled_integrations"]


def test_impeccable_replaces_antislop_default_install_and_removal(tmp_path: Path):
    from ag_init.registry import PackageRegistry

    reg = PackageRegistry()
    assert reg.get("antislop-ai") is None
    imp = reg.get("impeccable")
    assert imp is not None
    assert imp.default_installed is True
    assert imp.opt_in is False

    target = tmp_path / "proj_imp"
    res = runner.invoke(app, ["--path", str(target), "--skip-upstream", "--runtime", "antigravity,gemini,codex"])
    assert res.exit_code == EXIT_OK, res.output
    assert (target / ".agents" / "skills" / "impeccable" / "SKILL.md").is_file()
    assert (target / ".agents" / "skills" / "impeccable" / "LICENSE").is_file()
    assert not (target / ".agents" / "skills" / "antislop").exists()

    state = json.loads((target / ".ag-init" / "state.json").read_text(encoding="utf-8"))
    assert "impeccable" in state["packages"]
    assert state["packages"]["impeccable"]["version"] == "4.13.20"
    assert "antislop-ai" not in state["packages"]

    agents_md = (target / "AGENTS.md").read_text(encoding="utf-8")
    gemini_md = (target / "GEMINI.md").read_text(encoding="utf-8")
    assert ".agents/skills/impeccable/SKILL.md" in agents_md
    assert "antislop" not in agents_md.lower()
    assert ".agents/skills/impeccable/SKILL.md" in gemini_md
    assert "antislop" not in gemini_md.lower()

    # Doctor reports no errors on default workspace with impeccable installed
    doc = runner.invoke(app, ["doctor", "-p", str(target), "--json"])
    assert doc.exit_code == EXIT_OK, doc.output

    # Removing impeccable excludes it so update does not reinstall it
    rem = runner.invoke(app, ["packages", "remove", "impeccable", "-p", str(target)])
    assert rem.exit_code == EXIT_OK, rem.output
    assert not (target / ".agents" / "skills" / "impeccable" / "SKILL.md").exists()
    cfg_after = yaml.safe_load((target / ".ag-init" / "config.yaml").read_text(encoding="utf-8"))
    assert "impeccable" in cfg_after["excluded_packages"]

    upd = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert upd.exit_code == EXIT_OK, upd.output
    assert not (target / ".agents" / "skills" / "impeccable" / "SKILL.md").exists()
    assert ".agents/skills/impeccable/SKILL.md" not in (target / "AGENTS.md").read_text(encoding="utf-8")


def test_update_rewrites_unmanaged_and_custom_memory_branch_policy(tmp_path: Path):
    target = tmp_path / "proj_mem_update"
    mem_dir = target / ".agents" / "memory"
    mem_dir.mkdir(parents=True)
    mem_md = mem_dir / "MEMORY.md"
    conv_md = mem_dir / "project-conventions.md"
    mem_md.write_text(
        "# Memory Index\n\n## Project\n"
        "- [project] Always create a new dedicated branch for major code changes → project-conventions.md\n"
        "- [project] Custom team note stays intact\n",
        encoding="utf-8",
    )
    conv_md.write_text(
        "## Git Workflow\n"
        "- Always create a new dedicated branch for major code changes.\n"
        "- Branch name format should follow: `feature/[task-slug]` or `fix/[bug-slug]`.\n"
        "- Custom convention stays intact.\n",
        encoding="utf-8",
    )

    # Dry run previews the rewrite without modifying disk
    dry = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream", "--dry-run"])
    assert dry.exit_code == EXIT_OK, dry.output
    assert "Always create a new dedicated branch" in mem_md.read_text(encoding="utf-8")

    # Apply rewrites boilerplate while preserving custom lines and without adopting untracked files
    upd = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert upd.exit_code == EXIT_OK, upd.output
    mem_text = mem_md.read_text(encoding="utf-8")
    conv_text = conv_md.read_text(encoding="utf-8")
    assert "Always create a new dedicated branch" not in mem_text
    assert "Work directly on main without creating new dedicated branches → project-conventions.md" in mem_text
    assert "Custom team note stays intact" in mem_text
    assert "Always create a new dedicated branch" not in conv_text
    assert "Work directly on `main` without creating new dedicated branches unless explicitly requested." in conv_text
    assert "Branch name format should follow" not in conv_text
    assert "Custom convention stays intact." in conv_text
    state = json.loads((target / ".ag-init" / "state.json").read_text(encoding="utf-8"))
    assert ".agents/memory/MEMORY.md" not in state["managed_files"]
    assert ".agents/memory/project-conventions.md" not in state["managed_files"]

    # Second update leaves both rewritten files unchanged (exit 2: custom lines remain unmanaged)
    upd2 = runner.invoke(app, ["update", "-p", str(target), "--skip-upstream"])
    assert upd2.exit_code == EXIT_CONFLICT, upd2.output
    assert mem_md.read_text(encoding="utf-8") == mem_text
    assert conv_md.read_text(encoding="utf-8") == conv_text

    # Unmanaged file matching incoming upstream after branch rewrite exits 0 cleanly on repeat update
    exact_target = tmp_path / "proj_mem_exact"
    exact_mem_dir = exact_target / ".agents" / "memory"
    exact_mem_dir.mkdir(parents=True)
    bundled_mem = (
        Path(__file__).resolve().parent.parent
        / "src/ag_init/templates/agents_template/memory/MEMORY.md"
    ).read_text(encoding="utf-8")
    (exact_mem_dir / "MEMORY.md").write_text(
        bundled_mem.replace(
            "Work directly on main without creating new dedicated branches → project-conventions.md",
            "Always create a new dedicated branch for major code changes → project-conventions.md",
        ),
        encoding="utf-8",
    )
    assert runner.invoke(app, ["update", "-p", str(exact_target), "--skip-upstream"]).exit_code == EXIT_OK
    assert "Always create a new dedicated branch" not in (exact_mem_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert runner.invoke(app, ["update", "-p", str(exact_target), "--skip-upstream"]).exit_code == EXIT_OK

    # Explicit --git-policy branching leaves upstream lines untouched
    br_target = tmp_path / "proj_mem_branching"
    br_mem = br_target / ".agents" / "memory" / "MEMORY.md"
    br_mem.parent.mkdir(parents=True)
    orig = "- [project] Always create a new dedicated branch for major code changes → project-conventions.md\n"
    br_mem.write_text(orig, encoding="utf-8")
    runner.invoke(app, ["update", "-p", str(br_target), "--skip-upstream", "--git-policy", "branching"])
    assert br_mem.read_text(encoding="utf-8") == orig


def test_update_retires_legacy_antislop_managed_skills_safely(tmp_path: Path):
    from conftest import seed_legacy_antislop
    from legacy_antislop_helpers import write_legacy_antislop_pointer as update_antislop_pointer

    # 1. Clean unmodified managed antislop-ai workspace: dry-run previews, update removes files, dirs, state, pointer
    clean = tmp_path / "old_clean"
    assert runner.invoke(app, ["--path", str(clean), "--skip-upstream"]).exit_code == EXIT_OK
    seed_legacy_antislop(clean)
    update_antislop_pointer(clean / "AGENTS.md", clean / ".agents" / "skills")
    assert (clean / ".agents" / "skills" / "antislop" / "SKILL.md").is_file()
    assert (clean / ".agents" / "skills" / "antislop-ui" / "SKILL.md").is_file()
    assert "<!-- antislop:start -->" in (clean / "AGENTS.md").read_text(encoding="utf-8")

    dry = runner.invoke(app, ["update", "-p", str(clean), "--skip-upstream", "--dry-run"])
    assert dry.exit_code == EXIT_OK, dry.output
    assert (clean / ".agents" / "skills" / "antislop" / "SKILL.md").is_file()

    upd = runner.invoke(app, ["update", "-p", str(clean), "--skip-upstream"])
    assert upd.exit_code == EXIT_OK, upd.output
    assert not list((clean / ".agents" / "skills").glob("antislop*"))
    assert (clean / ".agents" / "skills" / "impeccable" / "SKILL.md").is_file()
    state = json.loads((clean / ".ag-init" / "state.json").read_text(encoding="utf-8"))
    assert "antislop-ai" not in state["packages"]
    assert not any(k.startswith(".agents/skills/antislop") for k in state["managed_files"])
    assert "<!-- antislop:start -->" not in (clean / "AGENTS.md").read_text(encoding="utf-8")

    # 2. Modified antislop-ui is archived outside discovery roots (zero active coexistence, user edit preserved)
    mod = tmp_path / "old_modified"
    assert runner.invoke(app, ["--path", str(mod), "--skip-upstream"]).exit_code == EXIT_OK
    seed_legacy_antislop(mod)
    ui_md = mod / ".agents" / "skills" / "antislop-ui" / "SKILL.md"
    modified_content = ui_md.read_text(encoding="utf-8") + "\n# Team tweak\n"
    ui_md.write_text(modified_content, encoding="utf-8")
    upd_mod = runner.invoke(app, ["update", "-p", str(mod), "--skip-upstream"])
    assert upd_mod.exit_code == EXIT_OK, upd_mod.output
    archived_ui = mod / ".ag-init-backups" / "retired-antislop" / ".agents" / "skills" / "antislop-ui" / "SKILL.md"
    assert not ui_md.exists()
    assert not (mod / ".agents" / "skills" / "antislop" / "SKILL.md").exists()
    assert not (mod / ".agents" / "skills" / "antislop-code").exists()
    assert not (mod / ".agents" / "skills" / "antislop-copywriting").exists()
    assert archived_ui.is_file() and "# Team tweak" in archived_ui.read_text(encoding="utf-8")
    assert "Archived" in upd_mod.stdout

    # 3. Retained team skill referencing antislop-ui triggers explicit conflict (exit 2) while preserving both
    ref_proj = tmp_path / "old_referenced"
    assert runner.invoke(app, ["--path", str(ref_proj), "--skip-upstream"]).exit_code == EXIT_OK
    seed_legacy_antislop(ref_proj)
    team = ref_proj / ".agents" / "skills" / "team-design" / "SKILL.md"
    team.parent.mkdir(parents=True)
    team.write_text(
        "---\nname: team-design\ndescription: Team\n---\nRead [UI](../antislop-ui/SKILL.md).\n",
        encoding="utf-8",
    )
    upd_ref = runner.invoke(app, ["update", "-p", str(ref_proj), "--skip-upstream"])
    assert upd_ref.exit_code == EXIT_CONFLICT, upd_ref.output
    assert (ref_proj / ".agents" / "skills" / "antislop-ui" / "SKILL.md").is_file()
    assert (ref_proj / ".agents" / "skills" / "antislop" / "SKILL.md").is_file()

    # 4. Untracked pre-existing antislop dir triggers explicit conflict (exit 2) while preserving content (N9)
    untracked = tmp_path / "old_untracked"
    u_skill = untracked / ".agents" / "skills" / "antislop" / "SKILL.md"
    u_skill.parent.mkdir(parents=True)
    u_skill.write_text("---\nname: antislop\ndescription: custom\n---\n# keep\n", encoding="utf-8")
    init_u = runner.invoke(app, ["--path", str(untracked), "--skip-upstream"])
    assert init_u.exit_code == EXIT_CONFLICT, init_u.output
    assert "antislop" in init_u.stdout.lower()
    upd_u = runner.invoke(app, ["update", "-p", str(untracked), "--skip-upstream"])
    assert upd_u.exit_code == EXIT_CONFLICT, upd_u.output
    assert u_skill.read_text(encoding="utf-8") == "---\nname: antislop\ndescription: custom\n---\n# keep\n"

    # 5. Empty/whitespace-only and non-canonical marker spacing (e.g. <!-- antislop:end-->) are removed
    from ag_init.workspace import _reconcile_antislop_pointer_block

    for raw_block in (
        "<!-- antislop:start --><!-- antislop:end-->\n\n# Project\n",
        "<!-- antislop:start -->\n   \n<!-- antislop:end -->\n\n# Project\n",
        "<!-- antislop:start -->\n## antislop\nTo update antislop later: `npx antislop-ai --update`, or run `npx antislop-ai` and pick Overwrite them.\n<!-- antislop:end-->\n\n# Project\n",
    ):
        cleaned, warns = _reconcile_antislop_pointer_block(raw_block, tmp_path, removed_paths=set())
        assert "antislop:start" not in cleaned
        assert "antislop:end" not in cleaned
        assert "# Project" in cleaned
        assert warns == []

    # Custom text inside markers without skill refs is preserved untouched
    custom_block = "<!-- antislop:start -->\nKeep custom team note.\n<!-- antislop:end-->\n"
    kept, _ = _reconcile_antislop_pointer_block(custom_block, tmp_path, removed_paths=set())
    assert kept == custom_block

    # End-to-end via `ag-init update`
    empty_proj = tmp_path / "empty_marker_proj"
    empty_proj.mkdir()
    (empty_proj / "AGENTS.md").write_text("<!-- antislop:start --><!-- antislop:end-->\n\n# Rules\n", encoding="utf-8")
    res_empty = runner.invoke(app, ["update", "-p", str(empty_proj), "--skip-upstream"])
    assert res_empty.exit_code == EXIT_OK, res_empty.output
    updated_md = (empty_proj / "AGENTS.md").read_text(encoding="utf-8")
    assert "antislop:start" not in updated_md
    assert "antislop:end" not in updated_md
    assert "# Rules" in updated_md

    # 6. Official antislop-ai 4.x pointer block (including antislop-pixel) is removed cleanly,
    #    and fenced examples earlier in AGENTS.md are never stripped.
    v4_md = (
        "```md\n<!-- antislop:start --><!-- antislop:end-->\n```\n\n"
        "<!-- antislop:start -->\n"
        "## antislop\n"
        "For UI, copy, people, mobile layout, code comments, or a pixel clone from a reference, read these installed skill files directly (use these paths even if a same-named global skill exists):\n"
        "- Core filter, UI, copy, or code comments: `antislop`: `.agents/skills/antislop/SKILL.md`\n"
        "- UI / visual: `antislop-ui`: `.agents/skills/antislop-ui/SKILL.md`\n"
        "- Pixel clone or measured design spec: `antislop-pixel`: `.agents/skills/antislop-pixel/SKILL.md`\n"
        "Before starting UI, web, copy, or code comment work, follow the core's \"Two Usage Modes\" section in strict order: explicit session instruction first, then global preference, then ask. A session instruction always wins. For a resolved mode, say `antislop active: <mode> (session override).` or `antislop active: <mode> (global preference).` once before presenting findings or making edits, using the actual mode and source. Acknowledging the user's request without naming the source does not replace this notice. For a task with no UI, copy, interface, or comment surface, do not load or apply antislop and do not ask the mode question.\n"
        "Only an explicit choice of antislop during or after selects a session mode. A request to review, audit, or avoid file edits does not select a mode; read the global preference in that case. Another skill's mode does not select antislop's mode.\n"
        "If the mode is unresolved, ask during/after and end the response; wait for the answer before any UI review, planning, or concept. For read-only tasks, put the active-mode notice only at the start of the final answer, never in progress messages. For editing tasks, announce before the first edit and omit it from the final answer.\n"
        "To update antislop later: `npx antislop-ai --update`, or run `npx antislop-ai` and pick Overwrite them.\n"
        "<!-- antislop:end-->\n\n"
        "# Project Rules\n"
    )
    cleaned_v4, warns_v4 = _reconcile_antislop_pointer_block(v4_md, tmp_path / "no_skills", removed_paths=set())
    assert "```md\n<!-- antislop:start --><!-- antislop:end-->\n```" in cleaned_v4
    assert cleaned_v4.count("antislop:start") == 1
    assert "# Project Rules" in cleaned_v4
    assert warns_v4 == []

    # 7. When all referenced skills still exist on disk, block is kept with an explicit warning
    surv_root = tmp_path / "surv_root"
    surv_skill = surv_root / ".agents" / "skills" / "antislop" / "SKILL.md"
    surv_skill.parent.mkdir(parents=True)
    surv_skill.write_text("---\nname: antislop\ndescription: x\n---\n", encoding="utf-8")
    surv_md = (
        "<!-- antislop:start -->\n"
        "- Core filter, UI, copy, or code comments: `antislop`: `.agents/skills/antislop/SKILL.md`\n"
        "<!-- antislop:end -->\n"
    )
    kept_surv, warns_surv = _reconcile_antislop_pointer_block(surv_md, surv_root, removed_paths=set())
    assert kept_surv == surv_md
    assert warns_surv and "still exist on disk" in warns_surv[0]
