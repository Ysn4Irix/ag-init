"""Offline tests for T3 Code project integration, t3.json merges, modes, and diagnostics."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ag_init.cli import app
from ag_init.t3code import T3_REVIEW_SKILL_REL, T3_REVIEW_START, merge_t3_json


def _run(root: Path, *args: str, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "-p", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-800:])
    return res


def _init_git(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(root), check=True, capture_output=True)


def test_t3code_with_reviews_disabled_has_no_review_triggers_or_skill(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)

    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")
    t3_data = json.loads((root / "t3.json").read_text(encoding="utf-8"))
    assert t3_data["$schema"] == "https://t3.codes/schema/t3.json"
    names = [s["name"] for s in t3_data["scripts"]]
    assert names == ["Doctor"]
    assert not (root / T3_REVIEW_SKILL_REL).exists()
    # ag-kit ships its own .agents/hooks.json, but it must NOT contain any ag-init review Stop hook
    if (root / ".agents" / "hooks.json").exists():
        from ag_init.adapters.antigravity import antigravity_hooks_has_review

        assert not antigravity_hooks_has_review(json.loads((root / ".agents" / "hooks.json").read_text(encoding="utf-8")))
    assert T3_REVIEW_START not in (root / "AGENTS.md").read_text(encoding="utf-8")

    # Repeated init is idempotent
    before = (root / "t3.json").read_text(encoding="utf-8")
    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")
    assert (root / "t3.json").read_text(encoding="utf-8") == before


def test_t3_json_preserves_user_scripts_and_reports_collision(tmp_path: Path):
    existing = json.dumps(
        {
            "$schema": "https://t3.codes/schema/t3.json",
            "defaultThreadEnvMode": "worktree",
            "scripts": [
                {"name": "Dev", "command": "pnpm dev", "icon": "play"},
                {"name": "doctor", "command": "custom-doctor", "icon": "build"},
            ],
        }
    )
    merged, changed, warnings, conflicts, owned = merge_t3_json(
        existing,
        include_doctor=True,
        include_review_actions=True,
    )
    assert changed is True
    assert any("collides" in c for c in conflicts)
    data = json.loads(merged)
    assert data["defaultThreadEnvMode"] == "worktree"
    by_name = {s["name"]: s["command"] for s in data["scripts"]}
    assert by_name["Dev"] == "pnpm dev"
    assert by_name["doctor"] == "custom-doctor"
    assert "Review status" in by_name
    assert "Review history" in by_name
    assert "Doctor" not in owned


def test_mode_switching_preserves_user_hooks_and_keeps_single_trigger(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)

    # Seed a user Antigravity hook and a user t3.json script
    ag_hooks = root / ".agents" / "hooks.json"
    ag_hooks.parent.mkdir(parents=True)
    user_hook = {"enabled": True, "Stop": [{"type": "command", "command": "echo user", "timeout": 5}]}
    ag_hooks.write_text(json.dumps({"user-hook": user_hook}), encoding="utf-8")
    (root / "t3.json").write_text(
        json.dumps({"scripts": [{"name": "Test", "command": "pytest -q"}]}),
        encoding="utf-8",
    )

    # Enable T3 Code mode
    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")
    _run(root, "review", "enable", "--mode", "t3code")
    assert (root / T3_REVIEW_SKILL_REL).is_file()
    assert T3_REVIEW_START in (root / "AGENTS.md").read_text(encoding="utf-8")
    assert "ag-init-review" not in json.loads(ag_hooks.read_text(encoding="utf-8"))
    assert ".ag-review/" in (root / ".gitignore").read_text(encoding="utf-8")
    t3_names = [s["name"] for s in json.loads((root / "t3.json").read_text(encoding="utf-8"))["scripts"]]
    assert {"Test", "Doctor", "Review status", "Review history"} <= set(t3_names)

    # Switch to native mode -> removes T3 skill & block, installs Stop hook, keeps user hook & scripts
    _run(root, "review", "enable", "--mode", "native")
    assert not (root / T3_REVIEW_SKILL_REL).exists()
    assert T3_REVIEW_START not in (root / "AGENTS.md").read_text(encoding="utf-8")
    hooks_data = json.loads(ag_hooks.read_text(encoding="utf-8"))
    assert hooks_data["user-hook"] == user_hook
    assert "ag-init-review" in hooks_data

    # Repeated enable is idempotent
    _run(root, "review", "enable", "--mode", "native")
    assert set(json.loads(ag_hooks.read_text(encoding="utf-8")).keys()) == {
        "user-hook",
        "ag-init-guard",
        "ag-init-review",
    }

    # Disable removes managed Stop hook and review actions, preserving user hook, guard, Test, and Doctor
    _run(root, "review", "disable")
    hooks_after = json.loads(ag_hooks.read_text(encoding="utf-8"))
    assert hooks_after["user-hook"] == user_hook
    assert "ag-init-guard" in hooks_after
    assert "ag-init-review" not in hooks_after
    t3_after = [s["name"] for s in json.loads((root / "t3.json").read_text(encoding="utf-8"))["scripts"]]
    assert "Test" in t3_after and "Doctor" in t3_after
    assert "Review status" not in t3_after
    assert "Review history" not in t3_after

    # Doctor passes cleanly even when optional codex/t3 binaries are absent
    doc = _run(root, "doctor", "--json")
    report = json.loads(doc.output)
    assert report["summary"]["errors"] == 0


def test_doctor_flags_duplicate_trigger_and_read_only_limitation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)

    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")
    _run(root, "review", "enable", "--mode", "t3code")
    # Simulate leftover native Stop hook in T3 mode
    ag_hooks = root / ".agents" / "hooks.json"
    ag_hooks.parent.mkdir(parents=True, exist_ok=True)
    ag_hooks.write_text(json.dumps({"ag-init-review": {"enabled": True, "Stop": []}}), encoding="utf-8")

    doc = _run(root, "doctor", "--json", allowed=(0, 2, 3))
    codes = {f["code"] for f in json.loads(doc.output)["findings"]}
    assert "duplicate_review_trigger" in codes
    assert "t3_read_only_unverified" in codes


def test_profile_switch_preserves_custom_skill_and_t3_actions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    _init_git(root)

    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")
    custom_skill = root / ".agents" / "skills" / "team-custom" / "SKILL.md"
    custom_skill.parent.mkdir(parents=True)
    custom_skill.write_text("---\nname: team-custom\ndescription: local\n---\nKeep me.\n", encoding="utf-8")

    _run(root, "update", "--profile", "lite", "--skip-upstream", "--dry-run")
    _run(root, "update", "--profile", "lite", "--skip-upstream")
    assert custom_skill.is_file()
    assert "Doctor" in [s["name"] for s in json.loads((root / "t3.json").read_text(encoding="utf-8"))["scripts"]]
