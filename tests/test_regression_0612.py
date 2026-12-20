"""Offline review regression checks for ag-init 0.6.12, using pytest temporary projects.

Set AG_INIT_0611_CLI to an absolute 0.6.11 executable for real upgrade fixtures on a
non-root POSIX machine. Otherwise the two affected states are reproduced locally.
No hooks are run.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from ag_init.cli import app

INIT = ("--codex", "--codex-hooks", "--skip-upstream")
DISABLE = ("update", "--no-codex-hooks", "--skip-upstream")
HOOKS = ".codex/hooks.json"
SCRIPT = ".codex/hooks/ag_init_guard.py"


def run(root, *args, allowed=(0,)):
    result = CliRunner().invoke(app, [*args, "-p", str(root)])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    assert result.exit_code in allowed, (result.exit_code, result.output[-440:])
    return result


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


def skill(folder, name, body):
    f = folder / name / "SKILL.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(f"---\nname: {name}\ndescription: Team checks\n---\n{body}\n", encoding="utf-8")
    return f


@pytest.mark.parametrize("mentions_file", [False, True], ids=["ordinary", "file-link"])
def test_shared_hook_file_can_keep_user_command_on_disable(root, mentions_file):
    run(root, *INIT)
    file = root / HOOKS
    data = json.loads(file.read_bytes())
    other = {"type": "command", "command": "python scripts/user_audit.py"}
    data["hooks"]["PreToolUse"][0]["hooks"].append(other)
    file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if mentions_file:
        skill(root / ".agents/skills", "team-review", "Review local hooks in `.codex/hooks.json`.")
    before = file.read_bytes()
    preview = run(root, *DISABLE, "--dry-run", allowed=(0, 2))
    assert file.read_bytes() == before
    applied = run(root, *DISABLE, allowed=(0, 2))
    remaining = json.loads(file.read_bytes())["hooks"]["PreToolUse"]
    assert any(other in group["hooks"] for group in remaining)
    assert preview.exit_code == applied.exit_code == 0
    assert SCRIPT not in file.read_text(encoding="utf-8") and not (root / SCRIPT).exists()


def affected_upgrade(root, dangling):
    old = os.environ.get("AG_INIT_0611_CLI")
    if old and os.name == "posix" and os.geteuid() != 0:
        assert Path(old).is_absolute()
        subprocess.run([old, *INIT, "-p", str(root)], check=True, capture_output=True)
        team = skill(
            root / ".agents/skills",
            "team-review",
            "Read `.codex/hooks.json`." if dangling else "Team checks.",
        )
        if not dangling:
            team.parent.chmod(0)
        try:
            failed = subprocess.run([old, *DISABLE, "-p", str(root)], capture_output=True)
            assert failed.returncode == 2
        finally:
            team.parent.chmod(0o755)
        team.unlink()
    else:
        run(root, *INIT)
        cfg = root / ".ag-init/config.yaml"
        obj = yaml.safe_load(cfg.read_bytes())
        obj["codex"]["hooks"] = False
        cfg.write_text(yaml.safe_dump(obj), encoding="utf-8")
        state = root / ".ag-init/state.json"
        obj = json.loads(state.read_bytes())
        obj["codex_hook_registration_owned"] = False
        if dangling:
            (root / SCRIPT).unlink()
            obj["managed_files"].pop(SCRIPT, None)
        state.write_text(json.dumps(obj), encoding="utf-8")
    assert (root / SCRIPT).exists() != dangling
    assert SCRIPT in (root / HOOKS).read_text(encoding="utf-8")
    assert json.loads((root / ".ag-init/state.json").read_bytes())["codex_hook_registration_owned"] is False


@pytest.mark.parametrize("dangling", [False, True], ids=["still-registered", "missing-script"])
def test_legacy_disable_cannot_silently_succeed(root, dangling):
    affected_upgrade(root, dangling)
    run(root, "update", "--skip-upstream", allowed=(0, 2, 3))
    retry = run(root, *DISABLE, allowed=(0, 2, 3))
    doctor = run(root, "doctor", "--json", allowed=(0, 2, 3))
    if (root / HOOKS).is_file() and SCRIPT in (root / HOOKS).read_text(encoding="utf-8"):
        assert retry.exit_code != 0 or "remains registered" in " ".join(retry.output.split()), (
            "Disable reported success while the old command remained registered"
        )
        assert any("hook" in str(f).lower() for f in json.loads(doctor.output)["findings"])


@pytest.mark.parametrize("reference", ["none", "base", "bridge"])
def test_updating_local_package_keeps_transitive_sources(root, reference):
    run(root, "--codex", "--skip-upstream")
    spec = dict(
        source_type="local_skill",
        source="custom_skills/team-pack",
        destination=".agents/skills/team-pack",
        skills=["bridge", "base", "other"],
        runtimes=["codex"],
        version="1.0.0",
    )
    (root / ".ag-init/packages.yaml").write_text(
        json.dumps({"schema_version": 1, "packages": {"team-pack": spec}}), encoding="utf-8"
    )
    src = root / spec["source"]
    base = skill(src, "base", "Base instructions")
    bridge = skill(src, "bridge", "Follow [base](../base/SKILL.md).")
    skill(src, "other", "A remaining skill")
    run(root, "packages", "install", "team-pack", "--skip-upstream")
    if reference != "none":
        skill(root / ".agents/skills", "team-review", f"Read [guide](../team-pack/{reference}/SKILL.md).")
    dest = root / spec["destination"]
    base.unlink()
    bridge.unlink()
    args = ("update", "--skip-upstream")
    preview = run(root, *args, "--dry-run", allowed=(0, 2))
    assert all((dest / n / "SKILL.md").exists() for n in ("base", "bridge"))
    applied = run(root, *args, allowed=(0, 2))
    assert preview.exit_code == applied.exit_code
    if reference == "none":
        assert applied.exit_code == 0 and not (dest / "base/SKILL.md").exists()
    else:
        assert (dest / reference / "SKILL.md").is_file()
        assert (dest / "base/SKILL.md").is_file(), "Retained bridge lost its required base skill"
