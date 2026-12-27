"""Thin Typer CLI application for ag-init.

Documented exit codes:
  0: Success (or healthy diagnostics)
  1: Runtime / I/O / package installation failure
  2: Unresolved conflict or legacy duplicate/marker needing manual resolution
  3: Validation error (invalid config, markers, registry, unsafe path, doctor errors)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import List, Optional

# Apply Python 3.14+ Rich unicode compatibility patch before importing typer or rich
import ag_init._compat  # noqa: F401

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from ag_init import __version__
from ag_init.config import (
    ConfigError,
    load_project_config,
    resolve_effective_config,
)
from ag_init.diagnostics import (
    collect_status,
    generate_handoff,
    measure_context,
    run_doctor,
)
from ag_init.fs_ops import (
    BackupError,
    ChangePlan,
    EXIT_CONFLICT,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_VALIDATION,
    MarkerValidationError,
    PathSafetyError,
    build_restore_plan,
    list_backups,
    restore_backup,
)
from ag_init.hygiene import initialize_git_if_requested, setup_docs_directory
from ag_init.installer import install_ag_init, uninstall_ag_init, update_ag_init
from ag_init.migrate import build_migration_plan, run_migration
from ag_init.registry import PackageRegistry, RegistryError, normalize_package_id
from ag_init.rules_merger import RuleRegistry, get_rule_delimiters, merge_rules_into_agents_md
from ag_init.workspace import (
    WorkspaceOperationResult,
    execute_workspace_operation,
    remove_packages_from_workspace,
)

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

app = typer.Typer(
    name="ag-init",
    help="Automated workspace initializer for Google Antigravity, Gemini CLI, and OpenAI Codex.",
    no_args_is_help=False,
)
rules_app = typer.Typer(name="rules", help="Inspect, list, add, and sync rules in AGENTS.md.")
backups_app = typer.Typer(name="backups", help="List, preview, and restore workspace backups safely.")
packages_app = typer.Typer(name="packages", help="List, install, update, and remove registry packages.")
review_app = typer.Typer(name="review", help="Configure, run, inspect, and verify independent code reviews.")
compatibility_app = typer.Typer(
    name="compatibility",
    help="Offline compatibility check, repair sync, and verification for Antigravity and Codex.",
)

app.add_typer(rules_app, name="rules")
app.add_typer(backups_app, name="backups")
app.add_typer(packages_app, name="packages")
app.add_typer(review_app, name="review")
app.add_typer(compatibility_app, name="compatibility")

console = Console(legacy_windows=False)
KNOWN_PACKAGES = {"impeccable", "ag-kit"}


def normalize_package_name(name: str) -> str:
    """Normalize user-supplied package identifier to canonical name."""
    return normalize_package_id(name)


def parse_excluded_packages(
    exclude_packages: Optional[List[str]] = None,
    no_impeccable: bool = False,
    no_ag_kit: bool = False,
    project_dir: Optional[Path] = None,
) -> set[str]:
    """Resolve and validate set of packages to exclude from installation/update."""
    known = set(KNOWN_PACKAGES)
    try:
        reg = PackageRegistry(project_dir=project_dir)
        known |= set(reg.packages.keys())
    except RegistryError:
        pass

    excluded: set[str] = set()
    if no_impeccable:
        excluded.add("impeccable")
    if no_ag_kit:
        excluded.add("ag-kit")

    if exclude_packages:
        for item in exclude_packages:
            for part in item.split(","):
                part = part.strip()
                if not part:
                    continue
                norm = normalize_package_name(part)
                if norm in known:
                    excluded.add(norm)
                else:
                    console.print(
                        f"[yellow][!] Warning: Unknown package '{part}' in --exclude. "
                        f"Known packages: {', '.join(sorted(known))}[/yellow]"
                    )
    return excluded


def version_callback(value: bool) -> None:
    if value:
        console.print(f"[bold cyan]ag-init[/bold cyan] version [green]{__version__}[/green]")
        raise typer.Exit()


def _print_plan_summary(plan: ChangePlan, *, title: str = "Planned Changes") -> None:
    summary = plan.to_summary_dict()
    table = Table(title=title, border_style="cyan")
    table.add_column("Action", style="bold")
    table.add_column("Count", justify="right")
    table.add_column("Sample Paths")

    rows = [
        ("Add", summary["add"], "green"),
        ("Update", summary["update"], "cyan"),
        ("Replace", summary["replace"], "magenta"),
        ("Remove", summary["remove"], "yellow"),
        ("Preserve local", summary["preserve_local"], "blue"),
        ("Preserve deleted", summary["preserve_deleted"], "blue"),
        ("Preserve legacy", summary["preserve_legacy"], "yellow"),
        ("Conflicts", [c["path"] for c in summary["conflicts"]], "red"),
    ]
    for label, paths, color in rows:
        if paths:
            sample = ", ".join(paths[:5])
            if len(paths) > 5:
                sample += f" (+{len(paths) - 5} more)"
            table.add_row(f"[{color}]{label}[/{color}]", str(len(paths)), sample)
    table.add_row("[dim]Unchanged[/dim]", str(summary["noop_count"]), "-")
    console.print(table)

    for item in summary["unknown"]:
        console.print(f"  [yellow][?] Unknown (not fetched):[/yellow] {item}")
    for conflict in summary["conflicts"]:
        console.print(f"  [red][!] Conflict ({conflict['action']}):[/red] {conflict['path']} — {conflict['reason']}")
    for warning in summary["warnings"]:
        console.print(f"  [yellow][!][/yellow] {warning}")


def _print_workspace_result(res: WorkspaceOperationResult, *, title: str, dry_run: bool) -> None:
    for pid, err in res.failed_packages:
        console.print(f"  [bold red][x] {pid} failed:[/bold red] {err}")
    for staged in res.staged_packages:
        if staged.ok:
            console.print(
                f"  [green][+][/green] {staged.package_id}: {staged.source} (version: {staged.version})"
            )

    _print_plan_summary(res.report.plan, title=title)

    if res.report.rollback_failures:
        console.print(
            f"  [bold red][x] Apply failed AND rollback was incomplete:[/bold red] {res.report.error}"
        )
        console.print(f"  [yellow][!] Backup snapshot preserved for manual recovery:[/yellow] {res.report.backup_id}")
        for fail in res.report.rollback_failures:
            console.print(f"    [red]- {fail['path']}:[/red] {fail['reason']}")
    elif res.report.rolled_back:
        console.print(f"  [bold red][x] Apply failed and rolled back cleanly:[/bold red] {res.report.error}")
        if res.report.backup_id:
            console.print(f"  [dim][+] Backup snapshot preserved:[/dim] {res.report.backup_id}")
    elif res.report.backup_id:
        console.print(f"  [dim][+] Backup snapshot created:[/dim] {res.report.backup_id}")

    if res.new_workflows:
        console.print(
            f"  [cyan][+] New upstream workflow(s) detected:[/cyan] {', '.join(res.new_workflows)}"
        )

    summary_table = Table(title="Workspace Summary", border_style="dim")
    summary_table.add_column("Item", style="bold")
    summary_table.add_column("Value")
    summary_table.add_row("Runtimes", ", ".join(res.config.runtimes))
    summary_table.add_row("Profile", res.config.profile)
    summary_table.add_row("Language", f"in={res.config.language_in}, out={res.config.language_out}")
    summary_table.add_row("Badges", "allowed" if res.config.badges else "prohibited")
    summary_table.add_row("Git policy", res.config.git_policy)
    if res.config.excluded_packages:
        summary_table.add_row("Excluded packages", ", ".join(res.config.excluded_packages))
    if res.generated_antigravity_agents_count:
        summary_table.add_row("Antigravity agents", f"{res.generated_antigravity_agents_count} MD role(s)")
    if res.generated_agents_count:
        summary_table.add_row("Codex agents", f"{res.generated_agents_count} TOML role(s)")
    if res.generated_workflow_skills_count:
        summary_table.add_row("Workflow skills", f"{res.generated_workflow_skills_count} shared skill(s)")
    for pkg in res.staged_packages:
        if pkg.package_id == "impeccable" and pkg.ok:
            summary_table.add_row("Impeccable", f"{pkg.version} ({pkg.source})")
    console.print()
    console.print(summary_table)

    if dry_run:
        console.print("\n[dim]Dry run complete — no target files were modified.[/dim]\n")
    elif res.exit_code == EXIT_OK:
        console.print("\n[bold green][+] Workspace operation complete![/bold green]\n")
    elif res.exit_code == EXIT_CONFLICT:
        console.print(
            "\n[bold yellow][!] Completed with unresolved conflicts (exit 2). "
            "Review flagged files and backups before overwriting.[/bold yellow]\n"
        )
    else:
        console.print("\n[bold red][x] Operation did not complete cleanly.[/bold red]\n")


def _run_init_or_update(
    *,
    mode: str,
    path: Path,
    language_in: Optional[str],
    language_out: Optional[str],
    badges: Optional[bool],
    runtime: Optional[List[str]],
    codex: bool,
    profile: Optional[str],
    git_policy: Optional[str],
    workflow: Optional[List[str]],
    codex_hooks: Optional[bool],
    codex_mcp: Optional[bool],
    t3code: Optional[bool] = None,
    rules_dir: Optional[Path],
    include_rule: Optional[List[str]],
    exclude_rule: Optional[List[str]],
    skip_upstream: bool,
    exclude_package: Optional[List[str]],
    no_impeccable: bool,
    no_ag_kit: bool,
    strategy: str,
    git_init: bool,
    dry_run: bool,
) -> None:
    target_dir = path.resolve()
    explicit_excludes = None
    if exclude_package or no_impeccable or no_ag_kit:
        explicit_excludes = sorted(
            parse_excluded_packages(
                exclude_packages=exclude_package,
                no_impeccable=no_impeccable,
                no_ag_kit=no_ag_kit,
                project_dir=target_dir if target_dir.exists() else None,
            )
        )

    try:
        config, _existed = resolve_effective_config(
            target_dir,
            runtimes=runtime,
            codex_flag=codex,
            profile=profile,
            language_in=language_in,
            language_out=language_out,
            badges=badges,
            git_policy=git_policy,
            excluded_packages=explicit_excludes,
            include_rules=include_rule,
            exclude_rules=exclude_rule,
            selected_workflows=workflow,
            codex_hooks=codex_hooks,
            codex_mcp=codex_mcp,
            t3code=t3code,
        )
    except (ConfigError, PathSafetyError, RegistryError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    dry_badge = " [bold red](DRY RUN)[/bold red]" if dry_run else ""
    heading = "Workspace Initializer" if mode == "init" else "Workspace Updater"
    console.print(
        Panel(
            f"[bold cyan]ag-init {heading}[/bold cyan] [dim]v{__version__}[/dim]{dry_badge}\n"
            f"[dim]Target:[/dim] [yellow]{target_dir}[/yellow]\n"
            f"[dim]Runtimes:[/dim] [cyan]{', '.join(config.runtimes)}[/cyan] | [dim]Profile:[/dim] {config.profile}",
            border_style="cyan",
        )
    )

    try:
        res = execute_workspace_operation(
            target_dir,
            config,
            reason=mode,
            strategy=strategy,
            skip_upstream=skip_upstream,
            dry_run=dry_run,
            rules_dir=rules_dir,
            only_installed_rules=(mode == "update" and (target_dir / "AGENTS.md").is_file()),
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, RegistryError, ValueError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if not dry_run and res.exit_code in (EXIT_OK, EXIT_CONFLICT):
        setup_docs_directory(target_dir, dry_run=False)
        if git_init:
            initialize_git_if_requested(target_dir, git_init=True, dry_run=False)

    _print_workspace_result(
        res,
        title="Workspace Update Plan" if mode == "update" else "Workspace Initialization Plan",
        dry_run=dry_run,
    )
    if res.exit_code != EXIT_OK:
        raise typer.Exit(code=res.exit_code)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    path: Path = typer.Option(Path("."), "--path", "-p", help="Target project directory", file_okay=False, dir_okay=True),
    language_in: Optional[str] = typer.Option(None, "--language-in", help="Input natural language directive"),
    language_out: Optional[str] = typer.Option(None, "--language-out", help="Output natural language directive"),
    badges: Optional[bool] = typer.Option(
        None, "--badges/--no-badges", help="Allow or prohibit decorative badges/pills in UI (default: prohibit)"
    ),
    runtime: Optional[List[str]] = typer.Option(
        None, "--runtime", help="Target runtime(s): antigravity, gemini, codex (repeatable or comma-separated)"
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="Toolkit profile: 'full' or 'lite'"),
    git_policy: Optional[str] = typer.Option(
        None, "--git-policy", help="Branch policy: 'preserve', 'main-only', or 'branching'"
    ),
    workflow: Optional[List[str]] = typer.Option(
        None, "--workflow", help="Select workflow(s) to generate explicit Codex skills for (repeatable)"
    ),
    codex_hooks: Optional[bool] = typer.Option(
        None, "--codex-hooks/--no-codex-hooks", help="Enable/disable opt-in .codex/hooks.json safety guard"
    ),
    codex_mcp: Optional[bool] = typer.Option(
        None, "--codex-mcp/--no-codex-mcp", help="Enable/disable opt-in .codex/config.toml MCP entries"
    ),
    t3code: Optional[bool] = typer.Option(
        None, "--t3code/--no-t3code", help="Enable/disable opt-in T3 Code project actions in root t3.json"
    ),
    rules_dir: Optional[Path] = typer.Option(
        None, "--rules-dir", help="Custom directory containing markdown rule snippets", exists=True, file_okay=False, dir_okay=True
    ),
    include_rule: Optional[List[str]] = typer.Option(None, "--include-rule", help="Activate a rule ID (repeatable)"),
    exclude_rule: Optional[List[str]] = typer.Option(None, "--exclude-rule", help="Deactivate a rule ID (repeatable)"),
    skip_upstream: bool = typer.Option(
        False, "--skip-upstream", help="Skip live npm/GitHub downloads and use bundled templates offline"
    ),
    exclude_package: Optional[List[str]] = typer.Option(
        None, "--exclude", "--exclude-package", help="Exclude package(s): 'impeccable', 'ag-kit' (repeatable or comma-separated)"
    ),
    no_impeccable: bool = typer.Option(False, "--no-impeccable", "--skip-impeccable", help="Exclude pbakaus/impeccable skill"),
    no_ag_kit: bool = typer.Option(False, "--no-ag-kit", "--skip-ag-kit", help="Exclude ag-kit managed .agents tree"),
    codex: bool = typer.Option(
        False, "--codex", help="Configure workspace for OpenAI Codex (shared .agents/skills/ + .codex/agents/*.toml)"
    ),
    git_init: bool = typer.Option(False, "--git-init", help="Initialize git repository if missing"),
    force: bool = typer.Option(False, "--force", "-f", help="Non-interactive execution"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview actions without writing files or creating backups"),
    version: Optional[bool] = typer.Option(
        None, "--version", "-v", help="Show version and exit", callback=version_callback, is_eager=True
    ),
) -> None:
    """Initialize a project workspace with AG Kit, Impeccable, runtime adapters, and rules."""
    if ctx.invoked_subcommand is not None:
        return
    _run_init_or_update(
        mode="init",
        path=path,
        language_in=language_in,
        language_out=language_out,
        badges=badges,
        runtime=runtime,
        codex=codex,
        profile=profile,
        git_policy=git_policy,
        workflow=workflow,
        codex_hooks=codex_hooks,
        codex_mcp=codex_mcp,
        t3code=t3code,
        rules_dir=rules_dir,
        include_rule=include_rule,
        exclude_rule=exclude_rule,
        skip_upstream=skip_upstream,
        exclude_package=exclude_package,
        no_impeccable=no_impeccable,
        no_ag_kit=no_ag_kit,
        strategy="merge",
        git_init=git_init,
        dry_run=dry_run,
    )


@app.command("init")
def init_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p", help="Target project directory", file_okay=False, dir_okay=True),
    language_in: Optional[str] = typer.Option(None, "--language-in"),
    language_out: Optional[str] = typer.Option(None, "--language-out"),
    badges: Optional[bool] = typer.Option(None, "--badges/--no-badges"),
    runtime: Optional[List[str]] = typer.Option(None, "--runtime"),
    profile: Optional[str] = typer.Option(None, "--profile"),
    git_policy: Optional[str] = typer.Option(None, "--git-policy"),
    workflow: Optional[List[str]] = typer.Option(None, "--workflow"),
    codex_hooks: Optional[bool] = typer.Option(None, "--codex-hooks/--no-codex-hooks"),
    codex_mcp: Optional[bool] = typer.Option(None, "--codex-mcp/--no-codex-mcp"),
    t3code: Optional[bool] = typer.Option(None, "--t3code/--no-t3code"),
    rules_dir: Optional[Path] = typer.Option(None, "--rules-dir", exists=True, file_okay=False, dir_okay=True),
    include_rule: Optional[List[str]] = typer.Option(None, "--include-rule"),
    exclude_rule: Optional[List[str]] = typer.Option(None, "--exclude-rule"),
    skip_upstream: bool = typer.Option(False, "--skip-upstream"),
    exclude_package: Optional[List[str]] = typer.Option(None, "--exclude", "--exclude-package"),
    no_impeccable: bool = typer.Option(False, "--no-impeccable", "--skip-impeccable"),
    no_ag_kit: bool = typer.Option(False, "--no-ag-kit", "--skip-ag-kit"),
    codex: bool = typer.Option(False, "--codex"),
    git_init: bool = typer.Option(False, "--git-init"),
    force: bool = typer.Option(False, "--force", "-f"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Explicit alias for initializing a project workspace."""
    _run_init_or_update(
        mode="init",
        path=path,
        language_in=language_in,
        language_out=language_out,
        badges=badges,
        runtime=runtime,
        codex=codex,
        profile=profile,
        git_policy=git_policy,
        workflow=workflow,
        codex_hooks=codex_hooks,
        codex_mcp=codex_mcp,
        t3code=t3code,
        rules_dir=rules_dir,
        include_rule=include_rule,
        exclude_rule=exclude_rule,
        skip_upstream=skip_upstream,
        exclude_package=exclude_package,
        no_impeccable=no_impeccable,
        no_ag_kit=no_ag_kit,
        strategy="merge",
        git_init=git_init,
        dry_run=dry_run,
    )


