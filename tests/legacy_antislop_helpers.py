"""Test-only helpers for seeding legacy <=0.5.0 antislop-ai fixtures from tests/fixtures/.

Production installer/pointer helpers were intentionally removed from `ag_init.runner`
when `antislop-ai` was retired in favor of `pbakaus/impeccable`.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Dict

LEGACY_ANTISLOP_FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "antislop_skills"
ANTISLOP_POINTER_START = "<!-- antislop:start -->"
ANTISLOP_POINTER_END = "<!-- antislop:end -->"
LEGACY_SKILL_LINES: Dict[str, str] = {
    "antislop": "Core filter, always on: `antislop`",
    "antislop-ui": "UI / visual: `antislop-ui`",
    "antislop-copywriting": "Copy & text: `antislop-copywriting`",
    "antislop-human": "People: `antislop-human`",
    "antislop-layoutmobile": "Mobile / responsive: `antislop-layoutmobile`",
    "antislop-code": "Code comments: `antislop-code`",
}


def copy_legacy_antislop_fixture(dest_skills_dir: Path) -> int:
    """Copy historical antislop fixtures into a disposable test workspace."""
    if not LEGACY_ANTISLOP_FIXTURE_DIR.is_dir():
        return 0
    count = 0
    dest_skills_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(LEGACY_ANTISLOP_FIXTURE_DIR.iterdir()):
        if item.is_dir():
            dest = dest_skills_dir / item.name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
            count += 1
    return count


def write_legacy_antislop_pointer(agents_md_path: Path, skills_dir: Path) -> None:
    """Insert a legacy <!-- antislop:start/end --> block into a disposable test AGENTS.md."""
    base_dir = agents_md_path.parent
    lines = [
        ANTISLOP_POINTER_START,
        "## antislop",
        "For UI, copy, people, mobile layout, or code comments work, read these installed skill files directly (use these paths even if a same-named global skill exists):",
    ]
    for skill_name, label in LEGACY_SKILL_LINES.items():
        skill_file = skills_dir / skill_name / "SKILL.md"
        if skill_file.exists():
            rel_path = skill_file.relative_to(base_dir).as_posix()
            lines.append(f"- {label}: `{rel_path}`")
    lines.extend([
        'Before starting, follow the core\'s "Two Usage Modes" section in strict order: explicit session instruction first, then global preference, then ask. A session instruction always wins. For a resolved mode, say `antislop active: <mode> (session override).` or `antislop active: <mode> (global preference).` once before presenting findings or making edits, using the actual mode and source. Acknowledging the user\'s request without naming the source does not replace this notice.',
        "Only an explicit choice of antislop during or after selects a session mode. A request to review, audit, or avoid file edits does not select a mode; read the global preference in that case. Another skill's mode does not select antislop's mode.",
        "If the mode is unresolved, ask during/after and end the response; wait for the answer before any UI review, planning, or concept. For read-only tasks, put the active-mode notice only at the start of the final answer, never in progress messages. For editing tasks, announce before the first edit and omit it from the final answer.",
        "To update antislop later: `npx antislop-ai --update`, or run `npx antislop-ai` and pick Overwrite them.",
        ANTISLOP_POINTER_END,
    ])
    block = "\n".join(lines)
    if not agents_md_path.exists():
        agents_md_path.parent.mkdir(parents=True, exist_ok=True)
        agents_md_path.write_text(block + "\n", encoding="utf-8")
        return
    content = agents_md_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"{re.escape(ANTISLOP_POINTER_START)}.*?{re.escape(ANTISLOP_POINTER_END)}", re.DOTALL)
    if pattern.search(content):
        new_content = pattern.sub(block, content)
    else:
        new_content = block + "\n\n" + content.lstrip()
    agents_md_path.write_text(new_content, encoding="utf-8")
