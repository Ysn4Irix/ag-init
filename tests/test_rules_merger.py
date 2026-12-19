"""Unit tests for RuleRegistry, marker validation, dynamic rendering, and rules_merger."""

from pathlib import Path
import pytest

from ag_init.config import ProjectConfig, ProjectProfileConfig
from ag_init.fs_ops import MarkerValidationError
from ag_init.rules_merger import (
    Rule,
    RuleRegistry,
    merge_rules_into_agents_md,
    render_rule_body,
    validate_markers,
)


def test_rule_registry_builtins():
    registry = RuleRegistry()
    rules = registry.list_rules()
    ids = {r.id for r in rules}
    assert {
        "language",
        "engineering-standards",
        "github-cicd",
        "project-profile",
        "toolkit-integration",
        "ui-text-management",
    }.issubset(ids)

    lang_rule = registry.get_rule("language")
    assert lang_rule is not None
    assert lang_rule.category == "general"
    assert "{language_in}" in lang_rule.content
    assert "{language_out}" in lang_rule.content
    assert "Reply in English" in render_rule_body(lang_rule)

    eng_rule = registry.get_rule("engineering-standards")
    assert eng_rule is not None
    assert eng_rule.category == "engineering"
    assert "Engineering Standards" in eng_rule.content

    profile_rule = registry.get_rule("project-profile")
    assert profile_rule is not None
    assert profile_rule.default is True
    assert "Windows · PowerShell" not in profile_rule.content

    toolkit_rule = registry.get_rule("toolkit-integration")
    assert toolkit_rule is not None
    assert toolkit_rule.default is True
    assert "Precedence" in toolkit_rule.content

    ui_text_rule = registry.get_rule("ui-text-management")
    assert ui_text_rule is not None
    assert ui_text_rule.category == "localization"
    assert ui_text_rule.default is True


def test_custom_rule_loading(tmp_path: Path):
    custom_rule_file = tmp_path / "custom_rule.md"
    custom_rule_file.write_text(
        """---
id: custom-check
name: Custom Check
category: security
default: false
description: Custom verification rule
---
## Security Verification
Ensure all endpoints authenticate tokens.
""",
        encoding="utf-8",
    )

    registry = RuleRegistry(custom_rules_dir=tmp_path)
    rule = registry.get_rule("custom-check")
    assert rule is not None
    assert rule.name == "Custom Check"
    assert rule.category == "security"
    assert rule.default is False
    assert "Ensure all endpoints" in rule.content


def test_merge_rules_renders_language_and_badges_and_exclusions(tmp_path: Path):
    agents_md = tmp_path / "AGENTS.md"
    registry = RuleRegistry()
    rules = [
        registry.get_rule("language"),
        registry.get_rule("engineering-standards"),
        registry.get_rule("toolkit-integration"),
        registry.get_rule("github-cicd"),
    ]
    cfg = ProjectConfig(
        language_in="french",
        language_out="japanese",
        badges=True,
        git_policy="branching",
    )

    res = merge_rules_into_agents_md(
        agents_md,
        rules,
        config=cfg,
        ag_kit_enabled=False,
        antislop_enabled=False,
    )

    assert len(res.rules_added) == 4
    content = agents_md.read_text(encoding="utf-8")
    assert "The user writes in French. Reply in Japanese" in content
    assert "Reply in English" not in content
    assert "Decorative badges, pills, and chips are allowed" in content
    assert "Use feature/fix branches" in content
    assert "No external toolkit packages are enabled" in content
    assert "antislop skills for UI" not in content


def test_merge_rules_preserves_user_project_profile(tmp_path: Path):
    agents_md = tmp_path / "AGENTS.md"
    registry = RuleRegistry()
    cfg = ProjectConfig(
        project_profile=ProjectProfileConfig(
            purpose="Billing API",
            stack="Python / FastAPI",
            package_manager="uv",
            commands="test `uv run pytest`",
            dev_os_shell="Linux / bash",
        )
    )
    merge_rules_into_agents_md(agents_md, [registry.get_rule("project-profile")], config=cfg)
    content = agents_md.read_text(encoding="utf-8")
    assert "Billing API" in content
    assert "Python / FastAPI" in content
    assert "Linux / bash" in content
    assert "Windows · PowerShell" not in content