@app.command("update")
def update_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p", help="Target project directory", file_okay=False, dir_okay=True),
    strategy: str = typer.Option("merge", "--strategy", help="'merge' (3-way hash merge) or 'replace' (managed paths, backed up first)"),
    skip_upstream: bool = typer.Option(False, "--skip-upstream", help="Use bundled templates offline instead of live upstream"),
    language_in: Optional[str] = typer.Option(None, "--language-in"),
    language_out: Optional[str] = typer.Option(None, "--language-out"),
    badges: Optional[bool] = typer.Option(None, "--badges/--no-badges"),
    runtime: Optional[List[str]] = typer.Option(None, "--runtime"),
    profile: Optional[str] = typer.Option(None, "--profile"),
    git_policy: Optional[str] = typer.Option(None, "--git-policy"),
    workflow: Optional[List[str]] = typer.Option(None, "--workflow"),
    codex_hooks: Optional[bool] = typer.Option(None, "--codex-hooks/--no-codex-hooks"),
    codex_mcp: Optional[bool] = typer.Option(None, "--codex-mcp/--no-codex-mcp"),
    t3code: Optional[bool] = typer.Option(None, "--t3code/--no-t3code"),
    exclude_package: Optional[List[str]] = typer.Option(None, "--exclude", "--exclude-package"),
    no_impeccable: bool = typer.Option(False, "--no-impeccable", "--skip-impeccable"),
    no_ag_kit: bool = typer.Option(False, "--no-ag-kit", "--skip-ag-kit"),
    codex: bool = typer.Option(False, "--codex"),
    rules_dir: Optional[Path] = typer.Option(None, "--rules-dir", exists=True, file_okay=False, dir_okay=True),
    self_update: bool = typer.Option(False, "--self", help="Upgrade the global ag-init CLI package itself"),
    backend: Optional[str] = typer.Option(None, "--backend", "-b", help="Installer backend when using --self"),
    git: Optional[str] = typer.Option(None, "--git", help="Custom git repository URL when using --self"),
    force: bool = typer.Option(True, "--force", "-f"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview update plan without writing files"),
) -> None:
    """Update workspace packages, runtime adapters, and rules, or upgrade ag-init itself with --self."""
    if self_update:
        console.print("[bold cyan]Updating ag-init globally...[/bold cyan]")
        success, output, cmd = update_ag_init(
            source_path=path if path != Path(".") else None,
            git_url=git,
            backend=backend,
            dry_run=dry_run,
        )
        if not success:
            console.print(f"[bold red]Update failed:[/bold red] {output}")
            raise typer.Exit(code=EXIT_ERROR)
        console.print(f"  [green][+][/green] Command: [dim]{' '.join(cmd)}[/dim]")
        if output and not dry_run:
            console.print(output, markup=False)
        console.print("[bold green][+] ag-init updated successfully.[/bold green]")
        return

    _run_init_or_update(
        mode="update",
        path=path,
        language_in=language_in,
        language_out=language_out,
        badges=badges,
        runtime=runtime,
        codex=codex,
        profile=profile,
        git_policy=git_policy,
        workflow=workflow,
        codex_hooks=codex_hooks,
        codex_mcp=codex_mcp,
        t3code=t3code,
        rules_dir=rules_dir,
        include_rule=None,
        exclude_rule=None,
        skip_upstream=skip_upstream,
        exclude_package=exclude_package,
        no_impeccable=no_impeccable,
        no_ag_kit=no_ag_kit,
        strategy=strategy,
        git_init=False,
        dry_run=dry_run,
    )


