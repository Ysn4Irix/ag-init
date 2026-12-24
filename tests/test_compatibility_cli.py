"""Tests for Phase 5: `ag-init compatibility check|sync|verify` CLI and doctor integration."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from ag_init.cli import app


def _run(root: Path, *args: str, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "-p", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-800:])
    return res


def test_compatibility_check_sync_verify_and_idempotent_second_dry_run(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()

    # Missing config -> check warns, sync refuses explicitly with exit 3
    chk_missing = _run(root, "compatibility", "check", "--json", allowed=(2,))
    data_missing = json.loads(chk_missing.output)
    assert data_missing["static_status"] == "conflicts"
    assert data_missing["live_status"] == "not_run"
    assert _run(root, "compatibility", "sync", "--dry-run", allowed=(3,)).exit_code == 3

    # Initialize workspace
    _run(root, "--runtime", "antigravity,codex", "--skip-upstream")

    # Clean verify passes with live_status: not_run
    ver_ok = _run(root, "compatibility", "verify", "--json")
    assert json.loads(ver_ok.output)["static_status"] == "pass"
    assert json.loads(ver_ok.output)["live_status"] == "not_run"

    # Doctor preserves existing fields and exposes static_status / live_status
    doc = json.loads(_run(root, "doctor", "--json").output)
    assert doc["static_status"] in ("pass", "conflicts")
    assert doc["live_status"] == "not_run"

    # Remove a generated Antigravity specialist and break a Codex TOML
    (root / ".agents" / "agents" / "debugger.md").unlink()
    (root / ".codex" / "agents" / "debugger.toml").write_text("not valid = [toml\n", encoding="utf-8")

    ver_bad = _run(root, "compatibility", "verify", "--json", allowed=(3,))
    bad_codes = {f["code"] for f in json.loads(ver_bad.output)["findings"]}
    assert "missing_antigravity_agent" in bad_codes
    assert "invalid_codex_agent" in bad_codes

    # Repair dry-run restores debugger.md without modifying disk
    dry = json.loads(_run(root, "compatibility", "sync", "--dry-run", "--json", allowed=(0, 2)).output)
    assert dry["dry_run"] is True
    assert not (root / ".agents" / "agents" / "debugger.md").exists()

    # Apply sync -> restores debugger.md (edited debugger.toml is preserved as local conflict)
    _run(root, "compatibility", "sync", allowed=(0, 2))
    assert (root / ".agents" / "agents" / "debugger.md").is_file()

    # Delete an unmodified workflow skill, sync, confirm second dry-run has no changes for it
    plan_skill = root / ".agents" / "skills" / "ag-plan" / "SKILL.md"
    plan_skill.unlink()
    _run(root, "compatibility", "sync", allowed=(0, 2))
    assert plan_skill.is_file()
    second_dry = json.loads(_run(root, "compatibility", "sync", "--dry-run", "--json", allowed=(0, 2)).output)
    assert ".agents/skills/ag-plan/SKILL.md" not in second_dry["add"]
    assert ".agents/skills/ag-plan/SKILL.md" not in second_dry["update"]


def test_compatibility_detects_duplicates_legacy_hooks_invalid_files_and_review_trigger(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    _run(root, "--runtime", "antigravity,codex", "--t3code", "--skip-upstream")

    # Enable t3code review mode via config edit without running anything live
    import yaml

    cfg_path = root / ".ag-init" / "config.yaml"
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg_data["review"] = {"enabled": True, "mode": "t3code"}
    cfg_path.write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")

    # Add competing duplicate skill under .agent/skills/ (never executed)
    dup_skill = root / ".agent" / "skills" / "clean-code"
    dup_skill.mkdir(parents=True)
    (dup_skill / "SKILL.md").write_text("---\nname: clean-code\n---\n", encoding="utf-8")

    # Inject duplicate native review hook alongside t3code review mode
    hooks_path = root / ".agents" / "hooks.json"
    hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    hooks_data["ag-init-review"] = {
        "enabled": True,
        "Stop": [{"hooks": [{"type": "command", "command": "ag-init review hook"}]}],
    }
    hooks_path.write_text(json.dumps(hooks_data, indent=2), encoding="utf-8")

    chk = json.loads(_run(root, "compatibility", "check", "--json", allowed=(2,)).output)
    codes = {f["code"] for f in chk["findings"]}
    assert "duplicate_skill" in codes
    assert "duplicate_review_trigger" in codes
    assert chk["live_status"] == "not_run"

    # Legacy flat hooks detected as warning and migrated safely by sync
    hooks_path.write_text(
        json.dumps(
            {
                "$schema": "https://ag-kit.dev/hooks.json",
                "enabled": True,
                "PreToolUse": [
                    {
                        "matcher": "run_command",
                        "command": "node .agents/hooks/validate-tool-call.mjs",
                        "timeout": 10,
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    chk_flat = json.loads(_run(root, "compatibility", "check", "--json", allowed=(2,)).output)
    assert "legacy_antigravity_hooks" in {f["code"] for f in chk_flat["findings"]}

    # Invalid YAML frontmatter in Antigravity agent + non-object hooks.json -> exit 3
    (root / ".agents" / "agents" / "debugger.md").write_text("---\nname: [unterminated\n---\n", encoding="utf-8")
    hooks_path.write_text("[]\n", encoding="utf-8")
    ver_err = json.loads(_run(root, "compatibility", "verify", "--json", allowed=(3,)).output)
    err_codes = {f["code"] for f in ver_err["findings"]}
    assert "invalid_antigravity_agent" in err_codes
    assert "invalid_hooks_json" in err_codes
    assert ver_err["static_status"] == "errors"
