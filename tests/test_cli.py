"""Unit and integration tests for CLI."""

import re
from pathlib import Path
from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.runner import StagedPackage

runner = CliRunner()


def _fake_staged_impeccable(**kwargs) -> StagedPackage:
    return StagedPackage(
        package_id="impeccable",
        ok=True,
        source="bundled",
        version="4.13.20",
        files={".agents/skills/impeccable/SKILL.md": b"---\nname: impeccable\ndescription: design skill\nmetadata:\n  version: 4.13.20\n---\n# impeccable\n"},
        skills=["impeccable"],
    )


def _fake_staged_ag_kit(**kwargs) -> StagedPackage:
    return StagedPackage(
        package_id="ag-kit",
        ok=True,
        source="bundled",
        version="2.0.0",
        files={
            ".agents/agent/orchestrator.md": b"---\nname: orchestrator\ndescription: Lead orchestrator\n---\n# Orchestrator\n",
            ".agents/workflows/plan.md": b"---\nname: plan\ndescription: Write a plan\n---\n1. Inspect code\n2. Write plan\n",
            ".agents/memory/MEMORY.md": b"- [project] Workspace initialized\n",
        },
        skills=[],
    )


def test_cli_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "ag-init version" in result.stdout


def test_cli_help():
    result = runner.invoke(app, ["--help"], color=False)
    assert result.exit_code == 0
    clean_stdout = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", result.stdout)
    assert "Automated workspace initializer" in clean_stdout
    assert "language-in" in clean_stdout
    assert "badges" in clean_stdout
    assert "status" in clean_stdout
    assert "doctor" in clean_stdout
    assert "backups" in clean_stdout
    assert "packages" in clean_stdout
    assert "migrate" in clean_stdout
    assert "measure" in clean_stdout
    assert "handoff" in clean_stdout


def test_cli_rules_list():
    result = runner.invoke(app, ["rules", "list"])
    assert result.exit_code == 0
    assert "Available Workspace Rules" in result.stdout
    assert "engineering-standards" in result.stdout
    assert "language" in result.stdout
    assert "github-cicd" in result.stdout
    assert "ui-text-management" in result.stdout


def test_cli_dry_run_side_effect_free(tmp_path: Path):
    target = tmp_path / "scratch_project"
    result = runner.invoke(app, ["--path", str(target), "--dry-run"])
    assert result.exit_code == 0
    clean_stdout = re.sub(r"\s+", " ", result.stdout)
    assert "DRY RUN" in clean_stdout
    assert "Unknown (not fetched)" in clean_stdout
    assert not target.exists()


def test_cli_init_full(tmp_path: Path, mocker):
    mocker.patch("ag_init.workspace.stage_impeccable", side_effect=_fake_staged_impeccable)
    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_fake_staged_ag_kit)
    mocker.patch("ag_init.cli.initialize_git_if_requested", return_value=True)

    target = tmp_path / "full_project"
    result = runner.invoke(
        app,
        [
            "--path",
            str(target),
            "--language-in",
            "english",
            "--language-out",
            "english",
            "--git-init",
        ],
    )

    assert result.exit_code == 0
    assert "Workspace operation complete!" in result.stdout

    agents_md = target / "AGENTS.md"
    assert agents_md.exists()
    content = agents_md.read_text(encoding="utf-8")
    for rid in (
        "language",
        "engineering-standards",
        "github-cicd",
        "project-profile",
        "toolkit-integration",
        "ui-text-management",
    ):
        assert f"<!-- ag-init:rule:{rid}:start -->" in content

    gitignore = target / ".gitignore"
    assert gitignore.exists()
    git_content = gitignore.read_text(encoding="utf-8")
    assert ".ag-init-backups/" in git_content
    assert ".agents/" not in git_content
    assert (target / "docs").is_dir()
    assert (target / ".ag-init" / "config.yaml").is_file()
    assert (target / ".ag-init" / "state.json").is_file()


