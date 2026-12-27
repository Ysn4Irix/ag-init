"""Versioned project configuration (.ag-init/config.yaml) and generated state (.ag-init/state.json)."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from ag_init.fs_ops import atomic_write_text, load_backup_created_paths, normalize_rel_path, resolve_safe_path

CONFIG_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1

CONFIG_REL_PATH = ".ag-init/config.yaml"
STATE_REL_PATH = ".ag-init/state.json"
LOCAL_REGISTRY_REL_PATH = ".ag-init/packages.yaml"

SUPPORTED_RUNTIMES = ("antigravity", "gemini", "codex")
SUPPORTED_PROFILES = ("full", "lite")
SUPPORTED_GIT_POLICIES = ("main-only", "branching", "preserve")
SUPPORTED_REVIEW_MODES = ("t3code", "native")
SUPPORTED_REVIEW_TRANSPORTS = ("t3-cli", "legacy-delegate")
SUPPORTED_REVIEW_FALLBACKS = ("disabled", "native")
SUPPORTED_REVIEW_SEVERITIES = ("critical", "high", "medium", "low", "info")
DEFAULT_BLOCKING_SEVERITIES = ("critical", "high", "medium")
SUPPORTED_REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
PERSONAL_DEFAULTS_FILENAME = "defaults.yaml"

DEFAULT_LITE_WORKFLOWS = ("plan", "create", "debug", "test", "verify", "status")
ALL_BASELINE_WORKFLOWS = (
    "brainstorm",
    "plan",
    "create",
    "enhance",
    "debug",
    "test",
    "verify",
    "preview",
    "deploy",
    "coordinate",
    "orchestrate",
    "remember",
    "status",
)

_SECRET_PATTERNS = re.compile(
    r"(?:api[_-]?key|secret|token|password|passwd|private[_-]?key|ghp_|sk-[A-Za-z0-9]{10,})",
    re.IGNORECASE,
)
_ABS_PATH_PATTERN = re.compile(r"^(?:[A-Za-z]:[\\/]|/Users/|/home/|/root/|\\\\)")

_PROFILE_FIELD_MAP = {
    "purpose": "Purpose",
    "stack": "Stack / runtime",
    "package_manager": "Package manager",
    "commands": "Commands",
    "environment": "Environment",
    "key_directories": "Key directories",
    "deployment_target": "Deployment target",
    "dev_os_shell": "Dev OS / shell",
}


class ConfigError(ValueError):
    """Raised when .ag-init/config.yaml or state.json is invalid or unsafe."""


def _is_empty_or_tbd(value: Optional[str]) -> bool:
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if lowered in ("tbd", "none", "n/a", "unknown"):
        return True
    if lowered.startswith("tbd ") or lowered.startswith("tbd("):
        return True
    return False


def _sanitize_value(value: Any, field_name: str) -> Any:
    if isinstance(value, str):
        if _SECRET_PATTERNS.search(field_name) and value.strip():
            raise ConfigError(f"Refusing to persist secret-like field '{field_name}' in {CONFIG_REL_PATH}")
        if _SECRET_PATTERNS.search(value):
            raise ConfigError(f"Refusing to persist secret-like value in '{field_name}' of {CONFIG_REL_PATH}")
        if _ABS_PATH_PATTERN.match(value.strip()):
            raise ConfigError(
                f"Refusing to persist machine-specific absolute path in '{field_name}' of {CONFIG_REL_PATH}"
            )
    return value


@dataclass
class ProjectProfileConfig:
    """User-owned project metadata preserved across init, update, and rule sync."""

    purpose: str = "TBD"
    stack: str = "TBD"
    package_manager: str = "TBD"
    commands: str = "TBD"
    environment: str = "variables documented in `.env.example`; real values in untracked `.env`"
    key_directories: str = "TBD"
    deployment_target: str = "TBD"
    dev_os_shell: str = "TBD"

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ProjectProfileConfig":
        if not data:
            return cls()
        defaults = cls()
        return cls(
            purpose=str(data.get("purpose", defaults.purpose)),
            stack=str(data.get("stack", defaults.stack)),
            package_manager=str(data.get("package_manager", defaults.package_manager)),
            commands=str(data.get("commands", defaults.commands)),
            environment=str(data.get("environment", defaults.environment)),
            key_directories=str(data.get("key_directories", defaults.key_directories)),
            deployment_target=str(data.get("deployment_target", defaults.deployment_target)),
            dev_os_shell=str(data.get("dev_os_shell", defaults.dev_os_shell)),
        )

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)

    def merge_missing_from(self, inferred: "ProjectProfileConfig") -> bool:
        """Fill only TBD/blank fields from inferred evidence; never overwrite user values."""
        changed = False
        for key in _PROFILE_FIELD_MAP:
            cur = getattr(self, key)
            inc = getattr(inferred, key)
            if _is_empty_or_tbd(cur) and not _is_empty_or_tbd(inc):
                setattr(self, key, inc)
                changed = True
        return changed


def _parse_bool(value: Any, field_name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ConfigError(f"'{field_name}' in {CONFIG_REL_PATH} must be a boolean (true/false), got {value!r}.")


@dataclass
class ReviewConfig:
    """Opt-in project-level review coordination settings stored under `review:` in config.yaml."""

    enabled: bool = False
    mode: str = "t3code"
    transport: str = "legacy-delegate"
    implementer: str = "antigravity"
    reviewer: str = "codex"
    t3_provider_instance: str = ""
    model: str = "gpt-6.3-astra"
    reasoning_effort: str = "high"
    read_only: bool = True
    auto_fix: bool = True
    max_fix_rounds: int = 3
    skip_unchanged_code: bool = True
    blocking_severities: List[str] = field(default_factory=lambda: list(DEFAULT_BLOCKING_SEVERITIES))
    require_passing_tests: bool = True
    fallback: str = "disabled"
    timeout_seconds: int = 300

    def validate(self) -> None:
        if self.mode not in SUPPORTED_REVIEW_MODES:
            raise ConfigError(
                f"Unsupported review.mode '{self.mode}'. Allowed: {', '.join(SUPPORTED_REVIEW_MODES)}."
            )
        if self.transport not in SUPPORTED_REVIEW_TRANSPORTS:
            raise ConfigError(
                f"Unsupported review.transport '{self.transport}'. Allowed: {', '.join(SUPPORTED_REVIEW_TRANSPORTS)}."
            )
        if self.fallback not in SUPPORTED_REVIEW_FALLBACKS:
            raise ConfigError(
                f"Unsupported review.fallback '{self.fallback}'. Allowed: {', '.join(SUPPORTED_REVIEW_FALLBACKS)}."
            )
        if not isinstance(self.max_fix_rounds, int) or isinstance(self.max_fix_rounds, bool) or self.max_fix_rounds < 0 or self.max_fix_rounds > 10:
            raise ConfigError("review.max_fix_rounds must be an integer between 0 and 10.")
        if (
            not isinstance(self.timeout_seconds, int)
            or isinstance(self.timeout_seconds, bool)
            or self.timeout_seconds < 10
            or self.timeout_seconds > 3600
        ):
            raise ConfigError("review.timeout_seconds must be an integer between 10 and 3600.")
        if self.reasoning_effort and self.reasoning_effort not in SUPPORTED_REASONING_EFFORTS:
            raise ConfigError(
                f"Unsupported review.reasoning_effort '{self.reasoning_effort}'. "
                f"Allowed: {', '.join(SUPPORTED_REASONING_EFFORTS)}."
            )
        if not self.blocking_severities:
            raise ConfigError("review.blocking_severities must contain at least one severity.")
        for sev in self.blocking_severities:
            if sev not in SUPPORTED_REVIEW_SEVERITIES:
                raise ConfigError(
                    f"Unsupported severity '{sev}' in review.blocking_severities. "
                    f"Allowed: {', '.join(SUPPORTED_REVIEW_SEVERITIES)}."
                )
        for fname in ("implementer", "reviewer", "model", "reasoning_effort"):
            val = getattr(self, fname)
            if not str(val).strip():
                raise ConfigError(f"review.{fname} must not be empty.")
            _sanitize_value(str(val), f"review.{fname}")
        if self.t3_provider_instance:
            if any(ch.isspace() or ord(ch) < 32 for ch in self.t3_provider_instance):
                raise ConfigError("review.t3_provider_instance must not contain whitespace or control characters.")
            _sanitize_value(self.t3_provider_instance, "review.t3_provider_instance")

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "enabled": bool(self.enabled),
            "mode": self.mode,
            "implementer": self.implementer,
            "reviewer": self.reviewer,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "read_only": bool(self.read_only),
            "auto_fix": bool(self.auto_fix),
            "max_fix_rounds": int(self.max_fix_rounds),
            "skip_unchanged_code": bool(self.skip_unchanged_code),
            "blocking_severities": [s for s in dict.fromkeys(self.blocking_severities)],
            "require_passing_tests": bool(self.require_passing_tests),
            "fallback": self.fallback,
        }
        if self.transport != "legacy-delegate":
            payload["transport"] = self.transport
        if self.t3_provider_instance:
            payload["t3_provider_instance"] = self.t3_provider_instance
        if self.timeout_seconds != 300:
            payload["timeout_seconds"] = int(self.timeout_seconds)
        return payload

    def is_default(self) -> bool:
        return self.to_dict() == ReviewConfig().to_dict()

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ReviewConfig":
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ConfigError("'review' section in config.yaml must be a mapping.")
        defaults = cls()
        raw_sevs = data.get("blocking_severities")
        if raw_sevs is None:
            sevs = list(defaults.blocking_severities)
        elif isinstance(raw_sevs, list):
            sevs = [str(s).strip().lower() for s in raw_sevs if str(s).strip()]
        else:
            raise ConfigError("review.blocking_severities must be a list of severity names.")
        raw_rounds = data.get("max_fix_rounds", defaults.max_fix_rounds)
        if isinstance(raw_rounds, bool) or not isinstance(raw_rounds, int):
            raise ConfigError("review.max_fix_rounds must be an integer between 0 and 10.")
        raw_timeout = data.get("timeout_seconds", defaults.timeout_seconds)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
            raise ConfigError("review.timeout_seconds must be an integer between 10 and 3600.")
        raw_transport = data.get("transport")
        transport_val = (
            str(raw_transport).strip().lower()
            if raw_transport is not None and str(raw_transport).strip()
            else defaults.transport
        )
        cfg = cls(
            enabled=_parse_bool(data.get("enabled"), "review.enabled", defaults.enabled),
            mode=str(data.get("mode", defaults.mode)).strip().lower(),
            transport=transport_val,
            implementer=str(data.get("implementer", defaults.implementer)).strip().lower(),
            reviewer=str(data.get("reviewer", defaults.reviewer)).strip().lower(),
            t3_provider_instance=str(data.get("t3_provider_instance") or "").strip(),
            model=str(data.get("model", defaults.model)).strip(),
            reasoning_effort=str(data.get("reasoning_effort", defaults.reasoning_effort)).strip().lower(),
            read_only=_parse_bool(data.get("read_only"), "review.read_only", defaults.read_only),
            auto_fix=_parse_bool(data.get("auto_fix"), "review.auto_fix", defaults.auto_fix),
            max_fix_rounds=raw_rounds,
            skip_unchanged_code=_parse_bool(data.get("skip_unchanged_code"), "review.skip_unchanged_code", defaults.skip_unchanged_code),
            blocking_severities=sevs,
            require_passing_tests=_parse_bool(data.get("require_passing_tests"), "review.require_passing_tests", defaults.require_passing_tests),
            fallback=str(data.get("fallback", defaults.fallback)).strip().lower(),
            timeout_seconds=raw_timeout,
        )
        cfg.validate()
        return cfg


@dataclass
class ProjectConfig:
    """Versioned project-local configuration stored in .ag-init/config.yaml."""

    schema_version: int = CONFIG_SCHEMA_VERSION
    runtimes: List[str] = field(default_factory=lambda: ["antigravity"])
    profile: str = "full"
    language_in: str = "english"
    language_out: str = "english"
    badges: bool = False
    git_policy: str = "preserve"
    excluded_packages: List[str] = field(default_factory=list)
    included_rules: List[str] = field(default_factory=list)
    excluded_rules: List[str] = field(default_factory=list)
    selected_workflows: List[str] = field(default_factory=list)
    pinned_packages: Dict[str, str] = field(default_factory=dict)
    enabled_integrations: List[str] = field(default_factory=list)
    codex_hooks: bool = False
    codex_mcp: bool = False
    t3code: bool = False
    review: ReviewConfig = field(default_factory=ReviewConfig)
    project_profile: ProjectProfileConfig = field(default_factory=ProjectProfileConfig)

    def validate(self) -> None:
        if self.schema_version != CONFIG_SCHEMA_VERSION:
            raise ConfigError(
                f"Unsupported config schema_version {self.schema_version} (expected {CONFIG_SCHEMA_VERSION})."
            )
        if not self.runtimes:
            raise ConfigError("At least one runtime must be configured.")
        for rt in self.runtimes:
            if rt not in SUPPORTED_RUNTIMES:
                raise ConfigError(f"Unsupported runtime '{rt}'. Allowed: {', '.join(SUPPORTED_RUNTIMES)}.")
        if self.profile not in SUPPORTED_PROFILES:
            raise ConfigError(f"Unsupported profile '{self.profile}'. Allowed: {', '.join(SUPPORTED_PROFILES)}.")
        if self.git_policy not in SUPPORTED_GIT_POLICIES:
            raise ConfigError(
                f"Unsupported git_policy '{self.git_policy}'. Allowed: {', '.join(SUPPORTED_GIT_POLICIES)}."
            )
        for k, v in self.project_profile.to_dict().items():
            _sanitize_value(v, f"project_profile.{k}")
        for k, v in self.pinned_packages.items():
            _sanitize_value(v, f"pinned_packages.{k}")
        _sanitize_value(self.language_in, "language_in")
        _sanitize_value(self.language_out, "language_out")
        self.review.validate()

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "runtimes": list(dict.fromkeys(self.runtimes)),
            "profile": self.profile,
            "language_in": self.language_in,
            "language_out": self.language_out,
            "badges": bool(self.badges),
            "git_policy": self.git_policy,
            "excluded_packages": sorted(set(self.excluded_packages)),
            "included_rules": sorted(set(self.included_rules)),
            "excluded_rules": sorted(set(self.excluded_rules)),
            "selected_workflows": list(dict.fromkeys(self.selected_workflows)),
            "pinned_packages": dict(sorted(self.pinned_packages.items())),
            "enabled_integrations": sorted(set(self.enabled_integrations)),
            "codex": {
                "hooks": bool(self.codex_hooks),
                "mcp": bool(self.codex_mcp),
            },
        }
        if self.t3code:
            payload["t3code"] = True
        if not self.review.is_default():
            payload["review"] = self.review.to_dict()
        payload["project_profile"] = self.project_profile.to_dict()
        return payload

    def to_yaml(self) -> str:
        self.validate()
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectConfig":
        if not isinstance(data, dict):
            raise ConfigError(f"{CONFIG_REL_PATH} must contain a YAML mapping.")
        codex_section = data.get("codex") or {}
        if not isinstance(codex_section, dict):
            raise ConfigError("'codex' section in config.yaml must be a mapping.")
        cfg = cls(
            schema_version=int(data.get("schema_version", CONFIG_SCHEMA_VERSION)),
            runtimes=[str(r).strip().lower() for r in (data.get("runtimes") or ["antigravity"])],
            profile=str(data.get("profile", "full")).strip().lower(),
            language_in=str(data.get("language_in", "english")).strip(),
            language_out=str(data.get("language_out", "english")).strip(),
            badges=bool(data.get("badges", False)),
            git_policy=str(data.get("git_policy", "preserve")).strip().lower(),
            excluded_packages=[str(p) for p in (data.get("excluded_packages") or [])],
            included_rules=[str(r) for r in (data.get("included_rules") or [])],
            excluded_rules=[str(r) for r in (data.get("excluded_rules") or [])],
            selected_workflows=[str(w) for w in (data.get("selected_workflows") or [])],
            pinned_packages={str(k): str(v) for k, v in (data.get("pinned_packages") or {}).items()},
            enabled_integrations=[str(i) for i in (data.get("enabled_integrations") or [])],
            codex_hooks=_parse_bool(codex_section.get("hooks"), "codex.hooks", False),
            codex_mcp=_parse_bool(codex_section.get("mcp"), "codex.mcp", False),
            t3code=_parse_bool(data.get("t3code"), "t3code", False),
            review=ReviewConfig.from_dict(data.get("review")),
            project_profile=ProjectProfileConfig.from_dict(data.get("project_profile")),
        )
        cfg.validate()
        return cfg

    def effective_workflows(self) -> List[str]:
        if self.selected_workflows:
            return list(dict.fromkeys(self.selected_workflows))
        if self.profile == "lite":
            return list(DEFAULT_LITE_WORKFLOWS)
        return list(ALL_BASELINE_WORKFLOWS)


@dataclass
class InstalledPackageState:
    id: str
    version: str
    source: str
    integrity: Optional[str] = None
    revision: Optional[str] = None
    installed_at: str = ""
    destination: str = ".agents"
    skills: List[str] = field(default_factory=list)


@dataclass
class ManagedFileState:
    sha256: str
    owner: str = "ag-init"
    source_package: Optional[str] = None
    managed: bool = True


@dataclass
class ProjectState:
    """Generated lock/ownership state stored in .ag-init/state.json."""

    schema_version: int = STATE_SCHEMA_VERSION
    packages: Dict[str, InstalledPackageState] = field(default_factory=dict)
    managed_files: Dict[str, ManagedFileState] = field(default_factory=dict)
    known_workflows: List[str] = field(default_factory=list)
    imported_legacy_paths: List[str] = field(default_factory=list)
    codex_hook_registration_owned: Optional[bool] = None
    runtime_status: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    last_sync_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "last_sync_at": self.last_sync_at,
            "known_workflows": sorted(set(self.known_workflows)),
            "imported_legacy_paths": sorted(set(self.imported_legacy_paths)),
            "runtime_status": self.runtime_status,
            "packages": {
                pid: asdict(pkg) for pid, pkg in sorted(self.packages.items())
            },
            "managed_files": {
                rel: asdict(meta) for rel, meta in sorted(self.managed_files.items())
            },
        }
        if self.codex_hook_registration_owned is not None:
            payload["codex_hook_registration_owned"] = bool(self.codex_hook_registration_owned)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False) + "\n"

    def record_file(
        self,
        rel_path: str,
        sha256: str,
        *,
        owner: str = "ag-init",
        source_package: Optional[str] = None,
        managed: bool = True,
    ) -> None:
        norm = normalize_rel_path(rel_path)
        self.managed_files[norm] = ManagedFileState(
            sha256=sha256,
            owner=owner,
            source_package=source_package,
            managed=managed,
        )

    def remove_file(self, rel_path: str) -> None:
        norm = normalize_rel_path(rel_path)
        self.managed_files.pop(norm, None)

    def base_hash(self, rel_path: str) -> Optional[str]:
        norm = normalize_rel_path(rel_path)
        meta = self.managed_files.get(norm)
        return meta.sha256 if meta else None

    def touch(self) -> None:
        self.last_sync_at = datetime.now(timezone.utc).isoformat()

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectState":
        if not isinstance(data, dict):
            raise ConfigError(f"{STATE_REL_PATH} must contain a JSON object.")
        packages: Dict[str, InstalledPackageState] = {}
        for pid, raw in (data.get("packages") or {}).items():
            if isinstance(raw, dict):
                packages[str(pid)] = InstalledPackageState(
                    id=str(raw.get("id", pid)),
                    version=str(raw.get("version", "unknown")),
                    source=str(raw.get("source", "unknown")),
                    integrity=raw.get("integrity"),
                    revision=raw.get("revision"),
                    installed_at=str(raw.get("installed_at", "")),
                    destination=str(raw.get("destination", ".agents")),
                    skills=[str(s) for s in (raw.get("skills") or [])],
                )
        managed_files: Dict[str, ManagedFileState] = {}
        for rel, raw in (data.get("managed_files") or {}).items():
            if isinstance(raw, dict) and raw.get("sha256"):
                norm = normalize_rel_path(rel)
                managed_files[norm] = ManagedFileState(
                    sha256=str(raw["sha256"]),
                    owner=str(raw.get("owner", "ag-init")),
                    source_package=raw.get("source_package"),
                    managed=bool(raw.get("managed", True)),
                )
        raw_hook_owned = data.get("codex_hook_registration_owned")
        hook_owned: Optional[bool] = raw_hook_owned if isinstance(raw_hook_owned, bool) else None
        return cls(
            schema_version=int(data.get("schema_version", STATE_SCHEMA_VERSION)),
            packages=packages,
            managed_files=managed_files,
            known_workflows=[str(w) for w in (data.get("known_workflows") or [])],
            imported_legacy_paths=[normalize_rel_path(str(p)) for p in (data.get("imported_legacy_paths") or [])],
            codex_hook_registration_owned=hook_owned,
            runtime_status=dict(data.get("runtime_status") or {}),
            last_sync_at=str(data.get("last_sync_at", "")),
        )


def recover_codex_hook_ownership(
    project_dir: Path,
    state: ProjectState,
    *,
    warnings: Optional[List[str]] = None,
) -> Tuple[bool, bool, bool]:
    """Recover pre-0.6.4 Codex hook registration ownership before persisting state.json.

    Returns `(hook_reg_owned, hook_flag_explicit, hook_ownership_ambiguous)`.
    Preserves an explicit boolean `codex_hook_registration_owned` value in `state.json`
    (including explicit `False`), treats missing/`None` as unknown, and consults validated
    chronological backup history across `init`, `update`, and `migrate-legacy` snapshots.
    """
    state_json_path = project_dir / STATE_REL_PATH
    hook_flag_explicit = False
    if state_json_path.is_file():
        try:
            raw_state_obj = json.loads(state_json_path.read_text(encoding="utf-8"))
            hook_flag_explicit = (
                isinstance(raw_state_obj, dict)
                and isinstance(raw_state_obj.get("codex_hook_registration_owned"), bool)
            )
        except Exception:
            pass
    if state.codex_hook_registration_owned is True:
        return True, hook_flag_explicit, False
    if state.codex_hook_registration_owned is False:
        return False, True, False
    has_hook_artifact = (
        (project_dir / ".codex" / "hooks.json").is_file()
        or ".codex/hooks/ag_init_guard.py" in state.managed_files
        or (project_dir / ".codex" / "hooks" / "ag_init_guard.py").is_file()
    )
    if state_json_path.is_file() and has_hook_artifact:
        manifest_created = load_backup_created_paths(
            project_dir,
            reasons=("init", "update", "migrate-legacy"),
            warnings=warnings,
        )
        if ".codex/hooks.json" in manifest_created:
            return True, False, False
        if ".codex/hooks/ag_init_guard.py" in state.managed_files:
            return False, False, True
    return False, False, False


def load_project_config(project_dir: Path) -> Optional[ProjectConfig]:
    """Load .ag-init/config.yaml if present."""
    cfg_path = resolve_safe_path(project_dir, CONFIG_REL_PATH)
    if not cfg_path.is_file():
        return None
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {CONFIG_REL_PATH}: {exc}") from exc
    if raw is None:
        return ProjectConfig()
    return ProjectConfig.from_dict(raw)


def save_project_config(project_dir: Path, config: ProjectConfig) -> Path:
    """Persist validated config to .ag-init/config.yaml atomically."""
    cfg_path = resolve_safe_path(project_dir, CONFIG_REL_PATH)
    atomic_write_text(cfg_path, config.to_yaml())
    return cfg_path


def load_project_state(project_dir: Path) -> ProjectState:
    """Load .ag-init/state.json if present, or return an empty state."""
    state_path = resolve_safe_path(project_dir, STATE_REL_PATH)
    if not state_path.is_file():
        return ProjectState()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {STATE_REL_PATH}: {exc}") from exc
    return ProjectState.from_dict(raw)


def save_project_state(project_dir: Path, state: ProjectState) -> Path:
    """Persist generated state to .ag-init/state.json atomically."""
    state.touch()
    state_path = resolve_safe_path(project_dir, STATE_REL_PATH)
    atomic_write_text(state_path, state.to_json())
    return state_path


def detect_legacy_runtimes(project_dir: Path) -> List[str]:
    """Detect runtimes from legacy project artifacts when config.yaml does not yet exist."""
    detected: List[str] = []
    agents_dir = project_dir / ".agents"
    codex_dir = project_dir / ".codex"
    gemini_md = project_dir / "GEMINI.md"
    gemini_dir = project_dir / ".gemini"
    agents_md = project_dir / "AGENTS.md"

    agents_md_text = ""
    if agents_md.is_file():
        try:
            agents_md_text = agents_md.read_text(encoding="utf-8")
        except OSError:
            pass

    if agents_dir.is_dir():
        detected.append("antigravity")
    if gemini_md.is_file() or gemini_dir.is_dir():
        detected.append("gemini")
    if codex_dir.is_dir() or "<!-- ag-kit:codex:start -->" in agents_md_text or "<!-- ag-init:runtime:codex:start -->" in agents_md_text:
        detected.append("codex")

    if not detected:
        return ["antigravity"]
    return list(dict.fromkeys(detected))


def extract_profile_from_agents_md(agents_md_path: Path) -> Optional[ProjectProfileConfig]:
    """One-time extraction of user-filled Project Profile fields from legacy AGENTS.md."""
    if not agents_md_path.is_file():
        return None
    try:
        text = agents_md_path.read_text(encoding="utf-8")
    except OSError:
        return None

    m = re.search(
        r"<!-- ag-init:rule:project-profile:start -->(.*?)<!-- ag-init:rule:project-profile:end -->",
        text,
        flags=re.DOTALL,
    )
    if not m:
        return None
    block = m.group(1)
    profile = ProjectProfileConfig()
    found_any = False

    for field_name, label in _PROFILE_FIELD_MAP.items():
        line_rx = re.compile(rf"^[ \t]*-[ \t]*\*\*{re.escape(label)}:\*\*[ \t]*(.+?)[ \t]*$", re.MULTILINE)
        hit = line_rx.search(block)
        if hit:
            raw_val = hit.group(1).strip()
            # Drop boilerplate parentheticals from untouched template defaults
            if raw_val.startswith("TBD"):
                continue
            if field_name == "dev_os_shell" and raw_val.startswith("Windows · PowerShell (follow AG Kit"):
                # Don't migrate hardcoded boilerplate assumption as user-authored data
                continue
            if field_name == "environment" and raw_val.startswith("variables are documented in `.env.example`"):
                continue
            if field_name == "commands" and raw_val.count("`TBD`") >= 5:
                continue
            if not _is_empty_or_tbd(raw_val):
                try:
                    _sanitize_value(raw_val, f"project_profile.{field_name}")
                    setattr(profile, field_name, raw_val)
                    found_any = True
                except ConfigError:
                    continue

    return profile if found_any else None


def infer_project_profile(project_dir: Path) -> ProjectProfileConfig:
    """Infer only reliable, factual Project Profile fields from project files.

    Never guesses unverified values and never assumes Windows/PowerShell.
    """
    profile = ProjectProfileConfig()
    if not project_dir.is_dir():
        return profile

    stacks: List[str] = []
    commands_parts: List[str] = []
    pkg_mgr = "TBD"

    # Python evidence
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        stacks.append("Python")
        if (project_dir / "uv.lock").is_file():
            pkg_mgr = "uv"
            commands_parts.extend(["install `uv sync --extra dev`", "test `uv run pytest -q`", "build `uv build`"])
        elif (project_dir / "poetry.lock").is_file():
            pkg_mgr = "poetry"
            commands_parts.extend(["install `poetry install`", "test `poetry run pytest`"])
        else:
            pkg_mgr = "pip"

    # Node / JS / TS evidence
    pkg_json = project_dir / "package.json"
    if pkg_json.is_file():
        stacks.append("Node.js")
        if pkg_mgr == "TBD":
            if (project_dir / "pnpm-lock.yaml").is_file():
                pkg_mgr = "pnpm"
            elif (project_dir / "yarn.lock").is_file():
                pkg_mgr = "yarn"
            elif (project_dir / "bun.lockb").is_file() or (project_dir / "bun.lock").is_file():
                pkg_mgr = "bun"
            elif (project_dir / "package-lock.json").is_file():
                pkg_mgr = "npm"
        try:
            pkg_data = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg_data.get("scripts") or {}
            runner = pkg_mgr if pkg_mgr in ("pnpm", "yarn", "bun", "npm") else "npm"
            for script_key in ("dev", "test", "lint", "typecheck", "build"):
                if script_key in scripts:
                    cmd = f"{runner} {script_key}" if runner in ("pnpm", "yarn") and script_key != "dev" else f"{runner} run {script_key}"
                    commands_parts.append(f"{script_key} `{cmd}`")
        except Exception:
            pass

    if (project_dir / "Cargo.toml").is_file():
        stacks.append("Rust")
        if pkg_mgr == "TBD":
            pkg_mgr = "cargo"
            commands_parts.extend(["test `cargo test`", "build `cargo build`"])

    if (project_dir / "go.mod").is_file():
        stacks.append("Go")
        if pkg_mgr == "TBD":
            pkg_mgr = "go"
            commands_parts.extend(["test `go test ./...`", "build `go build ./...`"])

    key_dirs: List[str] = []
    for name in ("src", "app", "lib", "tests", "docs", "scripts"):
        d = project_dir / name
        if not d.is_dir():
            continue
        if name == "docs":
            entries = [p.name for p in d.iterdir()]
            if not entries or entries == ["engineering-reference.md"]:
                continue
        key_dirs.append(f"`{name}/`")

    if stacks:
        profile.stack = " / ".join(stacks)
    if pkg_mgr != "TBD":
        profile.package_manager = pkg_mgr
    if commands_parts:
        profile.commands = " · ".join(dict.fromkeys(commands_parts))
    if key_dirs:
        profile.key_directories = ", ".join(key_dirs)
    # Deliberately leave dev_os_shell as TBD — never hardcode Windows/PowerShell.
    return profile


def parse_runtime_list(raw: Optional[Sequence[str]], *, codex_flag: bool = False) -> Optional[List[str]]:
    """Normalize runtime names from CLI flags, returning None if omitted."""
    if not raw and not codex_flag:
        return None
    items: List[str] = []
    if codex_flag:
        items.append("codex")
    if raw:
        for entry in raw:
            for part in entry.split(","):
                name = part.strip().lower()
                if not name:
                    continue
                if name in ("antigravity", "ag"):
                    items.append("antigravity")
                elif name in ("gemini", "gemini-cli"):
                    items.append("gemini")
                elif name in ("codex", "codex-cli", "openai-codex"):
                    items.append("codex")
                else:
                    raise ConfigError(
                        f"Unknown runtime '{part}'. Supported runtimes: {', '.join(SUPPORTED_RUNTIMES)}."
                    )
    return list(dict.fromkeys(items))


def get_personal_defaults_path() -> Path:
    """Return cross-platform personal defaults file path (read-only unless user saves it)."""
    import os

    override = os.environ.get("AG_INIT_CONFIG_DIR")
    if override:
        return Path(override) / PERSONAL_DEFAULTS_FILENAME
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "ag-init" / PERSONAL_DEFAULTS_FILENAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "ag-init" / PERSONAL_DEFAULTS_FILENAME
    return Path.home() / ".config" / "ag-init" / PERSONAL_DEFAULTS_FILENAME


def load_personal_defaults() -> Dict[str, Any]:
    """Load optional personal defaults YAML mapping (strictly read-only)."""
    path = get_personal_defaults_path()
    if not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError) as exc:
        raise ConfigError(f"Invalid personal defaults file '{path}': {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Personal defaults file '{path}' must contain a YAML mapping.")
    return raw


def resolve_effective_config(
    project_dir: Path,
    *,
    runtimes: Optional[Sequence[str]] = None,
    codex_flag: bool = False,
    profile: Optional[str] = None,
    language_in: Optional[str] = None,
    language_out: Optional[str] = None,
    badges: Optional[bool] = None,
    git_policy: Optional[str] = None,
    excluded_packages: Optional[Sequence[str]] = None,
    include_rules: Optional[Sequence[str]] = None,
    exclude_rules: Optional[Sequence[str]] = None,
    selected_workflows: Optional[Sequence[str]] = None,
    codex_hooks: Optional[bool] = None,
    codex_mcp: Optional[bool] = None,
    t3code: Optional[bool] = None,
    review_enabled: Optional[bool] = None,
    review_mode: Optional[str] = None,
    review_transport: Optional[str] = None,
    review_t3_provider_instance: Optional[str] = None,
    review_model: Optional[str] = None,
    review_reasoning_effort: Optional[str] = None,
    review_fallback: Optional[str] = None,
    review_max_fix_rounds: Optional[int] = None,
    review_read_only: Optional[bool] = None,
    review_timeout_seconds: Optional[int] = None,
) -> tuple[ProjectConfig, bool]:
    """Resolve effective config using strict precedence: CLI > project config > personal defaults > legacy > defaults.

    Returns (config, existed_on_disk). Omitted CLI options must be passed as None so explicit
    False values (e.g. --no-badges, --no-codex-hooks, --no-t3code) override persisted settings accurately.
    """
    existing = load_project_config(project_dir)
    existed_on_disk = existing is not None
    if existing is not None:
        cfg = existing
    else:
        personal = load_personal_defaults()
        cfg = ProjectConfig.from_dict(personal) if personal else ProjectConfig()
        if "runtimes" not in personal:
            cfg.runtimes = detect_legacy_runtimes(project_dir)
        legacy_profile = extract_profile_from_agents_md(project_dir / "AGENTS.md")
        if legacy_profile is not None:
            cfg.project_profile.merge_missing_from(legacy_profile)

    # Infer only missing (TBD) profile fields from reliable project evidence.
    cfg.project_profile.merge_missing_from(infer_project_profile(project_dir))

    cli_runtimes = parse_runtime_list(runtimes, codex_flag=codex_flag)
    if cli_runtimes is not None:
        cfg.runtimes = cli_runtimes

    if profile is not None:
        cfg.profile = profile.strip().lower()
    if language_in is not None:
        cfg.language_in = language_in.strip()
    if language_out is not None:
        cfg.language_out = language_out.strip()
    if badges is not None:
        cfg.badges = badges
    if git_policy is not None:
        cfg.git_policy = git_policy.strip().lower()
    if excluded_packages is not None:
        cfg.excluded_packages = sorted(set(excluded_packages))
    if include_rules is not None:
        inc = set(cfg.included_rules)
        exc = set(cfg.excluded_rules)
        for rid in include_rules:
            inc.add(rid)
            exc.discard(rid)
        cfg.included_rules = sorted(inc)
        cfg.excluded_rules = sorted(exc)
    if exclude_rules is not None:
        inc = set(cfg.included_rules)
        exc = set(cfg.excluded_rules)
        for rid in exclude_rules:
            exc.add(rid)
            inc.discard(rid)
        cfg.included_rules = sorted(inc)
        cfg.excluded_rules = sorted(exc)
    if selected_workflows is not None:
        cfg.selected_workflows = list(dict.fromkeys(selected_workflows))
    if codex_hooks is not None:
        cfg.codex_hooks = codex_hooks
    if codex_mcp is not None:
        cfg.codex_mcp = codex_mcp
    if t3code is not None:
        cfg.t3code = t3code
    if review_enabled is not None:
        cfg.review.enabled = review_enabled
    if review_mode is not None:
        cfg.review.mode = review_mode.strip().lower()
    if review_transport is not None:
        cfg.review.transport = review_transport.strip().lower()
    if review_t3_provider_instance is not None:
        cfg.review.t3_provider_instance = review_t3_provider_instance.strip()
    if review_model is not None:
        cfg.review.model = review_model.strip()
    if review_reasoning_effort is not None:
        cfg.review.reasoning_effort = review_reasoning_effort.strip().lower()
    if review_fallback is not None:
        cfg.review.fallback = review_fallback.strip().lower()
    if review_max_fix_rounds is not None:
        cfg.review.max_fix_rounds = review_max_fix_rounds
    if review_read_only is not None:
        cfg.review.read_only = review_read_only
    if review_timeout_seconds is not None:
        cfg.review.timeout_seconds = review_timeout_seconds

    cfg.validate()
    return cfg, existed_on_disk
