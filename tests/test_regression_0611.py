"""Offline regression checks for ag-init 0.6.11.

All projects are temporary. The tests inspect registration JSON and never execute hooks.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ag_init.cli import app

DEPLOY = ".agents/skills/ag-deploy"
LITE = ("update", "--profile", "lite", "--skip-upstream")
DISABLE = ("update", "--no-codex-hooks", "--skip-upstream")
LINK = "Read [deployment](../ag-deploy/SKILL.md)."


def invoke(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-450:])
    return result.exit_code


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


def write_team(root, folder, body):
    f = root / folder / "team-review/SKILL.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("---\nname: team-review\ndescription: Team checks\n---\n" + body + "\n", encoding="utf-8")
    return f


@pytest.mark.parametrize("case", ["ordinary", "reference", "unreadable"])
def test_disable_is_consistent_and_retryable(root, case, monkeypatch):
    invoke(root, "--codex", "--codex-hooks", "--skip-upstream")
    hooks = root / ".codex/hooks.json"
    guard = root / ".codex/hooks/ag_init_guard.py"
    state = root / ".ag-init/state.json"

    def registered():
        return hooks.is_file() and "ag_init_guard.py" in hooks.read_text(encoding="utf-8")

    assert registered() and guard.is_file()
    body = "Inspect `.codex/hooks.json`." if case == "reference" else "Inspect local rules."
    team = write_team(root, ".agents/skills", body)
    original = Path.read_text

    def restricted(path, *args, **kwargs):
        if path == team:
            raise PermissionError("temporary read failure")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if case == "unreadable":
            patch.setattr(Path, "read_text", restricted)
        first = invoke(root, *DISABLE, allowed=(0, 2))
    before_retry = (registered(), guard.exists(), json.loads(state.read_bytes()).get("codex_hook_registration_owned"))
    team.unlink()
    retry = invoke(root, *DISABLE, allowed=(0, 2))
    if before_retry[0]:
        assert first == 2 and before_retry[1:] == (True, True), ("inconsistent retained guard", before_retry)
    assert retry == 0 and not registered() and not guard.exists(), (first, retry, before_retry)


def manual_policy(root):
    path = root / DEPLOY / "agents/openai.yaml"
    return path.is_file() and yaml.safe_load(path.read_bytes())["policy"]["allow_implicit_invocation"] is False


@pytest.mark.parametrize("case", ["unchanged", "new-link", "dropped-link"])
def test_profile_switch_uses_incoming_team_skill(root, case):
    invoke(root, "--codex", "--skip-upstream")
    spec = dict(
        source_type="local_skill",
        source="custom_skills/team-review",
        destination=".agents/skills/team-review",
        skills=["team-review"],
        runtimes=["codex"],
        version="1.0.0",
    )
    (root / ".ag-init/packages.yaml").write_text(
        json.dumps({"schema_version": 1, "packages": {"team-review": spec}}), encoding="utf-8"
    )
    write_team(root, "custom_skills", LINK if case != "new-link" else "Original instructions.")
    invoke(root, "packages", "install", "team-review", "--skip-upstream")
    write_team(root, "custom_skills", "No workflow needed." if case == "dropped-link" else LINK)
    team = root / ".agents/skills/team-review/SKILL.md"
    workflow = root / DEPLOY / "SKILL.md"
    before = team.read_bytes()
    preview = invoke(root, *LITE, "--dry-run", allowed=(0, 2))
    assert team.read_bytes() == before and workflow.is_file() and manual_policy(root)
    applied = invoke(root, *LITE, allowed=(0, 2))
    assert preview == applied
    if case == "dropped-link":
        assert applied == 0 and not workflow.exists() and LINK not in team.read_text(encoding="utf-8")
    else:
        assert workflow.is_file() and manual_policy(root), ("linked workflow lost", preview, applied)


@pytest.mark.parametrize("edited", [False, True], ids=["clean", "local-edit"])
def test_lite_preserves_policy_of_edited_workflow(root, edited):
    invoke(root, "--codex", "--skip-upstream")
    wrapper = root / DEPLOY / "SKILL.md"
    assert manual_policy(root)
    if edited:
        wrapper.write_bytes(wrapper.read_bytes() + b"\nReview release notes.\n")
    original = wrapper.read_bytes()
    code = invoke(root, *LITE, allowed=(0, 2))
    if edited:
        assert wrapper.read_bytes() == original
        assert manual_policy(root), "Retained workflow lost its explicit-only policy"
    else:
        assert code == 0 and not wrapper.exists() and not (root / DEPLOY / "agents/openai.yaml").exists()
