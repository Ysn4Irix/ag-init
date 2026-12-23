"""Opt-in live provider integration tests (excluded from default offline pytest runs).

Run explicitly only when authenticated in the target host environment:
  AG_INIT_LIVE_NATIVE=1 uv run --extra dev pytest tests/test_live_review_optin.py -k native -s
  AG_INIT_LIVE_T3=1 uv run --extra dev pytest tests/test_live_review_optin.py -k t3 -s
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ag_init.config import ProjectConfig, ReviewConfig, save_project_config
from ag_init.review import derive_review_status, prepare_review_request, run_native_codex_review


def _make_buggy_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "live@example.com"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Live Test"], cwd=str(path), check=True, capture_output=True)
    (path / "math_util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "math_util.py"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(path), check=True, capture_output=True)
    # Introduce harmless uncommitted bug for the reviewer to catch
    (path / "math_util.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")


@pytest.mark.skipif(os.environ.get("AG_INIT_LIVE_NATIVE") != "1", reason="Opt-in live native Codex review test.")
def test_live_native_codex_review_catches_bug_and_approves_fix(tmp_path: Path):
    repo = tmp_path / "live-native"
    _make_buggy_repo(repo)
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        review=ReviewConfig(enabled=True, mode="native", model="gpt-6.3-astra", reasoning_effort="high"),
    )
    save_project_config(repo, cfg)

    prep = prepare_review_request(repo, cfg, task="live-native-add", checks_passed=True)
    assert prep["action"] == "prepared"
    r1 = run_native_codex_review(repo, cfg, prep["request"])
    assert r1["ok"] is True
    assert r1["status"] == "CHANGES_REQUESTED"

    # Fix bug and re-verify
    (repo / "math_util.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    prep2 = prepare_review_request(repo, cfg, task="live-native-add", checks_passed=True)
    r2 = run_native_codex_review(repo, cfg, prep2["request"])
    assert r2["ok"] is True
    assert r2["status"] == "APPROVED"

    # Subsequent edit invalidates approval
    (repo / "math_util.py").write_text("def add(a, b):\n    return a + b  # edit\n", encoding="utf-8")
    assert derive_review_status(repo, cfg)["fresh"] is False


@pytest.mark.skipif(os.environ.get("AG_INIT_LIVE_T3") != "1", reason="Opt-in live T3 Code handoff test.")
def test_live_t3_handoff_smoke(tmp_path: Path):
    """Requires an active T3 Code Antigravity parent session to invoke `delegate_task`."""
    repo = tmp_path / "live-t3"
    _make_buggy_repo(repo)
    cfg = ProjectConfig(
        runtimes=["antigravity", "codex"],
        t3code=True,
        review=ReviewConfig(enabled=True, mode="t3code", read_only=True, fallback="disabled"),
    )
    save_project_config(repo, cfg)
    prep = prepare_review_request(repo, cfg, task="live-t3-add", checks_passed=True)
    # Confirms read-only enforcement limitation is surfaced truthfully instead of silently bypassed.
    assert prep["status"] == "BLOCKED"
