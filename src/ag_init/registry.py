"""Declarative package registry, dependency resolver, integrity verification, and version guards."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import yaml

from ag_init.config import LOCAL_REGISTRY_REL_PATH, SUPPORTED_RUNTIMES
from ag_init.fs_ops import normalize_rel_path, resolve_safe_path, sha256_bytes

REGISTRY_SCHEMA_VERSION = 1

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")


class RegistryError(ValueError):
    """Raised on invalid registry entries, dependency cycles, conflicts, or integrity mismatches."""


@dataclass
class PackageSpec:
    id: str
    name: str
    description: str = ""
    source_type: str = "local_skill"  # npm_github_bundled|npm_bundled|local_skill|builtin_skill|external_npm|external_mcp
    source: str = ""
    version: str = "0.0.0"
    revision: Optional[str] = None
    github_archive: Optional[str] = None
    runtimes: List[str] = field(default_factory=lambda: list(SUPPORTED_RUNTIMES))
    dependencies: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    integrity: Optional[str] = None  # e.g. "sha256:<hex>"
    destination: str = ".agents/skills"
    default_installed: bool = False
    opt_in: bool = True
    prerequisites: List[str] = field(default_factory=list)
    verify_url: Optional[str] = None
    install_command: Optional[str] = None
    mcp_server: Optional[Dict[str, Any]] = None
    origin: str = "builtin"  # "builtin" | "project"

    @classmethod
    def from_dict(cls, pkg_id: str, data: Dict[str, Any], *, origin: str = "builtin") -> "PackageSpec":
        if not isinstance(data, dict):
            raise RegistryError(f"Package '{pkg_id}' definition must be a mapping.")
        canonical_id = normalize_package_id(str(data.get("id", pkg_id)))
        dest = str(data.get("destination", ".agents/skills"))
        normalize_rel_path(dest)
        runtimes = [str(r).strip().lower() for r in (data.get("runtimes") or SUPPORTED_RUNTIMES)]
        for rt in runtimes:
            if rt not in SUPPORTED_RUNTIMES:
                raise RegistryError(f"Package '{canonical_id}' declares unsupported runtime '{rt}'.")
        integrity = data.get("integrity")
        if integrity is not None:
            integrity = str(integrity).strip()
            if integrity and not integrity.startswith("sha256:"):
                raise RegistryError(
                    f"Package '{canonical_id}' integrity must use 'sha256:<hex>' format, got '{integrity}'."
                )
        return cls(
            id=canonical_id,
            name=str(data.get("name", canonical_id)),
            description=str(data.get("description", "")),
            source_type=str(data.get("source_type", "local_skill")),
            source=str(data.get("source", "")),
            version=str(data.get("version", "0.0.0")),
            revision=str(data["revision"]) if data.get("revision") else None,
            github_archive=str(data["github_archive"]) if data.get("github_archive") else None,
            runtimes=runtimes,
            dependencies=[normalize_package_id(str(d)) for d in (data.get("dependencies") or [])],
            conflicts=[normalize_package_id(str(c)) for c in (data.get("conflicts") or [])],
            skills=[str(s) for s in (data.get("skills") or [])],
            integrity=integrity or None,
            destination=dest,
            default_installed=bool(data.get("default_installed", False)),
            opt_in=bool(data.get("opt_in", True)),
            prerequisites=[str(p) for p in (data.get("prerequisites") or [])],
            verify_url=str(data["verify_url"]) if data.get("verify_url") else None,
            install_command=str(data["install_command"]) if data.get("install_command") else None,
            mcp_server=dict(data["mcp_server"]) if isinstance(data.get("mcp_server"), dict) else None,
            origin=origin,
        )


def normalize_package_id(name: str) -> str:
    """Normalize package ID aliases to canonical registry IDs."""
    cleaned = name.strip().lower().replace("_", "-")
    if cleaned in ("impeccable", "pbakaus/impeccable", "pbakaus-impeccable"):
        return "impeccable"
    if cleaned in ("antislop", "antislop-ai", "anti-slop"):
        return "antislop-ai"
    if cleaned in ("ag-kit", "agkit"):
        return "ag-kit"
    return cleaned


def parse_semver(version: str) -> Optional[Tuple[int, int, int]]:
    """Parse MAJOR.MINOR.PATCH tuple from version string if possible."""
    m = _SEMVER_RE.match(version.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_downgrade(installed_version: str, candidate_version: str) -> bool:
    """Return True if candidate_version is strictly older than installed_version (SemVer)."""
    inst = parse_semver(installed_version)
    cand = parse_semver(candidate_version)
    if inst is None or cand is None:
        return False
    return cand < inst


def verify_integrity(data: bytes, expected_integrity: Optional[str], *, label: str = "package") -> None:
    """Verify SHA-256 integrity if expected_integrity is declared."""
    if not expected_integrity:
        return
    if not expected_integrity.startswith("sha256:"):
        raise RegistryError(f"Unsupported integrity algorithm for {label}: {expected_integrity}")
    expected_hex = expected_integrity.split(":", 1)[1].strip().lower()
    actual_hex = sha256_bytes(data)
    if actual_hex != expected_hex:
        raise RegistryError(
            f"Integrity mismatch for {label}: expected sha256:{expected_hex}, got sha256:{actual_hex}."
        )


def get_builtin_registry_path() -> Path:
    return Path(__file__).resolve().parent / "templates" / "registry.yaml"


class PackageRegistry:
    """Loads built-in and project-local declarative package registries."""

    def __init__(self, project_dir: Optional[Path] = None):
        self.project_dir = project_dir
        self.packages: Dict[str, PackageSpec] = {}
        self.reload()

    def reload(self) -> None:
        self.packages.clear()
        builtin_path = get_builtin_registry_path()
        if builtin_path.is_file():
            self._load_file(builtin_path, origin="builtin")

        if self.project_dir and self.project_dir.is_dir():
            local_path = resolve_safe_path(self.project_dir, LOCAL_REGISTRY_REL_PATH)
            if local_path.is_file():
                self._load_file(local_path, origin="project")

    def _load_file(self, path: Path, *, origin: str) -> None:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise RegistryError(f"Invalid YAML in package registry '{path}': {exc}") from exc
        if not raw:
            return
        if not isinstance(raw, dict):
            raise RegistryError(f"Package registry '{path}' must be a mapping.")
        pkgs = raw.get("packages") or {}
        if not isinstance(pkgs, dict):
            raise RegistryError(f"'packages' in '{path}' must be a mapping.")
        for key, value in pkgs.items():
            spec = PackageSpec.from_dict(str(key), value, origin=origin)
            self.packages[spec.id] = spec

    def get(self, pkg_id: str) -> Optional[PackageSpec]:
        return self.packages.get(normalize_package_id(pkg_id))

    def list_packages(self, *, include_opt_in: bool = True) -> List[PackageSpec]:
        items = list(self.packages.values())
        if not include_opt_in:
            items = [p for p in items if not p.opt_in]
        return sorted(items, key=lambda p: (not p.default_installed, p.opt_in, p.id))

    def resolve_install_order(
        self,
        requested_ids: Sequence[str],
        *,
        runtimes: Sequence[str] = ("antigravity",),
        excluded_ids: Sequence[str] = (),
        pinned_versions: Optional[Dict[str, str]] = None,
    ) -> List[PackageSpec]:
        """Resolve dependency closure deterministically with cycle, conflict, and runtime checks."""
        excluded = {normalize_package_id(e) for e in excluded_ids}
        pinned = {normalize_package_id(k): v for k, v in (pinned_versions or {}).items()}
        normalized_requests = [normalize_package_id(r) for r in requested_ids]

        # Validate explicit requests exist
        for req in normalized_requests:
            if req not in self.packages:
                if req == "antislop-ai":
                    raise RegistryError(
                        "Package 'antislop-ai' has been retired and replaced by 'impeccable'. "
                        "Remove 'antislop-ai' from your config or install 'impeccable' instead."
                    )
                raise RegistryError(f"Unknown package '{req}'. Run `ag-init packages list` to inspect available packages.")

        ordered: List[str] = []
        visiting: List[str] = []
        visited: set[str] = set()

        def visit(pkg_id: str) -> None:
            if pkg_id in visited:
                return
            if pkg_id in visiting:
                cycle = " -> ".join(visiting[visiting.index(pkg_id):] + [pkg_id])
                raise RegistryError(f"Dependency cycle detected: {cycle}")
            if pkg_id not in self.packages:
                raise RegistryError(f"Missing dependency '{pkg_id}'.")
            if pkg_id in excluded:
                raise RegistryError(f"Required dependency '{pkg_id}' is excluded.")

            spec = self.packages[pkg_id]
            for rt in runtimes:
                if rt not in spec.runtimes:
                    raise RegistryError(
                        f"Package '{pkg_id}' does not support runtime '{rt}' "
                        f"(supported: {', '.join(spec.runtimes)})."
                    )

            visiting.append(pkg_id)
            for dep in sorted(spec.dependencies):
                visit(dep)
            visiting.pop()
            visited.add(pkg_id)
            ordered.append(pkg_id)

        for req in normalized_requests:
            if req in excluded:
                continue
            visit(req)

        # Conflict check across resolved set
        resolved_set = set(ordered)
        for pkg_id in ordered:
            spec = self.packages[pkg_id]
            for conflict_id in spec.conflicts:
                if conflict_id in resolved_set:
                    raise RegistryError(f"Package conflict: '{pkg_id}' conflicts with '{conflict_id}'.")

        # Skill collision check across resolved packages
        skill_owners: Dict[str, str] = {}
        for pkg_id in ordered:
            spec = self.packages[pkg_id]
            for skill in spec.skills:
                if skill in skill_owners and skill_owners[skill] != pkg_id:
                    raise RegistryError(
                        f"Skill collision: '{skill}' is provided by both '{skill_owners[skill]}' and '{pkg_id}'."
                    )
                skill_owners[skill] = pkg_id

        result: List[PackageSpec] = []
        for pkg_id in ordered:
            spec = self.packages[pkg_id]
            if pkg_id in pinned and spec.version != "latest":
                req_ver = pinned[pkg_id]
                if req_ver and req_ver != "latest" and req_ver != spec.version:
                    # Caller may fetch pinned upstream version dynamically; preserve pin metadata
                    pass
            result.append(spec)
        return result

    def check_dependency_issues(
        self,
        installed_or_enabled_ids: Iterable[str],
        *,
        excluded_packages: Iterable[str] = (),
        removing_packages: Iterable[str] = (),
        installed_ids: Optional[Iterable[str]] = None,
    ) -> List[Tuple[str, str, str]]:
        """Return `(dependent_pkg, dependency_pkg, reason)` violations for remaining packages."""
        excluded = {normalize_package_id(p) for p in excluded_packages}
        removing = {normalize_package_id(p) for p in removing_packages}
        remaining = sorted({normalize_package_id(p) for p in installed_or_enabled_ids} - removing)
        installed_set = (
            {normalize_package_id(p) for p in installed_ids} if installed_ids is not None else None
        )
        issues: List[Tuple[str, str, str]] = []
        for pkg_id in remaining:
            spec = self.packages.get(pkg_id)
            if spec is None:
                continue
            for dep in sorted(spec.dependencies):
                if dep in removing:
                    issues.append(
                        (
                            pkg_id,
                            dep,
                            f"Required dependency '{dep}' cannot be removed while '{pkg_id}' remains installed.",
                        )
                    )
                elif dep in excluded:
                    issues.append(
                        (pkg_id, dep, f"Required dependency '{dep}' of '{pkg_id}' is excluded.")
                    )
                elif dep not in self.packages:
                    issues.append(
                        (pkg_id, dep, f"Required dependency '{dep}' of '{pkg_id}' is missing from the registry.")
                    )
                elif installed_set is not None and dep not in installed_set:
                    issues.append(
                        (pkg_id, dep, f"Required dependency '{dep}' of '{pkg_id}' is not installed.")
                    )
        return issues


def _parse_skill_name(skill_md_path: Path) -> str:
    """Parse canonical skill name from SKILL.md YAML frontmatter, falling back to directory name."""
    fallback = skill_md_path.parent.name
    try:
        text = skill_md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1])
                if isinstance(meta, dict) and meta.get("name"):
                    parsed = str(meta["name"]).strip()
                    if parsed:
                        return parsed
            except yaml.YAMLError:
                pass
    return fallback


def scan_skill_inventory(skill_dirs: Dict[str, Path]) -> Dict[str, Any]:
    """Recursively and safely inventory SKILL.md files across skill root directories.

    Parses YAML frontmatter `name` (falling back to parent dir name), skips symlinks/junctions,
    records every location, and detects duplicate skill names across AND within roots.
    """
    import os
    from ag_init.fs_ops import is_link_or_junction

    entries: List[Dict[str, str]] = []
    by_directory: Dict[str, int] = {}
    locations_by_name: Dict[str, List[str]] = {}
    scan_errors: List[Dict[str, str]] = []

    for label, root in sorted(skill_dirs.items()):
        if not root.is_dir() or is_link_or_junction(root):
            continue
        count = 0

        def _on_walk_error(exc: OSError, _root: Path = root) -> None:
            scan_errors.append({"path": str(exc.filename or _root), "error": str(exc)})

        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_walk_error):
            current_dir = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not is_link_or_junction(current_dir / d)
            )
            if "SKILL.md" not in filenames:
                continue
            skill_md = current_dir / "SKILL.md"
            if is_link_or_junction(skill_md) or not skill_md.is_file():
                continue
            rel_inside = current_dir.relative_to(root).as_posix()
            loc = label if rel_inside == "." else f"{label}/{rel_inside}"
            name = _parse_skill_name(skill_md)
            entries.append({"name": name, "dir_label": label, "location": loc, "skill_md": f"{loc}/SKILL.md"})
            locations_by_name.setdefault(name, []).append(loc)
            count += 1
        by_directory[label] = count

    duplicates = [
        {"skill": name, "locations": sorted(locs)}
        for name, locs in sorted(locations_by_name.items())
        if len(locs) > 1
    ]
    return {
        "entries": entries,
        "by_directory": by_directory,
        "discovered_entries": len(entries),
        "unique_names": len(locations_by_name),
        "names": set(locations_by_name.keys()),
        "duplicates": duplicates,
        "scan_errors": scan_errors,
    }


def detect_skill_collisions(skill_dirs: Dict[str, Path]) -> List[Dict[str, Any]]:
    """Detect duplicate skill names recursively across and within skill root directories."""
    return scan_skill_inventory(skill_dirs)["duplicates"]
