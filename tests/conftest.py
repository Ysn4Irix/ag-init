"""Shared pytest fixtures and helpers for ag-init tests."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ag_init.config import (
    InstalledPackageState,
    load_project_state,
    save_project_state,
)
from ag_init.fs_ops import sha256_bytes

LEGACY_ANTISLOP_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "antislop_skills"


@pytest.fixture(autouse=True)
def _redirect_legacy_antislop_bundled_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point legacy antislop fixture helpers at tests/fixtures/antislop_skills (not shipped in wheel)."""
    monkeypatch.setattr("ag_init.runner.get_bundled_skills_dir", lambda: LEGACY_ANTISLOP_FIXTURE_DIR)


def seed_legacy_antislop(root: Path) -> None:
    """Seed an already-initialized workspace with managed legacy antislop-ai skills for removal/migration tests."""
    dest_root = root / ".agents" / "skills"
    dest_root.mkdir(parents=True, exist_ok=True)
    state = load_project_state(root)
    skills: list[str] = []
    for item in sorted(LEGACY_ANTISLOP_FIXTURE_DIR.iterdir()):
        if not item.is_dir():
            continue
        skills.append(item.name)
        target_dir = dest_root / item.name
        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.copytree(item, target_dir)
        for src_file in sorted(target_dir.rglob("*")):
            if src_file.is_file():
                rel = src_file.relative_to(root).as_posix()
                state.record_file(
                    rel,
                    sha256_bytes(src_file.read_bytes()),
                    owner="antislop-ai",
                    source_package="antislop-ai",
                    managed=True,
                )
    state.packages["antislop-ai"] = InstalledPackageState(
        id="antislop-ai",
        version="3.2.21",
        source="bundled",
        installed_at=datetime.now(timezone.utc).isoformat(),
        destination=".agents/skills",
        skills=sorted(skills),
    )
    save_project_state(root, state)