def test_cli_rules_add_and_sync(tmp_path: Path):
    target = tmp_path / "sync_project"
    target.mkdir()

    res_add = runner.invoke(app, ["rules", "add", "language", "--path", str(target)])
    assert res_add.exit_code == 0
    assert "Added rule 'language'" in res_add.stdout

    agents_md = target / "AGENTS.md"
    assert "<!-- ag-init:rule:language:start -->" in agents_md.read_text(encoding="utf-8")

    res_sync = runner.invoke(app, ["rules", "sync", "--path", str(target)])
    assert res_sync.exit_code == 0
    assert "Synced 1 rule(s)" in res_sync.stdout


def test_rich_unicode_compatibility():
    import os
    import rich._unicode_data
    from rich.console import Console
    from ag_init._compat import patch_rich_unicode

    patch_rich_unicode()
    assert "UNICODE_VERSION" in os.environ
    loaded = rich._unicode_data.load("17.0.0")
    assert loaded is not None
    c = Console()
    c.print("Unicode symbols: ✓ • — ╔═╗ 🚀 [bold green]OK[/bold green]")


def test_cli_uninstall_dry_run():
    result = runner.invoke(app, ["uninstall", "--dry-run"])
    assert result.exit_code == 0
    assert "Uninstalling ag-init..." in result.stdout
    assert "Command:" in result.stdout


def test_cli_uninstall_mocked(mocker):
    mocker.patch(
        "ag_init.cli.uninstall_ag_init",
        return_value=(True, "Uninstalled 1 package", ["uv", "tool", "uninstall", "ag-init"]),
    )
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 0
    assert "ag-init uninstalled successfully." in result.stdout


def test_cli_uninstall_failure_mocked(mocker):
    mocker.patch(
        "ag_init.cli.uninstall_ag_init",
        return_value=(False, "Permission denied", ["uv", "tool", "uninstall", "ag-init"]),
    )
    result = runner.invoke(app, ["uninstall"])
    assert result.exit_code == 1
    assert "Uninstallation failed: Permission denied" in result.output


def test_cli_update_workspace_dry_run(tmp_path: Path):
    result = runner.invoke(app, ["update", "-p", str(tmp_path), "--dry-run"])
    assert result.exit_code == 0
    clean_stdout = re.sub(r"\s+", " ", result.stdout)
    assert "Workspace Updater" in clean_stdout
    assert "DRY RUN" in clean_stdout
    assert "Workspace Update Plan" in clean_stdout
    assert "no target files were modified" in clean_stdout


def test_cli_update_workspace_mocked(tmp_path: Path, mocker):
    mocker.patch("ag_init.workspace.stage_impeccable", side_effect=_fake_staged_impeccable)
    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_fake_staged_ag_kit)

    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text(
        "<!-- ag-init:rule:language:start -->\nOLD\n<!-- ag-init:rule:language:end -->\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["update", "-p", str(tmp_path)])
    assert result.exit_code == 0
    assert "Workspace Update Plan" in result.stdout
    content = agents_md.read_text(encoding="utf-8")
    # Update only syncs already-installed rules (never silently restores excluded defaults!)
    assert "<!-- ag-init:rule:language:start -->" in content
    assert "The user writes in English. Reply in English" in content
    assert "<!-- ag-init:rule:github-cicd:start -->" not in content


def test_cli_update_self_dry_run():
    result = runner.invoke(app, ["update", "--self", "--dry-run"])
    assert result.exit_code == 0
    assert "Updating ag-init globally..." in result.stdout
    assert "Command:" in result.stdout
    assert "ag-init updated successfully." in result.stdout


def test_cli_update_self_mocked(mocker):
    mocker.patch(
        "ag_init.cli.update_ag_init",
        return_value=(True, "Upgraded ag-init to 0.1.4", ["uv", "tool", "upgrade", "ag-init"]),
    )
    result = runner.invoke(app, ["update", "--self"])
    assert result.exit_code == 0
    assert "ag-init updated successfully." in result.stdout


def test_normalize_package_name_and_parsing():
    from ag_init.cli import normalize_package_name, parse_excluded_packages

    assert normalize_package_name("impeccable") == "impeccable"
    assert normalize_package_name("pbakaus/impeccable") == "impeccable"
    assert normalize_package_name("antislop") == "antislop-ai"
    assert normalize_package_name("antislop-ai") == "antislop-ai"
    assert normalize_package_name("anti-slop") == "antislop-ai"
    assert normalize_package_name("ag-kit") == "ag-kit"
    assert normalize_package_name("agkit") == "ag-kit"
    assert normalize_package_name("ag_kit") == "ag-kit"

    assert parse_excluded_packages(exclude_packages=["impeccable", "ag-kit"]) == {"impeccable", "ag-kit"}
    assert parse_excluded_packages(exclude_packages=["pbakaus/impeccable,agkit"]) == {"impeccable", "ag-kit"}
    assert parse_excluded_packages(no_impeccable=True) == {"impeccable"}
    assert parse_excluded_packages(no_ag_kit=True) == {"ag-kit"}


def test_cli_init_exclude_packages(tmp_path: Path, mocker):
    mock_impeccable = mocker.patch("ag_init.workspace.stage_impeccable", side_effect=_fake_staged_impeccable)
    mock_ag_kit = mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_fake_staged_ag_kit)

    target = tmp_path / "exclude_impeccable"
    res1 = runner.invoke(app, ["--path", str(target), "--exclude", "impeccable"])
    assert res1.exit_code == 0
    assert not mock_impeccable.called
    assert mock_ag_kit.called
    assert "impeccable" in res1.stdout

    mock_impeccable.reset_mock()
    mock_ag_kit.reset_mock()
    target2 = tmp_path / "exclude_ag_kit"
    res2 = runner.invoke(app, ["--path", str(target2), "--exclude-package", "ag-kit"])
    assert res2.exit_code == 0
    assert mock_impeccable.called
    assert not mock_ag_kit.called

    mock_impeccable.reset_mock()
    mock_ag_kit.reset_mock()
    target3 = tmp_path / "exclude_both"
    res3 = runner.invoke(app, ["--path", str(target3), "--no-impeccable", "--no-ag-kit"])
    assert res3.exit_code == 0
    assert not mock_impeccable.called
    assert not mock_ag_kit.called


