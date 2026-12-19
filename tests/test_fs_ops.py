"""Tests for _toml and fs_ops (P0 safety, backups, 3-way merge, rollback)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ag_init import _toml
from ag_init.fs_ops import (
    BACKUP_DIR_NAME,
    EXTERNAL_BACKUP_DIR_NAME,
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    ChangePlan,
    PathSafetyError,
    PlanEntry,
    apply_plan,
    build_restore_plan,
    classify_three_way,
    create_backup_snapshot,
    list_backups,
    resolve_safe_path,
    restore_backup,
    sha256_bytes,
)


def test_toml_round_trip():
    data = {
        "name": "backend-specialist",
        "description": "Senior backend specialist",
        "developer_instructions": "Line 1\nLine 2\nFollow C:\\path\\rules.",
        "enabled": True,
        "count": 3,
        "mcp_servers": {
            "context7": {
                "command": "npx",
                "args": ["-y", "@upstash/context7-mcp"],
            }
        },
    }
    rendered = _toml.dumps(data)
    parsed = _toml.loads(rendered)
    assert parsed["name"] == "backend-specialist"
    assert parsed["developer_instructions"] == "Line 1\nLine 2\nFollow C:\\path\\rules."
    assert parsed["mcp_servers"]["context7"]["args"] == ["-y", "@upstash/context7-mcp"]


def test_toml_invalid_raises():
    with pytest.raises(_toml.TOMLDecodeError):
        _toml.loads("[broken\nkey = ")


def test_resolve_safe_path_rejects_traversal_and_absolute(tmp_path: Path):
    for bad in ("../escape.txt", "sub/../../escape.txt", "/etc/passwd", "C:/Windows/win.ini", "a\x00b"):
        with pytest.raises(PathSafetyError):
            resolve_safe_path(tmp_path, bad)

    safe = resolve_safe_path(tmp_path, "sub/file.txt")
    assert safe == (tmp_path / "sub" / "file.txt").resolve()


def test_resolve_safe_path_rejects_symlink(tmp_path: Path):
    outside = tmp_path.parent / f"{tmp_path.name}_outside"
    outside.mkdir(exist_ok=True)
    secret = outside / "secret.txt"
    secret.write_text("do-not-touch", encoding="utf-8")

    link = tmp_path / "linked_dir"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation not permitted in this environment")

    with pytest.raises(PathSafetyError):
        resolve_safe_path(tmp_path, "linked_dir/secret.txt")


def test_resolve_safe_path_rejects_windows_reparse_point(tmp_path: Path, monkeypatch):
    """Verify Windows junction / reparse point attribute (0x400) is rejected on any ancestor."""
    import types
    import os as _os

    junction_dir = tmp_path / "junction_dir"
    junction_dir.mkdir()
    real_lstat = _os.lstat

    def fake_lstat(path):
        st = real_lstat(path)
        if Path(path) == junction_dir:
            return types.SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x0400)
        return st

    monkeypatch.setattr("ag_init.fs_ops.os.lstat", fake_lstat)
    with pytest.raises(PathSafetyError, match="symlink or junction"):
        resolve_safe_path(tmp_path, "junction_dir/target.md")


def test_unique_backup_snapshots_same_second_and_external_preserved(tmp_path: Path):
    (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
    ext_dir = tmp_path / EXTERNAL_BACKUP_DIR_NAME
    ext_dir.mkdir()
    (ext_dir / "other.bak").write_text("external", encoding="utf-8")

    s1 = create_backup_snapshot(tmp_path, ["a.txt"], reason="op1")
    s2 = create_backup_snapshot(tmp_path, ["a.txt"], reason="op2")
    assert s1.id != s2.id

    items = list_backups(tmp_path)
    ids = {i.id for i in items}
    assert s1.id in ids
    assert s2.id in ids
    assert "other.bak" in ids
    assert any(i.source == "external" and not i.restorable for i in items)


def test_backup_preview_and_restore_preserves_current_state(tmp_path: Path):
    target = tmp_path / "AGENTS.md"
    target.write_bytes(b"original bytes\r\n")

    plan = ChangePlan(
        root=tmp_path,
        reason="update",
        entries=[
            PlanEntry(rel_path="AGENTS.md", action="update", content=b"modified bytes\n"),
            PlanEntry(rel_path="new_dir/created.txt", action="add", content=b"new file\n"),
        ],
    )
    report = apply_plan(plan)
    assert report.exit_code == EXIT_OK
    assert report.backup_id is not None
    assert (tmp_path / "new_dir" / "created.txt").exists()

    # Preview must be side-effect free
    preview = build_restore_plan(tmp_path, report.backup_id)
    assert {e.rel_path: e.action for e in preview.entries} == {
        "AGENTS.md": "update",
        "new_dir/created.txt": "remove",
    }
    assert target.read_bytes() == b"modified bytes\n"

    # Restore preserves current state in a new backup snapshot first
    backups_before = len(list_backups(tmp_path))
    restore_rep = restore_backup(tmp_path, report.backup_id)
    assert restore_rep.exit_code == EXIT_OK
    assert restore_rep.backup_id is not None
    assert restore_rep.backup_id != report.backup_id
    assert len(list_backups(tmp_path)) == backups_before + 1
    assert target.read_bytes() == b"original bytes\r\n"
    assert not (tmp_path / "new_dir" / "created.txt").exists()


def test_apply_plan_rolls_back_on_partial_failure_including_new_files(tmp_path: Path):
    existing = tmp_path / "keep.txt"
    existing.write_bytes(b"original-keep")

    plan = ChangePlan(
        root=tmp_path,
        reason="failing-op",
        entries=[
            PlanEntry(rel_path="keep.txt", action="update", content=b"updated-keep"),
            PlanEntry(rel_path="fresh/new.txt", action="add", content=b"created-before-fail"),
            PlanEntry(rel_path="boom.txt", action="add", content=b"fail-here"),
        ],
    )

    def flaky_writer(path: Path, data: bytes) -> None:
        if path.name == "boom.txt":
            raise OSError("simulated disk full")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    report = apply_plan(plan, writer=flaky_writer)
    assert report.exit_code == EXIT_ERROR
    assert report.rolled_back is True
    assert existing.read_bytes() == b"original-keep"
    assert not (tmp_path / "fresh" / "new.txt").exists()
    assert not (tmp_path / "fresh").exists()
    assert not (tmp_path / "boom.txt").exists()


def test_apply_plan_dry_run_and_noop_create_no_backups(tmp_path: Path):
    plan_add = ChangePlan(
        root=tmp_path,
        reason="dry",
        entries=[PlanEntry(rel_path="a.txt", action="add", content=b"hello")],
    )
    dry_report = apply_plan(plan_add, dry_run=True)
    assert dry_report.dry_run is True
    assert not (tmp_path / "a.txt").exists()
    assert not (tmp_path / BACKUP_DIR_NAME).exists()

    plan_noop = ChangePlan(
        root=tmp_path,
        reason="noop",
        entries=[PlanEntry(rel_path="a.txt", action="noop")],
    )
    noop_report = apply_plan(plan_noop, dry_run=False)
    assert noop_report.backup_id is None
    assert not (tmp_path / BACKUP_DIR_NAME).exists()


def test_three_way_merge_matrix():
    base = b"v1"
    base_h = sha256_bytes(base)
    local = b"v1-local"
    up = b"v2-upstream"

    # Unchanged
    assert classify_three_way(base_h, base, base)[0] == "noop"
    # New file
    assert classify_three_way(None, None, up)[0] == "add"
    # Clean upstream update
    assert classify_three_way(base_h, base, up)[0] == "update"
    # Local-only edit
    assert classify_three_way(base_h, local, base)[0] == "preserve_local"
    # Intentional local deletion
    assert classify_three_way(base_h, None, up)[0] == "preserve_deleted"
    # Conflict when both sides changed
    assert classify_three_way(base_h, local, up)[0] == "conflict"
    # Legacy differing file without baseline
    assert classify_three_way(None, local, up)[0] == "preserve_legacy"
    # Clean upstream removal
    assert classify_three_way(base_h, base, None)[0] == "remove"
    # Upstream removed modified file -> preserve
    assert classify_three_way(base_h, local, None)[0] == "preserve_local"
    # Replace restricted to managed paths
    assert classify_three_way(base_h, local, up, strategy="replace", is_managed=True)[0] == "replace"
    assert classify_three_way(base_h, local, up, strategy="replace", is_managed=False)[0] == "conflict"
    # Conflict report exit code
    conflict_plan = ChangePlan(
        root=Path("."),
        reason="conflict",
        entries=[PlanEntry(rel_path="x.md", action="conflict", reason="both changed")],
    )
    assert apply_plan(conflict_plan, dry_run=True).exit_code == EXIT_CONFLICT