def test_merge_rules_idempotent_zero_redundant_backups(tmp_path: Path):
    agents_md = tmp_path / "AGENTS.md"
    registry = RuleRegistry()
    rules = registry.list_rules()

    res1 = merge_rules_into_agents_md(agents_md, rules, context={"language_in": "english", "language_out": "english"})
    content1 = agents_md.read_text(encoding="utf-8")
    assert len(res1.rules_added) == len(rules)
    assert res1.changed is True

    res2 = merge_rules_into_agents_md(agents_md, rules, context={"language_in": "english", "language_out": "english"})
    content2 = agents_md.read_text(encoding="utf-8")
    assert res2.changed is False
    assert res2.backup_id is None
    assert len(res2.rules_unchanged) == len(rules)
    assert len(res2.rules_updated) == 0
    assert len(res2.rules_added) == 0
    assert content1 == content2


def test_marker_validation_rejects_bad_markers_and_ignores_fences():
    # Markers inside fenced code blocks must be ignored
    fenced = """# Doc
```markdown
<!-- ag-init:rule:demo:start -->
example only
```
<!-- ag-init:rule:real:start -->
real content
<!-- ag-init:rule:real:end -->
"""
    assert validate_markers(fenced) == ["ag-init:rule:real"]

    with pytest.raises(MarkerValidationError, match="Duplicate"):
        validate_markers(
            "<!-- ag-init:rule:a:start -->\nx\n<!-- ag-init:rule:a:end -->\n"
            "<!-- ag-init:rule:a:start -->\ny\n<!-- ag-init:rule:a:end -->\n"
        )

    with pytest.raises(MarkerValidationError, match="Unclosed"):
        validate_markers("<!-- ag-init:rule:a:start -->\nno end here\n")

    with pytest.raises(MarkerValidationError, match="Orphan"):
        validate_markers("<!-- ag-init:rule:a:end -->\n")

    with pytest.raises(MarkerValidationError, match="Overlapping"):
        validate_markers(
            "<!-- ag-init:rule:a:start -->\n<!-- ag-init:rule:b:start -->\n<!-- ag-init:rule:a:end -->\n"
        )


def test_legacy_untagged_migration(tmp_path: Path):
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text(
        """<!-- antislop:start -->
## antislop
Antislop instructions here
<!-- antislop:end -->

INPUT_LANGUAGE is english
OUTPUT_LANGUAGE is english

## UI Rule: Prohibit Decorative Badges and Pills
Existing text here

## Custom Section
Never touch this custom developer section!
""",
        encoding="utf-8",
    )

    registry = RuleRegistry()
    rules = [registry.get_rule("language"), registry.get_rule("engineering-standards")]

    res = merge_rules_into_agents_md(agents_md, rules, context={"language_in": "english", "language_out": "english"})
    assert "language" in res.rules_updated
    assert "engineering-standards" in res.rules_updated

    content = agents_md.read_text(encoding="utf-8")
    assert "<!-- antislop:start -->" in content
    assert "<!-- ag-init:rule:language:start -->" in content
    assert "<!-- ag-init:rule:engineering-standards:start -->" in content
    assert "## Custom Section" in content
    assert "Never touch this custom developer section!" in content
    assert res.backup_path is not None
    assert res.backup_path.exists()


def test_rule_registry_project_scoped(tmp_path: Path):
    proj_dir = tmp_path / "my_project"
    proj_rules = proj_dir / ".ag-init" / "rules"
    proj_rules.mkdir(parents=True)
    (proj_rules / "project_custom.md").write_text(
        """---
id: project-custom
name: Project Custom Rule
category: project
default: true
---
## Project Specific Rule
Strict project scoped instructions.
""",
        encoding="utf-8",
    )

    registry = RuleRegistry(project_dir=proj_dir)
    assert "project-custom" in registry.rules
    rule = registry.get_rule("project-custom")
    assert rule is not None
    assert rule.source == "project"


def test_rule_registry_excludes_global_user_profile(tmp_path: Path, monkeypatch):
    fake_appdata = tmp_path / "fake_appdata"
    fake_global = fake_appdata / "ag-init" / "rules"
    fake_global.mkdir(parents=True)
    (fake_global / "leaked_global.md").write_text(
        """---
id: leaked-global
name: Leaked Global Rule
category: global
default: true
---
Global text that must NOT be loaded.
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("HOME", str(tmp_path))

    registry = RuleRegistry()
    assert "leaked-global" not in registry.rules


def test_merge_rules_codex_legacy_rewrite_option(tmp_path: Path):
    agents_md = tmp_path / "AGENTS.md"
    registry = RuleRegistry()
    rules = [
        registry.get_rule("engineering-standards"),
        registry.get_rule("toolkit-integration"),
    ]

    res = merge_rules_into_agents_md(agents_md, rules, codex=True)
    assert len(res.rules_added) == 2

    content = agents_md.read_text(encoding="utf-8")
    assert ".codex/memory/MEMORY.md" in content
    assert ".codex/skills/antislop*/SKILL.md" in content
    assert ".agents/" not in content