def test_cli_init_codex_shared_skills(tmp_path: Path, mocker):
    mocker.patch("ag_init.workspace.stage_impeccable", side_effect=_fake_staged_impeccable)
    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_fake_staged_ag_kit)

    target = tmp_path / "codex_project"
    result = runner.invoke(app, ["--path", str(target), "--codex"])
    assert result.exit_code == 0
    # Shared .agents/skills/, NEVER duplicate into .codex/skills/
    assert (target / ".agents" / "skills" / "impeccable" / "SKILL.md").is_file()
    assert not (target / ".codex" / "skills").exists()
    # Native subagent TOML and explicit workflow skill
    assert (target / ".codex" / "agents" / "orchestrator.toml").is_file()
    assert (target / ".agents" / "skills" / "ag-plan" / "SKILL.md").is_file()
    assert (target / ".agents" / "skills" / "ag-plan" / "agents" / "openai.yaml").is_file()
    agents_md = (target / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- ag-init:runtime:codex:start -->" in agents_md
    assert ".agents/skills/" in agents_md


def test_cli_init_codex_dry_run(tmp_path: Path):
    target = tmp_path / "codex_dry_run"
    result = runner.invoke(app, ["--path", str(target), "--codex", "--dry-run"])
    assert result.exit_code == 0
    clean_stdout = re.sub(r"\s+", " ", result.stdout)
    assert "codex" in clean_stdout
    assert "DRY RUN" in clean_stdout
    assert not target.exists()


def test_cli_update_codex_preserves_runtime_without_flag(tmp_path: Path, mocker):
    mocker.patch("ag_init.workspace.stage_impeccable", side_effect=_fake_staged_impeccable)
    mocker.patch("ag_init.workspace.stage_ag_kit", side_effect=_fake_staged_ag_kit)

    target = tmp_path / "codex_persist"
    res1 = runner.invoke(app, ["--path", str(target), "--codex"])
    assert res1.exit_code == 0

    # Later update WITHOUT --codex MUST preserve codex runtime!
    res2 = runner.invoke(app, ["update", "-p", str(target)])
    assert res2.exit_code == 0
    assert "<!-- ag-init:runtime:codex:start -->" in (target / "AGENTS.md").read_text(encoding="utf-8")
    assert (target / ".codex" / "agents" / "orchestrator.toml").is_file()