# ---------------------------------------------------------------------------
# rules subcommands
# ---------------------------------------------------------------------------


@rules_app.command("list")
def list_rules(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    rules_dir: Optional[Path] = typer.Option(None, "--rules-dir"),
) -> None:
    """List all available rules and check if active in local AGENTS.md."""
    registry = RuleRegistry(project_dir=path, custom_rules_dir=rules_dir)
    rules = registry.list_rules()
    agents_md = (path / "AGENTS.md").resolve()
    active_in_project = set()
    if agents_md.exists():
        text = agents_md.read_text(encoding="utf-8")
        for r in rules:
            start_tag, _ = get_rule_delimiters(r.id)
            if start_tag in text:
                active_in_project.add(r.id)

    table = Table(title="Available Workspace Rules", border_style="cyan")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Name")
    table.add_column("Category", style="yellow")
    table.add_column("Source", style="dim")
    table.add_column("Default", justify="center")
    table.add_column("Active in AGENTS.md", justify="center")
    for r in rules:
        table.add_row(
            r.id,
            r.name,
            r.category,
            r.source,
            "[green]YES[/green]" if r.default else "[dim]-[/dim]",
            "[green]YES[/green]" if r.id in active_in_project else "[dim]NO[/dim]",
        )
    console.print(table)


