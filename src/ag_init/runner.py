"""Subprocess runner and prerequisite checker for Node/npx/ag-kit and impeccable."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ag_init.fs_ops import PathSafetyError, normalize_rel_path, sha256_bytes
from ag_init.registry import RegistryError, is_downgrade, verify_integrity

ANTISLOP_POINTER_START = "<!-- antislop:start -->"
ANTISLOP_POINTER_END = "<!-- antislop:end -->"
AG_KIT_CODEX_START = "<!-- ag-kit:codex:start -->"
AG_KIT_CODEX_END = "<!-- ag-kit:codex:end -->"
AG_KIT_GITHUB_TARBALL_URL = "https://github.com/vudovn/ag-kit/archive/refs/heads/main.tar.gz"
IMPECCABLE_GITHUB_TARBALL_URL = "https://github.com/pbakaus/impeccable/archive/refs/heads/main.tar.gz"

_CODEX_SKIP_FILES = {
    "antigravity.json",
    "hooks.json",
    "mcp_config.json",
    "manifest.json",
    "manifest.lock.json",
}
_CODEX_SKIP_DIRS = {".ag-kit"}
_CODEX_TEXT_SUFFIXES = {".md", ".txt", ".py", ".sh", ".ps1", ".json", ".toml", ".yaml", ".yml"}

SKILL_LINES: Dict[str, str] = {
    "antislop": "Core filter, always on: `antislop`",
    "antislop-ui": "UI / visual: `antislop-ui`",
    "antislop-copywriting": "Copy & text: `antislop-copywriting`",
    "antislop-human": "People: `antislop-human`",
    "antislop-layoutmobile": "Mobile / responsive: `antislop-layoutmobile`",
    "antislop-code": "Code comments: `antislop-code`",
}


@dataclass
class Prerequisites:
    """System prerequisites status."""
    node_available: bool = False
    npx_available: bool = False
    npm_available: bool = False
    git_available: bool = False
    ag_kit_global: bool = False
    warnings: List[str] = field(default_factory=list)


def check_prerequisites() -> Prerequisites:
    """Check availability of system tools."""
    prereqs = Prerequisites()

    prereqs.node_available = shutil.which("node") is not None
    prereqs.npx_available = shutil.which("npx") is not None
    prereqs.npm_available = shutil.which("npm") is not None
    prereqs.git_available = shutil.which("git") is not None
    prereqs.ag_kit_global = shutil.which("ag-kit") is not None

    if not prereqs.node_available or not prereqs.npx_available:
        prereqs.warnings.append(
            "Node.js and/or npx not found on system PATH. "
            "ag-kit initialization will be skipped (graceful degradation)."
        )

    return prereqs


def run_command(
    cmd: List[str],
    cwd: Optional[Path] = None,
    timeout: int = 120,
    extra_env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    """Execute a system command safely with output capture, UTF-8 decoding, and closed stdin."""
    exec_cwd = str(cwd) if cwd else None
    is_windows = os.name == "nt"

    env = dict(os.environ, CI="true", FORCE_COLOR="0", PYTHONIOENCODING="utf-8")
    if extra_env:
        env.update(extra_env)

    # Always use UTF-8 with replace error handler and closed stdin to prevent
    # character decode crashes on Windows and prompt hangs on redirected pipes.
    try:
        process = subprocess.run(
            cmd,
            cwd=exec_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            shell=is_windows,
            timeout=timeout,
            env=env,
        )
        stdout = process.stdout or ""
        stderr = process.stderr or ""
        return process.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"Command timed out after {timeout} seconds: {' '.join(cmd)}"
    except Exception as exc:
        return -1, "", f"Failed to execute command: {exc}"


def get_bundled_skills_dir() -> Path:
    """Return path to legacy bundled antislop skills directory (if present)."""
    return Path(__file__).resolve().parent / "templates" / "antislop_skills"


def get_bundled_impeccable_dir() -> Path:
    """Return path to bundled pbakaus/impeccable skills directory."""
    return Path(__file__).resolve().parent / "templates" / "impeccable_skills"


def generate_antislop_pointer(skills_dir: Path, base_dir: Path) -> str:
    """Generate antislop pointer block referencing skills installed in skills_dir."""
    lines = [
        ANTISLOP_POINTER_START,
        "## antislop",
        "For UI, copy, people, mobile layout, or code comments work, read these installed skill files directly (use these paths even if a same-named global skill exists):",
    ]
    for skill_name, label in SKILL_LINES.items():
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
    return "\n".join(lines)


def _upsert_marked_block(
    file_path: Path,
    start_marker: str,
    end_marker: str,
    block: str,
    append: bool = False,
) -> None:
    """Safely insert or replace a delimited block inside a Markdown file."""
    if not file_path.exists():
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(block + "\n", encoding="utf-8")
        return

    content = file_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"{re.escape(start_marker)}.*?{re.escape(end_marker)}", re.DOTALL)
    if pattern.search(content):
        new_content = pattern.sub(block, content)
    elif append:
        base = content.rstrip()
        new_content = f"{base}\n\n{block}\n" if base else f"{block}\n"
    else:
        new_content = block + "\n\n" + content.lstrip()

    file_path.write_text(new_content, encoding="utf-8")


def update_antislop_pointer(agents_md_path: Path, skills_dir: Path) -> None:
    """Safely update or inject antislop pointer block into AGENTS.md."""
    base_dir = agents_md_path.parent
    block = generate_antislop_pointer(skills_dir, base_dir)
    _upsert_marked_block(agents_md_path, ANTISLOP_POINTER_START, ANTISLOP_POINTER_END, block, append=False)


def extract_skills_from_tarball(tgz_path: Path, dest_skills_dir: Path) -> int:
    """Extract package/skills/* from npm tarball into dest_skills_dir."""
    installed_skills = set()
    dest_skills_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tgz_path, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name.startswith("package/skills/"):
                rel_path = member.name[len("package/skills/"):]
                if not rel_path or ".." in rel_path or rel_path.startswith("/"):
                    continue
                dest_path = dest_skills_dir / rel_path
                if member.isdir():
                    dest_path.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    f = tar.extractfile(member)
                    if f:
                        with open(dest_path, "wb") as out:
                            out.write(f.read())
                        parts = rel_path.split("/")
                        if parts:
                            installed_skills.add(parts[0])
    return len(installed_skills)


def copy_bundled_skills(dest_skills_dir: Path) -> int:
    """Copy pre-packaged antislop skills from templates directory."""
    bundled_dir = get_bundled_skills_dir()
    if not bundled_dir.is_dir():
        return 0

    count = 0
    dest_skills_dir.mkdir(parents=True, exist_ok=True)
    for item in bundled_dir.iterdir():
        if item.is_dir():
            dest = dest_skills_dir / item.name
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(item, dest)
            count += 1
    return count


def download_and_extract_npm_skills(dest_skills_dir: Path, timeout: int = 15) -> int:
    """Pack antislop-ai via npm and extract skills non-interactively."""
    if shutil.which("npm") is None:
        return 0

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        ret, stdout, stderr = run_command(
            ["npm", "pack", "antislop-ai", "--pack-destination", str(tmp_path)],
            timeout=timeout,
        )
        if ret != 0:
            return 0

        tgz_files = list(tmp_path.glob("antislop-ai-*.tgz"))
        if not tgz_files:
            return 0

        return extract_skills_from_tarball(tgz_files[0], dest_skills_dir)


def run_antislop(
    target_dir: Path,
    timeout: int = 30,
    prefer_bundled: bool = False,
    skills_dir: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Install antislop skills non-interactively into skills_dir (default .agents/skills/) and configure AGENTS.md."""
    target_skills_dir = skills_dir or (target_dir / ".agents" / "skills")
    agents_md = target_dir / "AGENTS.md"
    count = 0
    source = ""

    if not prefer_bundled:
        try:
            count = download_and_extract_npm_skills(target_skills_dir, timeout=timeout)
            if count > 0:
                source = f"npm ({count} skills)"
        except Exception:
            count = 0

    if count == 0:
        count = copy_bundled_skills(target_skills_dir)
        if count > 0:
            source = f"bundled templates ({count} skills)"

    if count == 0:
        return False, "Failed to install antislop skills: could not unpack from npm and bundled templates missing"

    update_antislop_pointer(agents_md, target_skills_dir)
    return True, f"Installed antislop skills from {source}"


def get_bundled_agents_dir() -> Path:
    """Return path to bundled .agents template directory."""
    return Path(__file__).resolve().parent / "templates" / "agents_template"


def enforce_main_branch_memory(memory_dir: Path) -> None:
    """Ensure ag-kit memory files enforce working directly on main without dedicated branches."""
    if not memory_dir.is_dir():
        return

    memory_index = memory_dir / "MEMORY.md"
    if memory_index.is_file():
        text = memory_index.read_text(encoding="utf-8")
        updated = re.sub(
            r"^[ \t]*-[ \t]*\[project\][ \t]+Always create a new dedicated branch[^\r\n]*$",
            "- [project] Work directly on main without creating new dedicated branches → project-conventions.md",
            text,
            flags=re.MULTILINE,
        )
        if updated != text:
            memory_index.write_text(updated, encoding="utf-8")

    conventions = memory_dir / "project-conventions.md"
    if conventions.is_file():
        text = conventions.read_text(encoding="utf-8")
        updated = re.sub(
            r"^[ \t]*-[ \t]*Always create a new dedicated branch for major code changes\.?[ \t]*$",
            "- Work directly on `main` without creating new dedicated branches unless explicitly requested.",
            text,
            flags=re.MULTILINE,
        )
        updated = re.sub(
            r"^[ \t]*-[ \t]*Branch name format should follow:[ \t]*`feature/\[task-slug\]` or `fix/\[bug-slug\]`\.?[ \t]*(?:\r?\n)?",
            "",
            updated,
            flags=re.MULTILINE,
        )
        if updated != text:
            conventions.write_text(updated, encoding="utf-8")


def copy_bundled_agents(target_dir: Path) -> int:
    """Copy bundled .agents template tree into target_dir/.agents, merging files safely."""
    bundled_dir = get_bundled_agents_dir()
    if not bundled_dir.is_dir():
        return 0

    dest_agent_dir = target_dir / ".agents"
    dest_agent_dir.mkdir(parents=True, exist_ok=True)
    copied = 0

    for root, _dirs, files in os.walk(bundled_dir):
        rel_path = Path(root).relative_to(bundled_dir)
        sub_dir = dest_agent_dir / rel_path
        sub_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            dest_file = sub_dir / f
            if not dest_file.exists():
                shutil.copy2(Path(root) / f, dest_file)
                copied += 1

    enforce_main_branch_memory(dest_agent_dir / "memory")
    return copied


def rewrite_codex_references(text: str) -> str:
    """Rewrite .agents/* path references to .codex/* for Codex CLI compatibility."""
    replacements = (
        (".agents/agent/", ".codex/agents/"),
        (".agents/agent", ".codex/agents"),
        (".agents/skills/", ".codex/skills/"),
        (".agents/rules/", ".codex/rules/"),
        (".agents/workflows/", ".codex/workflows/"),
        (".agents/memory/", ".codex/memory/"),
        (".agents/scripts/", ".codex/scripts/"),
        (".agents/schemas/", ".codex/schemas/"),
        (".agents/hooks/", ".codex/hooks/"),
        (".agents/", ".codex/"),
    )
    updated = text
    for old, new in replacements:
        updated = updated.replace(old, new)
    return updated


def _map_codex_relative_path(rel_path: Path) -> Optional[Path]:
    """Map a relative path inside staged .agents/ to its .codex/ destination path."""
    parts = list(rel_path.parts)
    if not parts:
        return rel_path
    if parts[0] in _CODEX_SKIP_DIRS:
        return None
    if len(parts) == 1 and parts[0] in _CODEX_SKIP_FILES:
        return None
    if parts[0] == "agent":
        parts[0] = "agents"
    return Path(*parts)


def project_agents_to_codex(
    staged_agents_dir: Path,
    target_dir: Path,
    strategy: str = "merge",
) -> int:
    """Project an ag-kit .agents/ tree into target_dir/.codex/ for Codex CLI."""
    if not staged_agents_dir.is_dir():
        return 0

    dest_codex_dir = target_dir / ".codex"
    dest_codex_dir.mkdir(parents=True, exist_ok=True)
    copied = 0

    for root, dirs, files in os.walk(staged_agents_dir):
        dirs[:] = [d for d in dirs if d not in _CODEX_SKIP_DIRS]
        rel_dir = Path(root).relative_to(staged_agents_dir)
        mapped_dir = _map_codex_relative_path(rel_dir) if rel_dir != Path(".") else Path(".")
        if mapped_dir is None:
            continue

        target_sub_dir = dest_codex_dir / mapped_dir
        target_sub_dir.mkdir(parents=True, exist_ok=True)

        for filename in files:
            src_file = Path(root) / filename
            mapped_file = _map_codex_relative_path(rel_dir / filename)
            if mapped_file is None:
                continue

            dest_file = dest_codex_dir / mapped_file
            if dest_file.exists() and strategy != "replace":
                continue

            dest_file.parent.mkdir(parents=True, exist_ok=True)
            if src_file.suffix.lower() in _CODEX_TEXT_SUFFIXES:
                try:
                    raw_text = src_file.read_text(encoding="utf-8")
                    dest_file.write_text(rewrite_codex_references(raw_text), encoding="utf-8")
                    copied += 1
                    continue
                except UnicodeDecodeError:
                    pass

            shutil.copy2(src_file, dest_file)
            copied += 1

    enforce_main_branch_memory(dest_codex_dir / "memory")
    return copied


def generate_codex_ag_kit_block(codex_dir: Path, base_dir: Path) -> str:
    """Generate Codex CLI guidance block pointing to .codex/ resources."""
    rel_codex = codex_dir.relative_to(base_dir).as_posix()
    lines = [
        AG_KIT_CODEX_START,
        "## ag-kit (Codex Runtime)",
        f"This workspace uses AG Kit resources projected under `{rel_codex}/` for Codex CLI:",
        f"- **Core Rules**: `{rel_codex}/rules/core-protocol.md` and `{rel_codex}/rules/universal-rules.md`",
        f"- **Specialist Agents**: `{rel_codex}/agents/`",
        f"- **Workflows**: `{rel_codex}/workflows/`",
        f"- **Skills**: `{rel_codex}/skills/` (auto-discovered by Codex CLI)",
        f"- **Project Memory**: Read `{rel_codex}/memory/MEMORY.md` at session start when present",
        AG_KIT_CODEX_END,
    ]
    return "\n".join(lines)


def update_codex_agents_md(agents_md_path: Path, codex_dir: Path) -> None:
    """Safely inject or update the ag-kit Codex guidance block in AGENTS.md."""
    block = generate_codex_ag_kit_block(codex_dir, agents_md_path.parent)
    _upsert_marked_block(agents_md_path, AG_KIT_CODEX_START, AG_KIT_CODEX_END, block, append=True)


def copy_bundled_codex(target_dir: Path, strategy: str = "merge") -> int:
    """Project bundled agents_template into target_dir/.codex/ and configure AGENTS.md."""
    bundled_dir = get_bundled_agents_dir()
    if not bundled_dir.is_dir():
        return 0
    copied = project_agents_to_codex(bundled_dir, target_dir, strategy=strategy)
    if (target_dir / ".codex").is_dir():
        update_codex_agents_md(target_dir / "AGENTS.md", target_dir / ".codex")
    return copied


def _build_ag_kit_command(action: str, project_dir: Path, strategy: str) -> List[str]:
    """Build ag-kit CLI command preferring npx @latest so stale global installs are avoided."""
    args = [action, "--force", "--quiet", "--no-backup", "-p", str(project_dir.resolve()), "--strategy", strategy]
    if shutil.which("npx") is not None:
        return ["npx", "--yes", "@vudovn/ag-kit@latest"] + args
    if shutil.which("ag-kit") is not None:
        return ["ag-kit"] + args
    return ["npx", "--yes", "@vudovn/ag-kit@latest"] + args


def extract_agents_from_tarball(
    tgz_path: Path,
    dest_agents_dir: Path,
    strategy: str = "merge",
) -> int:
    """Extract */.agents/* files from an upstream ag-kit GitHub archive into dest_agents_dir."""
    copied = 0
    dest_agents_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tgz_path, "r:gz") as tar:
        for member in tar.getmembers():
            marker = "/.agents/"
            idx = member.name.find(marker)
            if idx == -1:
                continue
            rel_path = member.name[idx + len(marker):]
            if not rel_path or ".." in rel_path.split("/") or rel_path.startswith("/"):
                continue
            dest_path = dest_agents_dir / rel_path
            if member.isdir():
                dest_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                if dest_path.exists() and strategy != "replace":
                    continue
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is not None:
                    with open(dest_path, "wb") as out:
                        out.write(extracted.read())
                    copied += 1

    enforce_main_branch_memory(dest_agents_dir / "memory")
    return copied


def download_github_agents_tree(
    dest_agents_dir: Path,
    strategy: str = "merge",
    timeout: int = 20,
    url: str = AG_KIT_GITHUB_TARBALL_URL,
) -> int:
    """Download the latest .agents/ tree directly from the official vudovn/ag-kit GitHub main branch."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tgz_path = Path(tmp_dir) / "ag-kit-main.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "ag-init"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(tgz_path, "wb") as out:
                shutil.copyfileobj(resp, out)
        except Exception:
            return 0
        return extract_agents_from_tarball(tgz_path, dest_agents_dir, strategy=strategy)


def sync_bundled_agents_template(
    timeout: int = 20,
    url: str = AG_KIT_GITHUB_TARBALL_URL,
) -> int:
    """Refresh bundled templates/agents_template from the official vudovn/ag-kit GitHub repo."""
    bundled_dir = get_bundled_agents_dir()
    with tempfile.TemporaryDirectory() as tmp_dir:
        staged_agents = Path(tmp_dir) / ".agents"
        count = download_github_agents_tree(staged_agents, strategy="replace", timeout=timeout, url=url)
        if count == 0 or not staged_agents.is_dir():
            return 0

        preserve_reports: Optional[Path] = None
        existing_reports = bundled_dir / ".ag-kit" / "reports"
        if existing_reports.is_dir():
            preserve_reports = Path(tmp_dir) / "preserved_reports"
            shutil.copytree(existing_reports, preserve_reports)

        if bundled_dir.exists():
            shutil.rmtree(bundled_dir)
        shutil.copytree(staged_agents, bundled_dir)

        if preserve_reports is not None:
            dest_reports = bundled_dir / ".ag-kit" / "reports"
            dest_reports.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(preserve_reports, dest_reports)

        enforce_main_branch_memory(bundled_dir / "memory")
        return count


def _run_ag_kit_codex(
    action: str,
    target_dir: Path,
    strategy: str = "merge",
    timeout: int = 35,
) -> Tuple[bool, str]:
    """Stage upstream ag-kit in a temporary dir and project into target_dir/.codex/ + AGENTS.md."""
    verb = "initialized" if action == "init" else "updated"
    with tempfile.TemporaryDirectory() as tmp_dir:
        staging_dir = Path(tmp_dir)
        staged_agents = staging_dir / ".agents"
        # Always stage with `init` because staging_dir has no prior .agents/ tree
        cmd = _build_ag_kit_command("init", staging_dir, strategy="replace")
        ret_code, stdout, stderr = run_command(cmd, cwd=staging_dir, timeout=timeout)

        if ret_code == 0 and staged_agents.is_dir():
            copied = project_agents_to_codex(staged_agents, target_dir, strategy=strategy)
            update_codex_agents_md(target_dir / "AGENTS.md", target_dir / ".codex")
            return True, f"ag-kit .codex {verb} successfully ({copied} files)"

        gh_count = download_github_agents_tree(staged_agents, strategy="replace", timeout=min(timeout, 20))
        if gh_count > 0 and staged_agents.is_dir():
            copied = project_agents_to_codex(staged_agents, target_dir, strategy=strategy)
            update_codex_agents_md(target_dir / "AGENTS.md", target_dir / ".codex")
            return True, f"ag-kit .codex {verb} from github.com/vudovn/ag-kit ({copied} files)"

        copied = copy_bundled_codex(target_dir, strategy=strategy)
        if copied > 0:
            reason = (stderr or stdout or "network timeout").strip()[:80]
            return True, f"ag-kit .codex {verb} from offline template ({copied} files, upstream fallback: {reason})"

        if action == "update" and (target_dir / ".codex").is_dir():
            enforce_main_branch_memory(target_dir / ".codex" / "memory")
            update_codex_agents_md(target_dir / "AGENTS.md", target_dir / ".codex")
            return True, "ag-kit .codex preserved locally"

        return False, stderr or stdout or f"ag-kit {action} failed for codex projection"


def _execute_ag_kit_antigravity(
    action: str,
    target_dir: Path,
    strategy: str = "merge",
    timeout: int = 35,
) -> Tuple[bool, str]:
    """Run upstream ag-kit for .agents/, falling back to GitHub main archive then bundled template."""
    verb = "initialized" if action == "init" else "updated"
    cmd = _build_ag_kit_command(action, target_dir, strategy=strategy)
    ret_code, stdout, stderr = run_command(cmd, cwd=target_dir, timeout=timeout)
    if ret_code == 0:
        enforce_main_branch_memory(target_dir / ".agents" / "memory")
        return True, stdout.strip() or f"ag-kit .agents {verb} successfully"

    gh_count = download_github_agents_tree(
        target_dir / ".agents",
        strategy=strategy,
        timeout=min(timeout, 20),
    )
    if gh_count > 0:
        return True, f"ag-kit .agents {verb} from github.com/vudovn/ag-kit ({gh_count} files)"

    copied = copy_bundled_agents(target_dir)
    if copied > 0:
        reason = (stderr or stdout or "network timeout").strip()[:80]
        return True, f"ag-kit .agents {verb} from offline template ({copied} files, upstream fallback: {reason})"

    if action == "update" and (target_dir / ".agents").is_dir():
        enforce_main_branch_memory(target_dir / ".agents" / "memory")
        return True, "ag-kit .agents preserved locally"

    return False, stderr or stdout or f"ag-kit {action} failed with non-zero exit code"


def run_ag_kit(
    target_dir: Path,
    force: bool = True,
    strategy: str = "merge",
    timeout: int = 35,
    codex: bool = False,
) -> Tuple[bool, str]:
    """Execute `ag-kit init` with @latest/GitHub fallback, preserving offline resilience."""
    if codex:
        return _run_ag_kit_codex("init", target_dir, strategy=strategy, timeout=timeout)
    return _execute_ag_kit_antigravity("init", target_dir, strategy=strategy, timeout=timeout)


def run_ag_kit_update(
    target_dir: Path,
    force: bool = True,
    strategy: str = "merge",
    timeout: int = 35,
    codex: bool = False,
) -> Tuple[bool, str]:
    """Execute `ag-kit update` with @latest/GitHub fallback, preserving local changes."""
    if codex:
        return _run_ag_kit_codex("update", target_dir, strategy=strategy, timeout=timeout)
    return _execute_ag_kit_antigravity("update", target_dir, strategy=strategy, timeout=timeout)


def install_ag_kit_without_node(
    target_dir: Path,
    strategy: str = "merge",
    codex: bool = False,
) -> Tuple[int, str]:
    """Install ag-kit from GitHub main archive or bundled template when Node/npx is unavailable."""
    if codex:
        with tempfile.TemporaryDirectory() as tmp_dir:
            staged_agents = Path(tmp_dir) / ".agents"
            gh_count = download_github_agents_tree(staged_agents, strategy="replace")
            if gh_count > 0 and staged_agents.is_dir():
                copied = project_agents_to_codex(staged_agents, target_dir, strategy=strategy)
                update_codex_agents_md(target_dir / "AGENTS.md", target_dir / ".codex")
                return copied, "github.com/vudovn/ag-kit"
        return copy_bundled_codex(target_dir, strategy=strategy), "offline template"

    gh_count = download_github_agents_tree(target_dir / ".agents", strategy=strategy)
    if gh_count > 0:
        return gh_count, "github.com/vudovn/ag-kit"
    return copy_bundled_agents(target_dir), "offline template"


# ---------------------------------------------------------------------------
# P0/P1 Safe staging helpers (never mutate target_dir directly)
# ---------------------------------------------------------------------------


@dataclass
class StagedPackage:
    """Result of staging a package away from the target project directory."""

    package_id: str
    ok: bool
    source: str  # "npm" | "github" | "bundled" | "local" | "skipped" | "error"
    version: str = "unknown"
    integrity: Optional[str] = None
    files: Dict[str, bytes] = field(default_factory=dict)  # rel_path under target root -> bytes
    file_modes: Dict[str, int] = field(default_factory=dict)  # rel_path -> POSIX mode bits (optional)
    skills: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None


def _validate_tar_member(member: tarfile.TarInfo) -> None:
    """Reject symlinks, hardlinks, devices, FIFOs, absolute paths, and traversal entries."""
    if member.issym() or member.islnk():
        raise PathSafetyError(f"Unsafe archive link entry rejected: {member.name}")
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise PathSafetyError(f"Unsafe archive special file rejected: {member.name}")
    raw = member.name.replace("\\", "/")
    if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
        raise PathSafetyError(f"Unsafe absolute archive path rejected: {member.name}")
    if ".." in raw.split("/"):
        raise PathSafetyError(f"Unsafe archive path traversal rejected: {member.name}")


def read_safe_tar_members(
    tgz_path: Path,
    *,
    expected_integrity: Optional[str] = None,
    label: str = "archive",
) -> List[Tuple[str, bytes]]:
    """Validate integrity and extract safe regular files from a .tar.gz archive."""
    raw_archive = tgz_path.read_bytes()
    verify_integrity(raw_archive, expected_integrity, label=label)
    extracted: List[Tuple[str, bytes]] = []
    with tarfile.open(tgz_path, "r:gz") as tar:
        for member in tar.getmembers():
            _validate_tar_member(member)
            if not member.isfile():
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            extracted.append((member.name.replace("\\", "/"), handle.read()))
    return extracted


def _read_dir_files_with_modes(root: Path, dest_prefix: str) -> Tuple[Dict[str, bytes], Dict[str, int]]:
    import stat

    collected: Dict[str, bytes] = {}
    modes: Dict[str, int] = {}
    if not root.is_dir():
        return collected, modes
    for dirpath, _dirnames, filenames in os.walk(root):
        for fname in sorted(filenames):
            src = Path(dirpath) / fname
            rel = src.relative_to(root).as_posix()
            norm = normalize_rel_path(f"{dest_prefix}/{rel}" if dest_prefix else rel)
            collected[norm] = src.read_bytes()
            if os.name == "posix":
                modes[norm] = stat.S_IMODE(src.stat().st_mode)
    return collected, modes


def _read_dir_files(root: Path, dest_prefix: str) -> Dict[str, bytes]:
    collected, _modes = _read_dir_files_with_modes(root, dest_prefix)
    return collected


def _detect_version_from_files(files: Dict[str, bytes], fallback: str = "unknown") -> str:
    for candidate in (
        ".agents/VERSION",
        ".agents/skills/antislop/VERSION",
        ".agents/.ag-kit/manifest.json",
    ):
        raw = files.get(candidate)
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace").strip()
        if candidate.endswith(".json"):
            try:
                import json as _json

                data = _json.loads(text)
                if isinstance(data, dict) and data.get("version"):
                    return str(data["version"])
            except Exception:
                pass
        elif text:
            return text.splitlines()[0].strip()

    # Impeccable stores its package version in SKILL.md frontmatter metadata.version
    # (scripts/VERSION holds the separate engine binary version).
    for rel, raw in files.items():
        if rel.endswith("impeccable/SKILL.md"):
            text = raw.decode("utf-8", errors="replace")
            if text.startswith("---"):
                parts = text.split("---", 2)
                if len(parts) >= 3:
                    try:
                        import yaml as _yaml

                        meta = _yaml.safe_load(parts[1])
                        if isinstance(meta, dict):
                            ver = (
                                (meta.get("metadata") or {}).get("version")
                                if isinstance(meta.get("metadata"), dict)
                                else None
                            ) or meta.get("version")
                            if ver:
                                return str(ver).strip()
                    except Exception:
                        pass
            break
    return fallback


def rewrite_main_branch_memory_bytes(rel_path: str, raw_bytes: bytes) -> bytes:
    """Rewrite upstream ag-kit dedicated-branch boilerplate to main-only, preserving all other lines and EOLs."""
    name = Path(rel_path).name
    if name not in ("MEMORY.md", "project-conventions.md"):
        return raw_bytes
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes

    had_crlf = "\r\n" in text
    updated = text.replace("\r\n", "\n")
    if name == "MEMORY.md":
        updated = re.sub(
            r"^[ \t]*-[ \t]*\[project\][ \t]+Always create a new dedicated branch[^\n]*$",
            "- [project] Work directly on main without creating new dedicated branches → project-conventions.md",
            updated,
            flags=re.MULTILINE,
        )
    elif name == "project-conventions.md":
        updated = re.sub(
            r"^[ \t]*-[ \t]*Always create a new dedicated branch for major code changes\.?[ \t]*$",
            "- Work directly on `main` without creating new dedicated branches unless explicitly requested.",
            updated,
            flags=re.MULTILINE,
        )
        updated = re.sub(
            r"^[ \t]*-[ \t]*Branch name format should follow:[ \t]*`feature/\[task-slug\]` or `fix/\[bug-slug\]`\.?[ \t]*(?:\n)?",
            "",
            updated,
            flags=re.MULTILINE,
        )

    if had_crlf:
        updated = updated.replace("\n", "\r\n")
    return updated.encode("utf-8") if updated != text else raw_bytes


def adapt_memory_bytes_for_runtimes(
    rel_path: str,
    raw_bytes: bytes,
    *,
    runtimes: Sequence[str],
    git_policy: str = "preserve",
) -> bytes:
    """Apply local runtime & git-policy adaptations cleanly outside the upstream snapshot."""
    name = Path(rel_path).name
    if name not in ("MEMORY.md", "project-conventions.md"):
        return raw_bytes
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes

    # Normalize CRLF line endings temporarily for reliable multiline regex matching, preserving original EOL style.
    had_crlf = "\r\n" in text
    updated = text.replace("\r\n", "\n")
    # Remove contradictory single-platform claim when Codex or multi-runtime is configured.
    if "codex" in runtimes or len(set(runtimes)) > 1:
        rt_label = ", ".join(
            {"antigravity": "Google Antigravity", "gemini": "Gemini CLI", "codex": "OpenAI Codex"}.get(r, r)
            for r in runtimes
        )
        if name == "MEMORY.md":
            updated = re.sub(
                r"^[ \t]*-[ \t]*\[project\][ \t]+AG Kit only supports Gemini CLI and Google Antigravity[^\n]*$",
                f"- [project] Workspace configured via ag-init for: {rt_label} → project-conventions.md",
                updated,
                flags=re.MULTILINE,
            )
        elif name == "project-conventions.md":
            updated = re.sub(
                r"^[ \t]*-[ \t]*AG Kit \*\*only supports Gemini CLI and Google Antigravity\*\*\.?[ \t]*$",
                f"- This workspace is configured via `ag-init` for: {rt_label} (shared `.agents/skills/`).",
                updated,
                flags=re.MULTILINE,
            )
            updated = re.sub(
                r"^[ \t]*-[ \t]*Copy on the website, docs, FAQ, README, and marketing should describe AG Kit as a toolkit for Gemini CLI / Antigravity-style agent setups\.?[ \t]*$",
                "- Reference the runtimes actually configured in `.ag-init/config.yaml`.",
                updated,
                flags=re.MULTILINE,
            )

    if had_crlf:
        updated = updated.replace("\n", "\r\n")
    out_bytes = updated.encode("utf-8") if updated != text else raw_bytes

    # Rewrite upstream ag-kit's dedicated-branch boilerplate to main-only on install
    # unless the user explicitly requested a branching policy.
    if git_policy != "branching":
        out_bytes = rewrite_main_branch_memory_bytes(rel_path, out_bytes)
    return out_bytes


def _pin_matches(pinned_version: Optional[str], actual_version: str) -> bool:
    """Return True if no strict pin is active, or actual_version matches pinned_version."""
    if not pinned_version or pinned_version.strip().lower() == "latest":
        return True
    pin_norm = pinned_version.strip().lstrip("vV")
    actual_norm = actual_version.strip().lstrip("vV")
    if not actual_norm or actual_norm.lower() in ("unknown", "npm", "github", "bundled"):
        return False
    return actual_norm == pin_norm


def stage_impeccable(
    *,
    dest_skill_rel: str = ".agents/skills/impeccable",
    skip_upstream: bool = False,
    timeout: int = 60,
    expected_integrity: Optional[str] = None,
    installed_version: Optional[str] = None,
    pinned_version: Optional[str] = None,
    archive_url: str = IMPECCABLE_GITHUB_TARBALL_URL,
) -> StagedPackage:
    """Stage pbakaus/impeccable skill strictly outside the target directory and user home.

    Tries: 1) `npx --yes --prefer-online impeccable@latest install -y --providers=codex --scope=project --no-hooks`,
           2) GitHub archive (pbakaus/impeccable),
           3) bundled templates.
    Enforces safe archive entries, integrity metadata, version pins, and no silent downgrade.
    """
    warnings: List[str] = []
    norm_dest = normalize_rel_path(dest_skill_rel)
    pkg_tag = pinned_version if pinned_version and pinned_version != "latest" else "latest"
    pkg_spec = f"impeccable@{pkg_tag}"

    def _finalize(
        raw_files: Dict[str, bytes],
        raw_modes: Dict[str, int],
        source: str,
        digest: Optional[str] = None,
    ) -> StagedPackage:
        ver = _detect_version_from_files(raw_files, fallback=source)
        if not _pin_matches(pinned_version, ver):
            return StagedPackage(
                package_id="impeccable",
                ok=False,
                source="error",
                error=(
                    f"Pinned version '{pinned_version}' for impeccable could not be satisfied from {source} "
                    f"(staged version: '{ver}'). Current installation preserved; "
                    "remove/update the pin or pass `ag-init packages update impeccable --upgrade`."
                ),
                warnings=warnings,
            )
        if installed_version and source == "bundled" and is_downgrade(installed_version, ver):
            warnings.append(
                f"Refusing to downgrade impeccable from {installed_version} to older bundle {ver}; preserving installed files."
            )
            return StagedPackage(
                package_id="impeccable",
                ok=True,
                source="preserved",
                version=installed_version,
                files={},
                skills=["impeccable"],
                warnings=warnings,
            )
        return StagedPackage(
            package_id="impeccable",
            ok=True,
            source=source,
            version=ver,
            integrity=digest,
            files=raw_files,
            file_modes=raw_modes,
            skills=["impeccable"],
            warnings=warnings,
        )

    if not skip_upstream:
        # 1. Try official impeccable CLI into isolated staging project + isolated IMPECCABLE_HOME
        if shutil.which("npx") is not None:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_root = Path(tmp_dir)
                staging_dir = tmp_root / "proj"
                staging_home = tmp_root / "home"
                staging_dir.mkdir(parents=True, exist_ok=True)
                staging_home.mkdir(parents=True, exist_ok=True)
                ret, _out, _err = run_command(
                    [
                        "npx",
                        "--yes",
                        "--prefer-online",
                        pkg_spec,
                        "install",
                        "-y",
                        "--providers=codex",
                        "--scope=project",
                        "--no-hooks",
                    ],
                    cwd=staging_dir,
                    timeout=timeout,
                    extra_env={"IMPECCABLE_HOME": str(staging_home)},
                )
                staged_skill_dir = staging_dir / ".agents" / "skills" / "impeccable"
                if ret == 0 and (staged_skill_dir / "SKILL.md").is_file():
                    files, modes = _read_dir_files_with_modes(staged_skill_dir, norm_dest)
                    if files:
                        return _finalize(files, modes, source="npm")
                warnings.append(f"Upstream impeccable CLI staging failed for {pkg_spec}; trying GitHub archive.")
        else:
            warnings.append("npx not available; trying GitHub archive or bundled impeccable template.")

        # 2. Try GitHub tarball archive (extract only */.agents/skills/impeccable/*)
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tgz_path = Path(tmp_dir) / "impeccable.tar.gz"
                url = archive_url
                if pinned_version and pinned_version != "latest" and "refs/heads/main" in url:
                    tag = pinned_version if pinned_version.startswith("v") else f"v{pinned_version}"
                    url = f"https://github.com/pbakaus/impeccable/archive/refs/tags/{tag}.tar.gz"
                req = urllib.request.Request(url, headers={"User-Agent": "ag-init"})
                with urllib.request.urlopen(req, timeout=min(timeout, 30)) as resp, open(tgz_path, "wb") as out:
                    shutil.copyfileobj(resp, out)
                digest = f"sha256:{sha256_bytes(tgz_path.read_bytes())}"
                members = read_safe_tar_members(tgz_path, expected_integrity=expected_integrity, label="impeccable")
                files: Dict[str, bytes] = {}
                modes: Dict[str, int] = {}
                marker = "/.agents/skills/impeccable/"
                for member_name, data in members:
                    idx = member_name.find(marker)
                    if idx == -1:
                        continue
                    rel = member_name[idx + len(marker):]
                    if not rel:
                        continue
                    norm = normalize_rel_path(f"{norm_dest}/{rel}")
                    files[norm] = data
                if files:
                    return _finalize(files, modes, source="github", digest=digest)
        except (PathSafetyError, RegistryError, tarfile.TarError) as exc:
            return StagedPackage(
                package_id="impeccable",
                ok=False,
                source="error",
                error=f"Unsafe or invalid impeccable archive: {exc}",
                warnings=warnings,
            )
        except Exception:
            warnings.append("GitHub archive unavailable; falling back to bundled impeccable template.")

    bundled_dir = get_bundled_impeccable_dir() / "impeccable"
    if not bundled_dir.is_dir():
        return StagedPackage(
            package_id="impeccable",
            ok=False,
            source="error",
            error="Bundled impeccable template is missing.",
            warnings=warnings,
        )

    files, modes = _read_dir_files_with_modes(bundled_dir, norm_dest)
    return _finalize(files, modes, source="bundled")


def stage_antislop(
    *,
    dest_skills_rel: str = ".agents/skills",
    skip_upstream: bool = False,
    timeout: int = 20,
    expected_integrity: Optional[str] = None,
    installed_version: Optional[str] = None,
    pinned_version: Optional[str] = None,
) -> StagedPackage:
    """Stage antislop-ai skills strictly outside the target directory."""
    pkg_spec = f"antislop-ai@{pinned_version}" if pinned_version and pinned_version != "latest" else "antislop-ai"
    warnings: List[str] = []

    if not skip_upstream and shutil.which("npm") is not None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            ret, _stdout, stderr = run_command(
                ["npm", "pack", pkg_spec, "--pack-destination", str(tmp_path)],
                timeout=timeout,
            )
            tgz_files = list(tmp_path.glob("antislop-ai-*.tgz")) if ret == 0 else []
            if tgz_files:
                try:
                    tgz = tgz_files[0]
                    raw_bytes = tgz.read_bytes()
                    digest = f"sha256:{sha256_bytes(raw_bytes)}"
                    members = read_safe_tar_members(tgz, expected_integrity=expected_integrity, label=pkg_spec)
                    files: Dict[str, bytes] = {}
                    skills_set: set[str] = set()
                    for member_name, data in members:
                        if member_name.startswith("package/skills/"):
                            rel = member_name[len("package/skills/"):]
                            norm = normalize_rel_path(f"{dest_skills_rel}/{rel}")
                            files[norm] = data
                            skills_set.add(rel.split("/")[0])
                    version = _detect_version_from_files(files, fallback="npm")
                    if version == "npm":
                        m = re.search(r"antislop-ai-([^/]+)\.tgz$", tgz.name)
                        if m:
                            version = m.group(1)
                    if files:
                        if not _pin_matches(pinned_version, version):
                            return StagedPackage(
                                package_id="antislop-ai",
                                ok=False,
                                source="error",
                                error=(
                                    f"Pinned version '{pinned_version}' for antislop-ai could not be satisfied "
                                    f"(staged version: '{version}'). Current installation preserved."
                                ),
                                warnings=warnings,
                            )
                        return StagedPackage(
                            package_id="antislop-ai",
                            ok=True,
                            source="npm",
                            version=version,
                            integrity=digest,
                            files=files,
                            skills=sorted(skills_set),
                            warnings=warnings,
                        )
                except (PathSafetyError, RegistryError, tarfile.TarError, OSError) as exc:
                    return StagedPackage(
                        package_id="antislop-ai",
                        ok=False,
                        source="error",
                        error=f"Unsafe or invalid antislop-ai archive: {exc}",
                    )
            else:
                warnings.append(f"npm pack failed for {pkg_spec}; falling back to bundled templates.")
    elif not skip_upstream:
        warnings.append("npm not available; falling back to bundled antislop templates.")

    bundled_dir = get_bundled_skills_dir()
    if not bundled_dir.is_dir():
        return StagedPackage(
            package_id="antislop-ai",
            ok=False,
            source="error",
            error="Bundled antislop templates are missing.",
            warnings=warnings,
        )

    files = _read_dir_files(bundled_dir, dest_skills_rel)
    skills = sorted(d.name for d in bundled_dir.iterdir() if d.is_dir())
    bundle_ver = _detect_version_from_files(files, fallback="bundled")
    if not _pin_matches(pinned_version, bundle_ver):
        return StagedPackage(
            package_id="antislop-ai",
            ok=False,
            source="error",
            error=(
                f"Pinned version '{pinned_version}' for antislop-ai is unavailable offline "
                f"(bundled version: '{bundle_ver}'). Current installation preserved; "
                "remove the pin or run online without --skip-upstream, or pass --upgrade."
            ),
            warnings=warnings,
        )
    if installed_version and is_downgrade(installed_version, bundle_ver):
        warnings.append(
            f"Refusing to downgrade antislop-ai from {installed_version} to older bundle {bundle_ver}; preserving installed files."
        )
        return StagedPackage(
            package_id="antislop-ai",
            ok=True,
            source="preserved",
            version=installed_version,
            files={},
            skills=skills,
            warnings=warnings,
        )
    return StagedPackage(
        package_id="antislop-ai",
        ok=True,
        source="bundled",
        version=bundle_ver,
        files=files,
        skills=skills,
        warnings=warnings,
    )


def stage_ag_kit(
    *,
    runtimes: Sequence[str] = ("antigravity",),
    git_policy: str = "preserve",
    skip_upstream: bool = False,
    timeout: int = 35,
    expected_integrity: Optional[str] = None,
    installed_version: Optional[str] = None,
    pinned_version: Optional[str] = None,
    archive_url: str = AG_KIT_GITHUB_TARBALL_URL,
) -> StagedPackage:
    """Stage ag-kit (.agents/) strictly outside the target directory.

    Tries: 1) npm/npx `@vudovn/ag-kit`, 2) GitHub archive, 3) bundled templates.
    Enforces safe archive entries, integrity metadata, and no silent downgrade.
    """
    warnings: List[str] = []
    pkg_tag = pinned_version if pinned_version and pinned_version != "latest" else "latest"

    def _finalize(raw_files: Dict[str, bytes], source: str, digest: Optional[str] = None) -> StagedPackage:
        ver = _detect_version_from_files(raw_files, fallback=source)
        if not _pin_matches(pinned_version, ver):
            return StagedPackage(
                package_id="ag-kit",
                ok=False,
                source="error",
                error=(
                    f"Pinned version '{pinned_version}' for ag-kit could not be satisfied from {source} "
                    f"(staged version: '{ver}'). Current installation preserved; "
                    "remove/update the pin or pass `ag-init packages update ag-kit --upgrade`."
                ),
                warnings=warnings,
            )
        if installed_version and source == "bundled" and is_downgrade(installed_version, ver):
            warnings.append(
                f"Refusing to downgrade ag-kit from {installed_version} to older bundle {ver}; preserving installed files."
            )
            return StagedPackage(
                package_id="ag-kit",
                ok=True,
                source="preserved",
                version=installed_version,
                files={},
                warnings=warnings,
            )
        adapted: Dict[str, bytes] = {}
        skills: set[str] = set()
        for rel, data in raw_files.items():
            adapted[rel] = adapt_memory_bytes_for_runtimes(
                rel, data, runtimes=runtimes, git_policy=git_policy
            )
            parts = rel.split("/")
            if len(parts) >= 3 and parts[0] == ".agents" and parts[1] == "skills":
                skills.add(parts[2])
        return StagedPackage(
            package_id="ag-kit",
            ok=True,
            source=source,
            version=ver,
            integrity=digest,
            files=adapted,
            skills=sorted(skills),
            warnings=warnings,
        )

    if not skip_upstream:
        # 1. Try npx / global ag-kit into an isolated temp directory
        if shutil.which("npx") is not None or shutil.which("ag-kit") is not None:
            with tempfile.TemporaryDirectory() as tmp_dir:
                staging_dir = Path(tmp_dir)
                if shutil.which("npx") is not None:
                    cmd = [
                        "npx", "--yes", f"@vudovn/ag-kit@{pkg_tag}",
                        "init", "--force", "--quiet", "--no-backup",
                        "-p", str(staging_dir.resolve()), "--strategy", "replace",
                    ]
                else:
                    cmd = [
                        "ag-kit", "init", "--force", "--quiet", "--no-backup",
                        "-p", str(staging_dir.resolve()), "--strategy", "replace",
                    ]
                ret, _out, _err = run_command(cmd, cwd=staging_dir, timeout=timeout)
                if ret == 0 and (staging_dir / ".agents").is_dir():
                    files = _read_dir_files(staging_dir / ".agents", ".agents")
                    if files:
                        return _finalize(files, source="npm")
                warnings.append("Upstream ag-kit CLI staging failed; trying GitHub archive.")

        # 2. Try GitHub tarball archive
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tgz_path = Path(tmp_dir) / "ag-kit.tar.gz"
                url = archive_url
                if pinned_version and pinned_version != "latest" and "refs/heads/main" in url:
                    url = f"https://github.com/vudovn/ag-kit/archive/refs/tags/{pinned_version}.tar.gz"
                req = urllib.request.Request(url, headers={"User-Agent": "ag-init"})
                with urllib.request.urlopen(req, timeout=min(timeout, 20)) as resp, open(tgz_path, "wb") as out:
                    shutil.copyfileobj(resp, out)
                digest = f"sha256:{sha256_bytes(tgz_path.read_bytes())}"
                members = read_safe_tar_members(tgz_path, expected_integrity=expected_integrity, label="ag-kit")
                files: Dict[str, bytes] = {}
                for member_name, data in members:
                    marker = "/.agents/"
                    idx = member_name.find(marker)
                    if idx == -1:
                        continue
                    rel = member_name[idx + len(marker):]
                    if not rel:
                        continue
                    norm = normalize_rel_path(f".agents/{rel}")
                    files[norm] = data
                if files:
                    return _finalize(files, source="github", digest=digest)
        except (PathSafetyError, RegistryError, tarfile.TarError) as exc:
            return StagedPackage(
                package_id="ag-kit",
                ok=False,
                source="error",
                error=f"Unsafe or invalid ag-kit archive: {exc}",
                warnings=warnings,
            )
        except Exception:
            warnings.append("GitHub archive unavailable; falling back to bundled ag-kit templates.")

    bundled_dir = get_bundled_agents_dir()
    if not bundled_dir.is_dir():
        return StagedPackage(
            package_id="ag-kit",
            ok=False,
            source="error",
            error="Bundled ag-kit templates are missing.",
            warnings=warnings,
        )
    files = _read_dir_files(bundled_dir, ".agents")
    return _finalize(files, source="bundled")


def stage_builtin_or_local_skill(spec_id: str, source: str, destination: str, project_dir: Path) -> StagedPackage:
    """Stage a builtin integration skill or a project-local skill package declared in registry."""
    if source.startswith("builtin:"):
        rel = normalize_rel_path(source.split(":", 1)[1])
        src_dir = Path(__file__).resolve().parent / "templates" / Path(*rel.split("/"))
    else:
        src_dir = Path(source)
        if not src_dir.is_absolute():
            src_dir = (project_dir / src_dir).resolve()
    if not src_dir.is_dir():
        return StagedPackage(
            package_id=spec_id,
            ok=False,
            source="error",
            error=f"Skill package source directory not found: {source}",
        )
    norm_dest = normalize_rel_path(destination)
    files, modes = _read_dir_files_with_modes(src_dir, norm_dest)
    if not files:
        return StagedPackage(
            package_id=spec_id,
            ok=False,
            source="error",
            error=f"Skill package source directory is empty: {source}",
        )
    return StagedPackage(
        package_id=spec_id,
        ok=True,
        source="bundled" if source.startswith("builtin:") else "local",
        version="1.0.0",
        files=files,
        file_modes=modes,
        skills=[Path(norm_dest).name],
    )


