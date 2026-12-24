"""Phase 1 tests for Antigravity native PreToolUse guard wrapper, migration, and diagnostics."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ag_init.adapters.antigravity import (
    ANTIGRAVITY_GUARD_GROUP_NAME,
    ANTIGRAVITY_GUARD_WRAPPER_REL,
    ANTIGRAVITY_REVIEW_HOOK_NAME,
    ANTIGRAVITY_VALIDATOR_REL,
    get_antigravity_guard_wrapper_bytes,
    inspect_antigravity_hooks,
    merge_antigravity_hooks_json,
)
from ag_init.cli import app
from ag_init.diagnostics import run_doctor

VALIDATOR_TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "ag_init"
    / "templates"
    / "agents_template"
    / "hooks"
    / "validate-tool-call.mjs"
)


def _node_path() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed on PATH")
    return node


def _run_wrapper(wrapper: Path, stdin_text: str) -> tuple[int, dict, str]:
    node = _node_path()
    proc = subprocess.run(
        [node, str(wrapper)],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, f"Expected exactly 1 JSON decision line on stdout, got: {proc.stdout!r}"
    return proc.returncode, json.loads(lines[0]), proc.stderr


def test_guard_wrapper_allow_deny_malformed_and_missing_evaluator(tmp_path: Path):
    # Deliberately use spaces and Unicode in the directory path (Windows & POSIX)
    hooks_dir = tmp_path / "demo project é" / ".agents" / "hooks"
    hooks_dir.mkdir(parents=True)
    wrapper = hooks_dir / "ag-init-guard.mjs"
    validator = hooks_dir / "validate-tool-call.mjs"
    wrapper.write_bytes(get_antigravity_guard_wrapper_bytes())
    validator.write_bytes(VALIDATOR_TEMPLATE.read_bytes())

    # Allow harmless command (native Antigravity envelope)
    _, allow_out, allow_err = _run_wrapper(
        wrapper,
        json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "echo hello"}}}),
    )
    assert allow_out == {"decision": "allow"}
    assert allow_err == ""

    # Deny destructive commands without echoing raw command text
    for dangerous in ("rm -rf /", "mkfs.ext4 /dev/sda1", "format C:", "Remove-Item -Recurse -Force C:\\"):
        _, deny_out, deny_err = _run_wrapper(
            wrapper,
            json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": dangerous}}}),
        )
        assert deny_out["decision"] == "deny", dangerous
        assert "Blocked by AG Kit" in deny_out["reason"]
        assert dangerous not in deny_out["reason"]
        assert dangerous not in deny_err

    # Empty stdin -> allow
    _, empty_out, _ = _run_wrapper(wrapper, "")
    assert empty_out == {"decision": "allow"}

    # Malformed JSON -> single JSON allow on stdout + warning on stderr
    _, bad_out, bad_err = _run_wrapper(wrapper, "{not valid json")
    assert bad_out == {"decision": "allow"}
    assert "malformed JSON" in bad_err

    # Missing evaluator -> explicit deny on stdout + error on stderr
    validator.unlink()
    _, miss_out, miss_err = _run_wrapper(
        wrapper,
        json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "echo safe"}}}),
    )
    assert miss_out["decision"] == "deny"
    assert "unavailable" in miss_out["reason"].lower()
    assert "echo safe" not in miss_err


def test_legacy_flat_migration_and_mixed_conflict_refusal():
    legacy_enabled = json.dumps(
        {
            "$schema": "hooks/antigravity-hooks.schema.json",
            "enabled": True,
            "PreToolUse": [
                {"matcher": "run_command", "command": "node .agents/hooks/validate-tool-call.mjs", "timeout": 10}
            ],
        }
    )
    merged, changed, warnings, owns = merge_antigravity_hooks_json(
        legacy_enabled, enable_guard_hook=True, enable_review_hook=False
    )
    assert changed is True and owns is False
    assert merged is not None
    data = json.loads(merged)
    assert "$schema" not in data and "enabled" not in data
    assert data[ANTIGRAVITY_GUARD_GROUP_NAME]["enabled"] is True
    assert data[ANTIGRAVITY_GUARD_GROUP_NAME]["PreToolUse"][0]["hooks"][0]["command"] == (
        f"node {ANTIGRAVITY_GUARD_WRAPPER_REL}"
    )
    assert any("activates the previously ineffective" in w for w in warnings)

    # Disabled flat layout preserves enabled: false
    legacy_disabled = json.dumps(
        {
            "$schema": "hooks/antigravity-hooks.schema.json",
            "enabled": False,
            "PreToolUse": [
                {"matcher": "run_command", "command": "node .agents/hooks/validate-tool-call.mjs", "timeout": 10}
            ],
        }
    )
    merged_dis, changed_dis, warnings_dis, _ = merge_antigravity_hooks_json(
        legacy_disabled, enable_guard_hook=True, enable_review_hook=False
    )
    assert changed_dis is True
    assert json.loads(merged_dis)[ANTIGRAVITY_GUARD_GROUP_NAME]["enabled"] is False
    assert not any("activates" in w for w in warnings_dis)

    # Mixed/custom flat layout is refused safely with manual guidance
    mixed = json.dumps(
        {
            "$schema": "hooks/antigravity-hooks.schema.json",
            "enabled": True,
            "PreToolUse": [
                {"matcher": "run_command", "command": "node .agents/hooks/validate-tool-call.mjs", "timeout": 10},
                {"matcher": "custom", "command": "node custom.mjs", "timeout": 5},
            ],
        }
    )
    res_mix, changed_mix, warnings_mix, _ = merge_antigravity_hooks_json(
        mixed, enable_guard_hook=True, enable_review_hook=True
    )
    assert res_mix is None and changed_mix is False
    assert any("mixes flat" in w for w in warnings_mix)


def test_guard_survives_review_toggles_and_preserves_user_hooks(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(root), check=True, capture_output=True)

    runner = CliRunner()
    res = runner.invoke(app, ["--runtime", "antigravity,codex", "--skip-upstream", "-p", str(root)])
    assert res.exit_code == 0, res.output

    hooks_file = root / ".agents" / "hooks.json"
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert "$schema" not in data and "enabled" not in data
    assert ANTIGRAVITY_GUARD_GROUP_NAME in data
    assert ANTIGRAVITY_REVIEW_HOOK_NAME not in data
    assert (root / Path(*ANTIGRAVITY_GUARD_WRAPPER_REL.split("/"))).is_file()
    assert (root / Path(*ANTIGRAVITY_VALIDATOR_REL.split("/"))).is_file()

    # Add an unrelated user named hook group
    user_group = {"enabled": True, "PostToolUse": [{"matcher": "edit_file", "hooks": [{"type": "command", "command": "echo ok"}]}]}
    data["user-hook"] = user_group
    hooks_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    # Toggle native review on -> guard + user-hook survive + review added
    assert runner.invoke(app, ["review", "enable", "--mode", "native", "-p", str(root)]).exit_code == 0
    d1 = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert d1["user-hook"] == user_group
    assert ANTIGRAVITY_GUARD_GROUP_NAME in d1
    assert ANTIGRAVITY_REVIEW_HOOK_NAME in d1

    # Switch to T3 mode -> review removed, guard + user-hook survive
    assert runner.invoke(app, ["review", "enable", "--mode", "t3code", "-p", str(root)]).exit_code == 0
    d2 = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert d2["user-hook"] == user_group
    assert ANTIGRAVITY_GUARD_GROUP_NAME in d2
    assert ANTIGRAVITY_REVIEW_HOOK_NAME not in d2

    # Repeated run is idempotent
    before = hooks_file.read_text(encoding="utf-8")
    assert runner.invoke(app, ["update", "--skip-upstream", "-p", str(root)]).exit_code == 0
    assert hooks_file.read_text(encoding="utf-8") == before


def test_doctor_reports_flat_mixed_disabled_missing_wrapper_evaluator_and_node(tmp_path: Path, monkeypatch):
    root = tmp_path / "docproj"
    hooks_file = root / ".agents" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)

    # Legacy flat
    hooks_file.write_text(
        json.dumps(
            {
                "$schema": "hooks/antigravity-hooks.schema.json",
                "enabled": True,
                "PreToolUse": [
                    {"matcher": "run_command", "command": "node .agents/hooks/validate-tool-call.mjs", "timeout": 10}
                ],
            }
        ),
        encoding="utf-8",
    )
    codes = {f["code"] for f in run_doctor(root)["findings"]}
    assert "legacy_antigravity_hooks" in codes
    assert "antigravity_guard_missing_evaluator" in codes
    assert "antigravity_guard_unverified_live" in codes

    # Native named with missing wrapper & missing node
    hooks_file.write_text(
        json.dumps(
            {
                ANTIGRAVITY_GUARD_GROUP_NAME: {
                    "enabled": True,
                    "PreToolUse": [
                        {"matcher": "run_command", "hooks": [{"type": "command", "command": f"node {ANTIGRAVITY_GUARD_WRAPPER_REL}", "timeout": 10}]}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    from ag_init.runner import Prerequisites

    monkeypatch.setattr(
        "ag_init.diagnostics.check_prerequisites",
        lambda: Prerequisites(node_available=False, npx_available=False, git_available=True, warnings=[]),
    )
    codes2 = {f["code"] for f in run_doctor(root)["findings"]}
    assert "antigravity_guard_missing_wrapper" in codes2
    assert "antigravity_guard_missing_node" in codes2

    # Disabled guard
    hooks_file.write_text(json.dumps({ANTIGRAVITY_GUARD_GROUP_NAME: {"enabled": False, "PreToolUse": []}}), encoding="utf-8")
    codes3 = {f["code"] for f in run_doctor(root)["findings"]}
    assert "antigravity_guard_disabled" in codes3
    assert inspect_antigravity_hooks(json.loads(hooks_file.read_text(encoding="utf-8")))["guard_enabled"] is False
