"""Tests for Phases 2, 3, and 4: shared kit catalog, native Antigravity specialists, and workflow contracts."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from ag_init import _toml
from ag_init.adapters.antigravity import (
    ANTIGRAVITY_AGENTS_DIR_REL,
    build_antigravity_agent_md,
    map_antigravity_tools,
)
from ag_init.cli import app
from ag_init.kit_catalog import AgentRoleEntry, build_kit_catalog, normalize_csv_or_list
from ag_init.workflow_skills import WORKFLOW_SPECS


def _run(root: Path, *args: str, allowed=(0,)):
    res = CliRunner().invoke(app, [*args, "-p", str(root)])
    if res.exception and not isinstance(res.exception, SystemExit):
        raise res.exception
    assert res.exit_code in allowed, (res.exit_code, res.output[-800:])
    return res


def test_normalize_csv_or_list_and_case_collision(tmp_path: Path):
    assert normalize_csv_or_list("Read, Grep, Read, Glob") == ["Read", "Grep", "Glob"]
    assert normalize_csv_or_list(["a", "b", "a"]) == ["a", "b"]

    files = {
        ".agents/agent/Debugger.md": b"---\nname: Debugger\ndescription: d1\ntools: Read, Bash\n---\n# D1\n",
        ".agents/agent/debugger.md": b"---\nname: debugger\ndescription: d2\ntools: Read\n---\n# D2\n",
        ".agents/agent/README.md": b"# Ignore me\n",
        ".agents/workflows/plan.md": b"---\nname: plan\ndescription: p\nrequires_agents: missing-agent\nrequires_skills: missing-skill\n---\n",
    }
    cat = build_kit_catalog(tmp_path, files)
    assert len(cat.agents) == 1
    assert any("case-colliding" in e for e in cat.errors)
    assert any("missing-agent" in w for w in cat.warnings)
    assert any("missing-skill" in w for w in cat.warnings)


def test_tool_capability_map_never_substitutes_shell_or_grants_agent():
    mapped, omitted, unknown = map_antigravity_tools(
        ["Read", "Edit", "Write", "Bash", "Glob", "Grep", "FindByName", "ViewCodeItem", "Agent", "Mystery"]
    )
    assert mapped == ["read_file", "edit_file", "write_file", "run_command"]
    assert set(omitted) == {"Glob", "Grep", "FindByName", "ViewCodeItem", "Agent"}
    assert unknown == ["Mystery"]

    # Role with ONLY unmappable tools is blocked safely instead of granting defaults
    blocked_role = AgentRoleEntry(
        slug="search-only",
        rel_path=".agents/agent/search-only.md",
        description="Only uses unverified search",
        tools=["Glob", "Grep"],
    )
    rendered, status, _ = build_antigravity_agent_md(blocked_role, available_skills=set())
    assert rendered is None and status == "blocked"


def test_all_20_specialists_and_13_workflows_for_antigravity_and_codex(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))
    root = tmp_path / "proj"
    root.mkdir()

    _run(root, "--runtime", "antigravity,codex", "--skip-upstream")

    # 1. All 20 native Antigravity specialists generated in plural .agents/agents/
    ag_agents = sorted((root / ANTIGRAVITY_AGENTS_DIR_REL).glob("*.md"))
    assert len(ag_agents) == 20
    for md in ag_agents:
        text = md.read_text(encoding="utf-8")
        assert text.startswith("---")
        meta = yaml.safe_load(text.split("---", 2)[1])
        assert meta["subagent"] is True
        assert meta["mainAgent"] is False
        assert meta["model"] == "inherit"
        for sk_ref in meta.get("skills") or []:
            assert sk_ref.startswith("//.agents/skills/")
            skill_name = sk_ref.removeprefix("//.agents/skills/")
            assert (root / ".agents" / "skills" / skill_name / "SKILL.md").is_file()

    # 2. All 20 native Codex TOML roles generated and valid TOML
    codex_agents = sorted((root / ".codex" / "agents").glob("*.toml"))
    assert len(codex_agents) == 20
    for tf in codex_agents:
        parsed = _toml.loads(tf.read_text(encoding="utf-8"))
        assert parsed["name"] and parsed["description"] and parsed["developer_instructions"]

    # 3. All 13 workflow skills exist once in shared .agents/skills/ with NO literal $ARGUMENTS
    wf_skills = sorted(p for p in (root / ".agents" / "skills").glob("ag-*/SKILL.md"))
    assert len(wf_skills) == 13
    for wf_md in wf_skills:
        content = wf_md.read_text(encoding="utf-8")
        assert "$ARGUMENTS" not in content
        policy = wf_md.parent / "agents" / "openai.yaml"
        assert policy.is_file()
        assert yaml.safe_load(policy.read_text(encoding="utf-8"))["policy"]["allow_implicit_invocation"] is False

    # 4. Specific workflow semantics (Phase 4)
    plan_txt = (root / ".agents/skills/ag-plan/SKILL.md").read_text(encoding="utf-8")
    assert "project-planner" in plan_txt and "plan-writing" in plan_txt and "architecture" in plan_txt
    debug_txt = (root / ".agents/skills/ag-debug/SKILL.md").read_text(encoding="utf-8")
    assert "debugger" in debug_txt and "systematic-debugging" in debug_txt and "verify-changes" in debug_txt
    orch_txt = (root / ".agents/skills/ag-orchestrate/SKILL.md").read_text(encoding="utf-8")
    assert "3 distinct" in orch_txt and "ag-coordinate" in orch_txt

    # 5. Extra local custom skill survives updates (do not use retired antislop* prefix, N9)
    extra = root / ".agents/skills/team-pixel/SKILL.md"
    extra.parent.mkdir(parents=True)
    extra.write_text("---\nname: team-pixel\ndescription: extra\n---\nKeep.\n", encoding="utf-8")

    # 6. Switching from antigravity,codex -> antigravity keeps shared workflow SKILL.md and extra skill
    _run(root, "update", "--runtime", "antigravity", "--skip-upstream")
    assert extra.is_file()
    assert len(list((root / ".agents" / "skills").glob("ag-*/SKILL.md"))) == 13
    assert not list((root / ".agents" / "skills").glob("ag-*/agents/openai.yaml"))
    assert not list((root / ".codex" / "agents").glob("*.toml")) if (root / ".codex" / "agents").exists() else True

    # 7. Lite profile keeps exactly 6 workflows
    _run(root, "update", "--profile", "lite", "--skip-upstream")
    lite_wfs = sorted(p.parent.name for p in (root / ".agents" / "skills").glob("ag-*/SKILL.md"))
    assert lite_wfs == ["ag-create", "ag-debug", "ag-plan", "ag-status", "ag-test", "ag-verify"]

    # 8. Repeat run produces clean idempotent no-op
    _run(root, "update", "--profile", "lite", "--skip-upstream")
    assert len(list((root / ".agents" / "skills").glob("ag-*/SKILL.md"))) == 6


def test_antigravity_only_and_codex_only_and_custom_subset(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AG_INIT_CONFIG_DIR", str(tmp_path / "empty-cfg"))

    # Antigravity-only: no .codex/ dir, no openai.yaml, has .agents/agents/*.md and shared ag-*/SKILL.md
    ag_dir = tmp_path / "ag-only"
    ag_dir.mkdir()
    _run(ag_dir, "--runtime", "antigravity", "--workflow", "plan", "--workflow", "debug", "--skip-upstream")
    assert not (ag_dir / ".codex").exists()
    assert len(list((ag_dir / ".agents" / "agents").glob("*.md"))) == 20
    assert sorted(p.parent.name for p in (ag_dir / ".agents" / "skills").glob("ag-*/SKILL.md")) == ["ag-debug", "ag-plan"]
    assert not list((ag_dir / ".agents" / "skills").glob("ag-*/agents/openai.yaml"))

    # Codex-only: no .agents/agents/*.md, has .codex/agents/*.toml and openai.yaml
    cx_dir = tmp_path / "cx-only"
    cx_dir.mkdir()
    _run(cx_dir, "--runtime", "codex", "--workflow", "plan", "--skip-upstream")
    assert not (cx_dir / ".agents" / "agents").exists()
    assert len(list((cx_dir / ".codex" / "agents").glob("*.toml"))) == 20
    assert (cx_dir / ".agents/skills/ag-plan/SKILL.md").is_file()
    assert (cx_dir / ".agents/skills/ag-plan/agents/openai.yaml").is_file()
    assert set(WORKFLOW_SPECS.keys()) >= {"plan", "debug", "orchestrate", "coordinate"}