@rules_app.command("add")
def add_rule(
    rule_id: str = typer.Argument(..., help="Rule ID to add to AGENTS.md"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    rules_dir: Optional[Path] = typer.Option(None, "--rules-dir"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Add a specific rule to AGENTS.md using persisted project configuration."""
    target_dir = path.resolve()
    registry = RuleRegistry(project_dir=target_dir, custom_rules_dir=rules_dir)
    rule = registry.get_rule(rule_id)
    if not rule:
        console.print(f"[bold red]Error:[/bold red] Rule '[yellow]{rule_id}[/yellow]' not found.")
        console.print("Run [cyan]ag-init rules list[/cyan] to inspect available rules.")
        raise typer.Exit(code=EXIT_ERROR)

    try:
        config, _ = resolve_effective_config(target_dir)
        res = merge_rules_into_agents_md(
            target_dir / "AGENTS.md",
            [rule],
            config=config,
            ag_kit_enabled="ag-kit" not in config.excluded_packages,
            impeccable_enabled="impeccable" not in config.excluded_packages,
            create_backup=True,
            dry_run=dry_run,
        )
    except (ConfigError, MarkerValidationError, PathSafetyError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if res.rules_added:
        console.print(f"[green][+] Added rule '{rule_id}' to {res.target_path}[/green]")
    elif res.rules_updated:
        console.print(f"[cyan][+] Updated rule '{rule_id}' in {res.target_path}[/cyan]")
    else:
        console.print(f"[dim][=] Rule '{rule_id}' is already up to date.[/dim]")


@rules_app.command("sync")
def sync_rules(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    rules_dir: Optional[Path] = typer.Option(None, "--rules-dir"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Re-sync installed tagged rules in AGENTS.md using persisted runtime, language, badges, and exclusions."""
    target_dir = path.resolve()
    agents_md = target_dir / "AGENTS.md"
    if not agents_md.exists():
        console.print(f"[bold red]Error:[/bold red] {agents_md} does not exist.")
        raise typer.Exit(code=EXIT_ERROR)

    try:
        config, _ = resolve_effective_config(target_dir)
    except (ConfigError, PathSafetyError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    registry = RuleRegistry(project_dir=target_dir, custom_rules_dir=rules_dir)
    text = agents_md.read_text(encoding="utf-8")
    installed_ids = re.findall(r"<!-- ag-init:rule:([a-zA-Z0-9_-]+):start -->", text)
    if not installed_ids:
        console.print("[yellow]No tagged ag-init rules found in AGENTS.md to sync.[/yellow]")
        return

    rules_to_sync = []
    missing_ids = []
    for rid in installed_ids:
        r = registry.get_rule(rid)
        if r:
            rules_to_sync.append(r)
        else:
            missing_ids.append(rid)

    try:
        res = merge_rules_into_agents_md(
            agents_md,
            rules_to_sync,
            config=config,
            ag_kit_enabled="ag-kit" not in config.excluded_packages,
            impeccable_enabled="impeccable" not in config.excluded_packages,
            create_backup=True,
            dry_run=dry_run,
        )
    except (MarkerValidationError, PathSafetyError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    synced_count = len(res.rules_updated) + len(res.rules_unchanged)
    console.print(f"[green][+] Synced {synced_count} rule(s) in {agents_md}[/green]")
    if missing_ids:
        console.print(f"[yellow][!] Could not find template for installed rules: {', '.join(missing_ids)}[/yellow]")


# ---------------------------------------------------------------------------
# backups subcommands
# ---------------------------------------------------------------------------


@backups_app.command("list")
def backups_list(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List ag-init backup snapshots and preserved external backups."""
    items = list_backups(path.resolve())
    if as_json:
        print(json.dumps([item.__dict__ for item in items], indent=2))
        return
    if not items:
        console.print("[dim]No backups found.[/dim]")
        return
    table = Table(title="Workspace Backups", border_style="cyan")
    table.add_column("ID", style="bold cyan")
    table.add_column("Source")
    table.add_column("Files", justify="right")
    table.add_column("Restorable", justify="center")
    table.add_column("Reason")
    for item in items:
        table.add_row(
            item.id,
            item.source,
            str(item.file_count),
            "[green]YES[/green]" if item.restorable else "[dim]NO[/dim]",
            item.reason,
        )
    console.print(table)


@backups_app.command("preview")
def backups_preview(
    backup_id: str = typer.Argument(..., help="Backup snapshot ID to preview"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Preview changes that restoring a backup snapshot would perform."""
    try:
        plan = build_restore_plan(path.resolve(), backup_id)
    except (BackupError, PathSafetyError) as exc:
        console.print(f"[bold red]Backup error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_ERROR)
    if as_json:
        print(json.dumps(plan.to_summary_dict(), indent=2))
        return
    _print_plan_summary(plan, title=f"Restore Preview: {backup_id}")


@backups_app.command("restore")
def backups_restore(
    backup_id: str = typer.Argument(..., help="Backup snapshot ID to restore"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Restore a backup snapshot after preserving the current state in a new snapshot."""
    try:
        report = restore_backup(path.resolve(), backup_id, dry_run=dry_run)
    except (BackupError, PathSafetyError) as exc:
        console.print(f"[bold red]Backup error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_ERROR)
    _print_plan_summary(report.plan, title=f"Restore: {backup_id}")
    if report.error:
        console.print(f"[bold red]Restore failed (rolled back={report.rolled_back}):[/bold red] {report.error}")
        raise typer.Exit(code=EXIT_ERROR)
    if dry_run:
        console.print("[dim]Dry run — no files restored.[/dim]")
    elif report.backup_id:
        console.print(f"[green][+] Restored {backup_id}. Current state preserved in {report.backup_id}.[/green]")
    else:
        console.print(f"[dim][=] Workspace already matches snapshot {backup_id}.[/dim]")


# ---------------------------------------------------------------------------
# packages subcommands
# ---------------------------------------------------------------------------


@packages_app.command("list")
def packages_list(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List built-in and project-local declarative registry packages."""
    target_dir = path.resolve()
    try:
        reg = PackageRegistry(project_dir=target_dir if target_dir.is_dir() else None)
    except RegistryError as exc:
        console.print(f"[bold red]Registry error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    pkgs = reg.list_packages(include_opt_in=True)
    if as_json:
        print(
            json.dumps(
                [
                    {
                        "id": p.id,
                        "name": p.name,
                        "version": p.version,
                        "source_type": p.source_type,
                        "source": p.source,
                        "runtimes": p.runtimes,
                        "opt_in": p.opt_in,
                        "origin": p.origin,
                        "dependencies": p.dependencies,
                        "prerequisites": p.prerequisites,
                        "description": p.description,
                    }
                    for p in pkgs
                ],
                indent=2,
            )
        )
        return

    table = Table(title="Declarative Package Registry", border_style="cyan")
    table.add_column("ID", style="bold cyan")
    table.add_column("Version")
    table.add_column("Source Type")
    table.add_column("Origin", style="dim")
    table.add_column("Opt-in", justify="center")
    table.add_column("Description")
    for p in pkgs:
        table.add_row(p.id, p.version, p.source_type, p.origin, "YES" if p.opt_in else "NO", p.description)
    console.print(table)


@packages_app.command("install")
def packages_install(
    package_ids: List[str] = typer.Argument(..., help="One or more package IDs from the registry"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    skip_upstream: bool = typer.Option(False, "--skip-upstream"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Install one or more packages with deterministic dependency resolution."""
    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
        res = execute_workspace_operation(
            target_dir,
            config,
            reason=f"packages-install:{','.join(package_ids)}",
            requested_packages=package_ids,
            force_install_packages=[normalize_package_id(p) for p in package_ids],
            skip_upstream=skip_upstream,
            dry_run=dry_run,
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, RegistryError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    _print_workspace_result(res, title="Package Install Plan", dry_run=dry_run)
    if res.exit_code != EXIT_OK:
        raise typer.Exit(code=res.exit_code)


@packages_app.command("update")
def packages_update(
    package_ids: Optional[List[str]] = typer.Argument(None, help="Optional package IDs (defaults to installed)"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    skip_upstream: bool = typer.Option(False, "--skip-upstream"),
    upgrade: bool = typer.Option(False, "--upgrade", help="Allow updating pinned package versions"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Update installed or specified packages via 3-way hash merge."""
    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
        res = execute_workspace_operation(
            target_dir,
            config,
            reason="packages-update",
            requested_packages=package_ids if package_ids else None,
            skip_upstream=skip_upstream,
            upgrade_packages=upgrade,
            dry_run=dry_run,
            only_installed_rules=(target_dir / "AGENTS.md").is_file(),
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, RegistryError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    _print_workspace_result(res, title="Package Update Plan", dry_run=dry_run)
    if res.exit_code != EXIT_OK:
        raise typer.Exit(code=res.exit_code)


@packages_app.command("remove")
def packages_remove(
    package_ids: List[str] = typer.Argument(..., help="One or more package IDs to remove safely"),
    path: Path = typer.Option(Path("."), "--path", "-p"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Safely remove unmodified files owned exclusively by the specified package(s)."""
    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
        report = remove_packages_from_workspace(target_dir, config, package_ids, dry_run=dry_run)
    except (ConfigError, PathSafetyError, RegistryError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    _print_plan_summary(report.plan, title="Package Removal Plan")
    if report.error:
        console.print(f"[bold red]Removal failed:[/bold red] {report.error}")
        raise typer.Exit(code=report.exit_code)
    if report.has_conflicts:
        retained = [e.rel_path for e in report.plan.entries if e.is_conflict]
        console.print(
            "[yellow][!] Package removal completed with conflicts; retained: "
            + ", ".join(retained)
            + "[/yellow]"
        )
        if dry_run:
            console.print("[dim]Dry run — no files removed.[/dim]")
        raise typer.Exit(code=report.exit_code)
    if dry_run:
        console.print("[dim]Dry run — no files removed.[/dim]")
    elif report.backup_id:
        console.print(f"[green][+] Removed package files cleanly. Backup: {report.backup_id}[/green]")


# ---------------------------------------------------------------------------
# review subcommands (shared T3 Code & native engine)
# ---------------------------------------------------------------------------


@review_app.callback(invoke_without_command=True)
def review_run(
    ctx: typer.Context,
    path: Path = typer.Option(Path("."), "--path", "-p", help="Target project directory", file_okay=False, dir_okay=True),
    task: str = typer.Option("implementation", "--task", help="Concise scope label for this review"),
    base: Optional[str] = typer.Option(None, "--base", help="Explicit Git base ref/commit (pinned to resolved SHA)"),
    tests_passed: Optional[bool] = typer.Option(None, "--tests-passed/--tests-failed", help="Record verified check outcome"),
    checks_cmd: Optional[List[str]] = typer.Option(None, "--checks-cmd", help="Command executed for verification (metadata only; never executed)"),
    acceptance: Optional[List[str]] = typer.Option(None, "--acceptance", help="Acceptance criterion (repeatable)"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Prepare or run an independent review using the configured mode/transport/fallback."""
    if ctx.invoked_subcommand is not None:
        return
    from ag_init.review import (
        ReviewError,
        derive_review_status,
        prepare_review_request,
        run_native_codex_review,
    )
    from ag_init.review_adapters.t3_cli import preflight_t3_review, run_t3_codex_review

    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
    except (ConfigError, PathSafetyError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if not config.review.enabled:
        out = {"action": "disabled", "status": "UNREVIEWED", "reason": "Reviews are disabled; run `ag-init review enable --mode t3code|native`."}
        if as_json:
            print(json.dumps(out, indent=2))
        else:
            console.print(f"[yellow]{out['reason']}[/yellow]")
        raise typer.Exit(code=EXIT_CONFLICT)

    t3_host_ro: Optional[bool] = None
    if config.review.mode == "t3code" and config.review.transport == "t3-cli":
        try:
            pre = preflight_t3_review(target_dir, config, base_ref=base)
        except ReviewError as exc:
            console.print(f"[bold red]Review error:[/bold red] {exc}")
            raise typer.Exit(code=EXIT_VALIDATION)
        if not pre["ok"]:
            if as_json:
                print(json.dumps({"action": "blocked", **pre}, indent=2))
            else:
                console.print(f"[bold]{pre['status']}[/bold]: {pre['reason']}")
            raise typer.Exit(code=EXIT_CONFLICT)
        caps = pre.get("capabilities") or {}
        if pre["route"] == "t3code" and caps.get("has_read_only"):
            t3_host_ro = True
        elif pre["route"] == "native-fallback":
            t3_host_ro = False

    will_dispatch = (
        config.review.mode == "native"
        or (config.review.mode == "t3code" and config.review.transport == "t3-cli")
        or (config.review.mode == "t3code" and config.review.read_only and config.review.fallback == "native")
    )

    try:
        prep = prepare_review_request(
            target_dir,
            config,
            task=task,
            base_ref=base,
            checks_passed=tests_passed,
            checks_commands=checks_cmd,
            acceptance_criteria=acceptance,
            host_read_only_enforced=t3_host_ro,
            allow_claim_prepared=True,
            claim_for_dispatch=will_dispatch,
        )
    except ReviewError as exc:
        console.print(f"[bold red]Review error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if prep["action"] == "prepared":
        route = prep["request"]["route"]
        if route in ("native", "native-fallback"):
            res = run_native_codex_review(target_dir, config, prep["request"], route_label=route)
            status_info = derive_review_status(target_dir, config, base_ref=base)
            out = {"action": "completed" if res.get("ok") else "failed", "result": res, "status_info": status_info}
            if as_json:
                print(json.dumps(out, indent=2))
            else:
                console.print(f"[bold]Review status:[/bold] {status_info['status']}")
                if status_info.get("blocker_summary"):
                    console.print(f"  {status_info['blocker_summary']}")
            raise typer.Exit(code=status_info["exit_code"])
        if route == "t3code" and config.review.transport == "t3-cli":
            res = run_t3_codex_review(target_dir, config, prep["request"])
            status_info = derive_review_status(target_dir, config, base_ref=base)
            out = {"action": "completed" if res.get("ok") else "failed", "result": res, "status_info": status_info}
            if as_json:
                print(json.dumps(out, indent=2))
            else:
                console.print(f"[bold]Review status:[/bold] {status_info['status']}")
                if res.get("reviewer_thread_id"):
                    console.print(f"  T3 thread: {res['reviewer_thread_id']}")
                if status_info.get("blocker_summary"):
                    console.print(f"  {status_info['blocker_summary']}")
                elif res.get("reason"):
                    console.print(f"  {res['reason']}")
            raise typer.Exit(code=status_info["exit_code"])

    if as_json:
        print(json.dumps(prep, indent=2))
    else:
        console.print(f"[bold]{prep['status']}[/bold]: {prep['reason']}")
    if prep["action"] == "skipped_unchanged":
        info = prep.get("status_info") or derive_review_status(target_dir, config, base_ref=base)
        raise typer.Exit(code=info["exit_code"])
    raise typer.Exit(code=EXIT_CONFLICT)


@review_app.command("enable")
def review_enable(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    mode: str = typer.Option("t3code", "--mode", help="Review mode: 't3code' or 'native'"),
    transport: Optional[str] = typer.Option(None, "--transport", help="T3 transport: 't3-cli' or 'legacy-delegate'"),
    provider_instance: Optional[str] = typer.Option(None, "--provider-instance", help="Configured T3 provider instance ID"),
    model: Optional[str] = typer.Option(None, "--model", help="Reviewer model slug"),
    effort: Optional[str] = typer.Option(None, "--effort", help="Reasoning effort level"),
    fallback: Optional[str] = typer.Option(None, "--fallback", help="Fallback policy: 'disabled' or 'native'"),
    max_fix_rounds: Optional[int] = typer.Option(None, "--max-fix-rounds", help="Maximum fix-and-review rounds (default: 3)"),
    read_only: Optional[bool] = typer.Option(None, "--read-only/--allow-writable", help="Require enforced read-only review"),
    timeout_seconds: Optional[int] = typer.Option(None, "--timeout-seconds", help="Bounded reviewer timeout in seconds (10-3600)"),
    skip_upstream: bool = typer.Option(True, "--skip-upstream/--no-skip-upstream"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Enable opt-in independent code reviews in `t3code` or `native` mode."""
    target_dir = path.resolve()
    effective_transport = transport
    if effective_transport is None and provider_instance and mode.strip().lower() == "t3code":
        effective_transport = "t3-cli"
    try:
        config, _ = resolve_effective_config(
            target_dir,
            review_enabled=True,
            review_mode=mode,
            review_transport=effective_transport,
            review_t3_provider_instance=provider_instance,
            review_model=model,
            review_reasoning_effort=effort,
            review_fallback=fallback,
            review_max_fix_rounds=max_fix_rounds,
            review_read_only=read_only,
            review_timeout_seconds=timeout_seconds,
        )
        res = execute_workspace_operation(
            target_dir,
            config,
            reason=f"review-enable:{config.review.mode}",
            skip_upstream=skip_upstream,
            dry_run=dry_run,
            only_installed_rules=(target_dir / "AGENTS.md").is_file(),
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, RegistryError, ValueError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)
    _print_workspace_result(res, title=f"Enable Review ({config.review.mode})", dry_run=dry_run)
    if res.exit_code != EXIT_OK:
        raise typer.Exit(code=res.exit_code)


@review_app.command("disable")
def review_disable(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    skip_upstream: bool = typer.Option(True, "--skip-upstream/--no-skip-upstream"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Disable automatic reviews while preserving instructions, skills, and unrelated T3 actions."""
    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir, review_enabled=False)
        res = execute_workspace_operation(
            target_dir,
            config,
            reason="review-disable",
            skip_upstream=skip_upstream,
            dry_run=dry_run,
            only_installed_rules=(target_dir / "AGENTS.md").is_file(),
        )
    except (ConfigError, MarkerValidationError, PathSafetyError, RegistryError, ValueError) as exc:
        console.print(f"[bold red]Validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)
    _print_workspace_result(res, title="Disable Review", dry_run=dry_run)
    if res.exit_code != EXIT_OK:
        raise typer.Exit(code=res.exit_code)


@review_app.command("prepare")
def review_prepare(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    task: str = typer.Option("implementation", "--task"),
    base: Optional[str] = typer.Option(None, "--base"),
    tests_passed: Optional[bool] = typer.Option(None, "--tests-passed/--tests-failed"),
    checks_cmd: Optional[List[str]] = typer.Option(None, "--checks-cmd"),
    acceptance: Optional[List[str]] = typer.Option(None, "--acceptance"),
    force: bool = typer.Option(False, "--force"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Prepare a bound review request JSON inside `.ag-review/<review-id>/request.json`."""
    from ag_init.review import ReviewError, prepare_review_request

    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
        out = prepare_review_request(
            target_dir,
            config,
            task=task,
            base_ref=base,
            checks_passed=tests_passed,
            checks_commands=checks_cmd,
            acceptance_criteria=acceptance,
            force=force,
        )
    except (ConfigError, PathSafetyError, ReviewError) as exc:
        console.print(f"[bold red]Review error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)
    if as_json:
        print(json.dumps(out, indent=2))
    else:
        console.print(f"[bold]{out['status']}[/bold]: {out['reason']}")
    if out["action"] in ("blocked", "disabled"):
        raise typer.Exit(code=EXIT_CONFLICT)


@review_app.command("record")
def review_record(
    result_file: Path = typer.Argument(..., help="Path to reviewer JSON output file", exists=True, dir_okay=False),
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    tests_passed: Optional[bool] = typer.Option(None, "--tests-passed/--tests-failed"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Validate and record a reviewer JSON payload against the pending review request."""
    from ag_init.review import ReviewError, record_review_result

    target_dir = path.resolve()
    try:
        raw = json.loads(result_file.read_text(encoding="utf-8"))
        config, _ = resolve_effective_config(target_dir)
        record = record_review_result(
            target_dir,
            config,
            raw,
            checks_passed=tests_passed,
            trusted_adapter=False,
        )
    except (json.JSONDecodeError, OSError, ConfigError, PathSafetyError, ReviewError) as exc:
        console.print(f"[bold red]Review validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if as_json:
        print(json.dumps(record, indent=2))
    else:
        console.print(f"[bold]{record['derived_status']}[/bold] ({record['review_id']})")
        for b in record.get("blockers") or []:
            console.print(f"  - {b}")
    if record["derived_status"] != "APPROVED":
        raise typer.Exit(code=EXIT_CONFLICT)


@review_app.command("status")
def review_status(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    base: Optional[str] = typer.Option(None, "--base"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show derived review status; exits 0 ONLY for a fresh verified APPROVED review."""
    from ag_init.review import derive_review_status

    info = derive_review_status(path.resolve(), base_ref=base)
    if as_json:
        print(json.dumps(info, indent=2))
    else:
        table = Table(title="Review Status", border_style="cyan")
        table.add_column("Field", style="bold")
        table.add_column("Value")
        table.add_row("Status", info["status"])
        table.add_row("Enabled / Mode", f"{info['enabled']} / {info['mode']}")
        table.add_row("Route", str(info.get("route") or "-"))
        table.add_row("Model (req / obs)", f"{info.get('model_requested')} / {info.get('model_observed') or '-'}")
        table.add_row("Fresh", "YES" if info["fresh"] else "NO")
        table.add_row("Remaining attempts", str(info["remaining_attempts"]))
        if info.get("blocker_summary"):
            table.add_row("Blockers", info["blocker_summary"])
        console.print(table)
    if info["exit_code"] != EXIT_OK:
        raise typer.Exit(code=info["exit_code"])


@review_app.command("history")
def review_history(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show recorded review history for this worktree."""
    from ag_init.review import get_review_history

    items = get_review_history(path.resolve())
    if as_json:
        print(json.dumps(items, indent=2))
        return
    if not items:
        console.print("[dim]No review history recorded.[/dim]")
        return
    table = Table(title="Review History", border_style="cyan")
    table.add_column("Review ID", style="bold cyan")
    table.add_column("Round", justify="right")
    table.add_column("Status")
    table.add_column("Mode / Route")
    table.add_column("Model")
    table.add_column("Evidence")
    for item in items:
        table.add_row(
            str(item.get("review_id", "")),
            str(item.get("round_number", "-")),
            str(item.get("status", "")),
            f"{item.get('mode') or '-'} / {item.get('route') or '-'}",
            str(item.get("model_observed") or item.get("model_requested") or "-"),
            str(item.get("evidence_dir") or "-"),
        )
    console.print(table)


@review_app.command("cancel")
def review_cancel(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    reason: str = typer.Option("Cancelled by user", "--reason"),
    confirm_remote_stopped: bool = typer.Option(
        False,
        "--confirm-remote-stopped",
        help="Explicitly confirm an external T3 thread has stopped so a new review may dispatch",
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Cancel an active pending review request cleanly."""
    from ag_init.review import ReviewError, cancel_pending_review

    try:
        out = cancel_pending_review(
            path.resolve(),
            reason=reason,
            confirm_remote_stopped=confirm_remote_stopped,
        )
    except ReviewError as exc:
        console.print(f"[bold red]Review error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)
    if as_json:
        print(json.dumps(out, indent=2))
    else:
        console.print(out["reason"])
        if out.get("warning"):
            console.print(f"[yellow][!] {out['warning']}[/yellow]")


@review_app.command("reconcile")
def review_reconcile(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    base: Optional[str] = typer.Option(None, "--base"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect and reconcile a pending external T3 Code review thread without starting a new review."""
    from ag_init.review import ReviewError, derive_review_status
    from ag_init.review_adapters.t3_cli import reconcile_t3_review

    target_dir = path.resolve()
    try:
        config, _ = resolve_effective_config(target_dir)
        out = reconcile_t3_review(target_dir, config)
    except (ConfigError, PathSafetyError, ReviewError) as exc:
        console.print(f"[bold red]Review error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    status_info = derive_review_status(target_dir, config, base_ref=base)
    payload = {**out, "status_info": status_info}
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        console.print(f"[bold]{status_info['status']}[/bold]: {out.get('reason') or status_info.get('blocker_summary') or ''}")
    if status_info["exit_code"] != EXIT_OK:
        raise typer.Exit(code=status_info["exit_code"])


@review_app.command("ci")
def review_ci(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    base: Optional[str] = typer.Option(None, "--base"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Optional enforceable CI gate (exits 0 only on fresh verified APPROVED status)."""
    from ag_init.review import derive_review_status

    info = derive_review_status(path.resolve(), base_ref=base)
    if as_json:
        print(json.dumps(info, indent=2))
    elif info["exit_code"] == EXIT_OK:
        console.print(f"[green][+] Review gate passed ({info['review_id']}).[/green]")
    else:
        console.print(f"[red][x] Review gate failed ({info['status']}): {info['blocker_summary']}[/red]")
    if info["exit_code"] != EXIT_OK:
        raise typer.Exit(code=info["exit_code"])


@review_app.command("hook")
def review_hook_cmd() -> None:
    """Internal Antigravity workspace Stop hook entrypoint (reads stdin JSON)."""
    from ag_init.review_hook import main as hook_main

    raise typer.Exit(code=hook_main())


# ---------------------------------------------------------------------------
# compatibility subcommands (offline check, sync, verify)
# ---------------------------------------------------------------------------


@compatibility_app.command("check")
def compatibility_check(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Read-only offline compatibility check comparing checkout against configured runtimes."""
    from ag_init.compatibility import check_compatibility

    data = check_compatibility(path.resolve())
    if as_json:
        print(json.dumps(data, indent=2))
    elif not data["findings"]:
        console.print("[bold green][+] Compatibility check passed (live_status: not_run).[/bold green]")
    else:
        table = Table(title="Compatibility Check", border_style="cyan")
        table.add_column("Severity", style="bold")
        table.add_column("Runtime")
        table.add_column("Code")
        table.add_column("Path", style="dim")
        table.add_column("Observed")
        table.add_column("Remedy")
        for f in data["findings"]:
            table.add_row(f["severity"].upper(), f["runtime"], f["code"], f["path"], f["observed"], f["remedy"])
        console.print(table)
    if data["exit_code"] != EXIT_OK:
        raise typer.Exit(code=data["exit_code"])


@compatibility_app.command("sync")
def compatibility_sync(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Repair compatibility projections via ChangePlan (no package upgrade, no review dispatch)."""
    from ag_init.compatibility import sync_compatibility

    res, err, code = sync_compatibility(path.resolve(), dry_run=dry_run)
    if err or res is None:
        if as_json:
            print(json.dumps({"error": err, "exit_code": code}, indent=2))
        else:
            console.print(f"[bold red]Compatibility sync error:[/bold red] {err}")
        raise typer.Exit(code=code)
    if as_json:
        out = res.report.plan.to_summary_dict()
        out["dry_run"] = dry_run
        out["exit_code"] = code
        out["backup_id"] = res.report.backup_id
        print(json.dumps(out, indent=2))
    else:
        _print_workspace_result(res, title="Compatibility Sync Plan", dry_run=dry_run)
    if code != EXIT_OK:
        raise typer.Exit(code=code)


@compatibility_app.command("verify")
def compatibility_verify(
    path: Path = typer.Option(Path("."), "--path", "-p", file_okay=False, dir_okay=True),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Independently parse installed compatibility files and check hook/workflow wiring."""
    from ag_init.compatibility import verify_compatibility

    data = verify_compatibility(path.resolve())
    if as_json:
        print(json.dumps(data, indent=2))
    elif not data["findings"]:
        console.print("[bold green][+] Compatibility verify passed (live_status: not_run).[/bold green]")
    else:
        for f in data["findings"]:
            console.print(f"[{f['severity'].upper()}] {f['code']} ({f['path']}): {f['observed']} -> {f['remedy']}")
    if data["exit_code"] != EXIT_OK:
        raise typer.Exit(code=data["exit_code"])


# ---------------------------------------------------------------------------
# status, doctor, migrate, measure, handoff
# ---------------------------------------------------------------------------


@app.command("status")
def status_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Show read-only workspace status: runtimes, profile, packages, drift, and backups."""
    data = collect_status(path.resolve())
    if as_json:
        print(json.dumps(data, indent=2))
        return

    table = Table(title="Workspace Status", border_style="cyan")
    table.add_column("Property", style="bold")
    table.add_column("Value")
    table.add_row("Directory", data["project_dir"])
    table.add_row("Config present", "YES" if data["config_present"] else "NO")
    table.add_row("Runtimes", ", ".join(data["runtimes"]) or "none")
    table.add_row("Profile", data["profile"])
    table.add_row("Packages", str(len(data["packages"])))
    table.add_row("Local drift", f"{len(data['drift']['modified'])} modified, {len(data['drift']['deleted'])} deleted")
    table.add_row(
        "Backups",
        f"{data['backups']['count']} total ({data['backups']['restorable_count']} restorable, latest: {data['backups']['latest_id'] or 'none'})",
    )
    console.print(table)
    if data["packages"]:
        pt = Table(title="Installed Packages", border_style="dim")
        pt.add_column("ID", style="cyan")
        pt.add_column("Version")
        pt.add_column("Source")
        pt.add_column("Skills", justify="right")
        for p in data["packages"]:
            pt.add_row(p["id"], p["version"], p["source"], str(p["skills_count"]))
        console.print(pt)


@app.command("doctor")
def doctor_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Run read-only health diagnostics with actionable fixes and documented exit codes."""
    data = run_doctor(path.resolve())
    if as_json:
        print(json.dumps(data, indent=2))
        if data["exit_code"] != EXIT_OK:
            raise typer.Exit(code=data["exit_code"])
        return

    if not data["findings"]:
        console.print("[bold green][+] Doctor passed — no issues found.[/bold green]")
        return

    table = Table(title="Workspace Doctor Report", border_style="cyan")
    table.add_column("Severity", style="bold")
    table.add_column("Code")
    table.add_column("Path", style="dim")
    table.add_column("Message")
    table.add_column("Suggested Fix")
    color_map = {"error": "red", "warning": "yellow", "info": "dim"}
    for f in data["findings"]:
        c = color_map.get(f["severity"], "white")
        table.add_row(f"[{c}]{f['severity'].upper()}[/{c}]", f["code"], f["path"] or "-", f["message"], f["fix"])
    console.print(table)
    if data["exit_code"] != EXIT_OK:
        raise typer.Exit(code=data["exit_code"])


@app.command("migrate")
def migrate_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Migrate legacy .codex/skills/, mixed-fork duplicates, and legacy markers safely."""
    target_dir = path.resolve()
    try:
        if dry_run:
            plan = build_migration_plan(target_dir)
            if as_json:
                print(json.dumps(plan.to_summary_dict(), indent=2))
                if plan.has_conflicts():
                    raise typer.Exit(code=EXIT_CONFLICT)
                return
            _print_plan_summary(plan, title="Migration Plan (DRY RUN)")
            if plan.has_conflicts():
                raise typer.Exit(code=EXIT_CONFLICT)
            return

        report = run_migration(target_dir, dry_run=False)
    except (ConfigError, MarkerValidationError, PathSafetyError) as exc:
        console.print(f"[bold red]Migration validation error:[/bold red] {exc}")
        raise typer.Exit(code=EXIT_VALIDATION)

    if as_json:
        out = report.plan.to_summary_dict()
        out["backup_id"] = report.backup_id
        out["exit_code"] = report.exit_code
        print(json.dumps(out, indent=2))
    else:
        _print_plan_summary(report.plan, title="Migration Summary")
        if report.backup_id:
            console.print(f"  [dim][+] Backup snapshot created:[/dim] {report.backup_id}")
    if report.exit_code != EXIT_OK:
        raise typer.Exit(code=report.exit_code)


@app.command("measure")
def measure_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Report instruction bytes, discovered/unique/duplicate skill counts, and labeled token estimates."""
    data = measure_context(path.resolve())
    if as_json:
        print(json.dumps(data, indent=2))
        return

    table = Table(title="Context Measurement", border_style="cyan")
    table.add_column("Metric", style="bold")
    table.add_column("Value")
    table.add_row("Profile / Runtimes", f"{data['profile']} / {', '.join(data['runtimes']) or 'none'}")
    table.add_row("AGENTS.md bytes", str(data["always_loaded"]["AGENTS.md_bytes"]))
    table.add_row("GEMINI.md bytes", str(data["always_loaded"]["GEMINI.md_bytes"]))
    table.add_row("Total always-loaded bytes", str(data["always_loaded"]["total_bytes"]))
    table.add_row(
        "Estimated tokens (estimate only)",
        f"~{data['always_loaded']['estimated_tokens']} ({data['always_loaded']['estimate_method']})",
    )
    table.add_row("Discovered skill entries", str(data["skills"]["discovered_entries"]))
    table.add_row("Unique skill names", str(data["skills"]["unique_names"]))
    table.add_row("Duplicate skill names", str(data["skills"]["duplicate_count"]))
    table.add_row("Codex agent TOMLs", f"{data['codex_agents']['count']} ({data['codex_agents']['total_bytes']} bytes)")
    console.print(table)


@app.command("handoff")
def handoff_cmd(
    path: Path = typer.Option(Path("."), "--path", "-p"),
    objective: str = typer.Option("", "--objective", help="Current session objective"),
    decision: Optional[List[str]] = typer.Option(None, "--decision", help="Key decision (repeatable)"),
    risk: Optional[List[str]] = typer.Option(None, "--risk", help="Unresolved risk (repeatable)"),
    next_step: str = typer.Option("", "--next", help="Concrete next step"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Write handoff markdown to file (relative to project)"),
) -> None:
    """Generate a concise Markdown session handoff document."""
    target_dir = path.resolve()
    md = generate_handoff(
        target_dir,
        objective=objective,
        decisions=decision,
        risks=risk,
        next_step=next_step,
    )
    if output is not None:
        from ag_init.fs_ops import atomic_write_text, resolve_safe_path

        rel = output.as_posix() if not output.is_absolute() else output.relative_to(target_dir).as_posix()
        dest = resolve_safe_path(target_dir, rel)
        atomic_write_text(dest, md)
        console.print(f"[green][+] Wrote session handoff to {dest}[/green]")
    else:
        print(md)


# ---------------------------------------------------------------------------
# install / uninstall (global CLI lifecycle — preserved)
# ---------------------------------------------------------------------------


@app.command("install")
def install_cmd(
    path: Optional[Path] = typer.Option(None, "--path", "-p", exists=True, file_okay=False, dir_okay=True),
    git: Optional[str] = typer.Option(None, "--git", "-g"),
    backend: Optional[str] = typer.Option(None, "--backend", "-b"),
    editable: bool = typer.Option(False, "--editable", "-e"),
    upgrade: bool = typer.Option(True, "--upgrade/--no-upgrade", "-U"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Install ag-init globally on your system using uv tool, pipx, or pip."""
    dry_badge = " [bold red](DRY RUN)[/bold red]" if dry_run else ""
    console.print(Panel(f"[bold cyan]ag-init Package Installer[/bold cyan] [dim]v{__version__}[/dim]{dry_badge}", border_style="cyan"))
    result = install_ag_init(
        source_path=path, git_url=git, backend=backend, editable=editable, upgrade=upgrade, dry_run=dry_run
    )
    if not result.success:
        console.print(f"[bold red]Installation failed:[/bold red] {result.output}")
        raise typer.Exit(code=EXIT_ERROR)
    console.print(f"  [green][+][/green] Backend: [bold cyan]{result.backend_used}[/bold cyan]")
    console.print(f"  [green][+][/green] Command: [dim]{' '.join(result.command_executed)}[/dim]")
    if result.output and not dry_run:
        console.print(Panel(result.output, title="Output", border_style="dim"))
    if result.is_on_path:
        console.print("\n[bold green][+] ag-init is installed and ready on your PATH![/bold green]\n")
    elif result.path_guidance:
        console.print(f"\n[bold yellow][!] PATH Notice:[/bold yellow]\n[yellow]{result.path_guidance}[/yellow]\n")


@app.command("uninstall")
def uninstall_cmd(
    backend: Optional[str] = typer.Option(None, "--backend", "-b"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Uninstall ag-init from your system."""
    console.print("[bold cyan]Uninstalling ag-init...[/bold cyan]")
    success, output, cmd = uninstall_ag_init(backend=backend, dry_run=dry_run)
    if not success:
        sys.excepthook = sys.__excepthook__
        print(f"[-] Uninstallation failed: {output}", file=sys.stderr)
        sys.exit(1)
    if dry_run:
        console.print(f"  [green][+][/green] Command: [dim]{' '.join(cmd)}[/dim]")
        if output:
            console.print(output, markup=False)
        console.print("[bold green][+] ag-init uninstalled successfully.[/bold green]")
    else:
        print(f"  [+] Command: {' '.join(cmd)}")
        if output:
            print(output)
        print("[+] ag-init uninstalled successfully.")
        sys.excepthook = sys.__excepthook__
        sys.exit(0)
