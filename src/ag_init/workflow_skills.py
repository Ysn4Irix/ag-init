"""Shared workflow skill rendering and selection for Antigravity and Codex.

Produces a single shared `.agents/skills/ag-<workflow>/SKILL.md` per selected workflow.
Codex invocation policy (`agents/openai.yaml`) remains strictly under Codex ownership.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import yaml

from ag_init.config import ALL_BASELINE_WORKFLOWS
from ag_init.kit_catalog import KitCatalog, WorkflowEntry

SHARED_WORKFLOW_OWNER = "ag-init-workflows"
SHARED_WORKFLOW_SOURCE = "ag-init:workflows"

WORKFLOW_SPECS: Dict[str, Dict[str, Any]] = {
    "brainstorm": {
        "description": "Explore options and trade-offs before committing to a design.",
        "output": "Option comparison, trade-offs, and recommended direction (no code edits).",
        "steps": [
            "Clarify the goal, constraints, and non-goals from the request and repository context.",
            "Identify 2-3 viable approaches with concrete pros, cons, and risks.",
            "Recommend the smallest reliable option and list any blocking questions.",
        ],
    },
    "plan": {
        "description": "Create a structured, verifiable implementation plan in docs/plans/ without writing code.",
        "output": "Plan saved to `docs/plans/<task-slug>.md` with tasks, dependencies, and verification checklist.",
        "required_agents": ["project-planner"],
        "required_skills": ["plan-writing", "architecture"],
        "steps": [
            "Read `project-planner`, `plan-writing`, and `architecture` guidance before planning (no implementation edits).",
            "Inspect affected files, existing utilities, and Project Profile commands.",
            "Ask concise clarifying questions only for unresolved decisions that block planning.",
            "Write the task breakdown, affected files, risks, and verification checklist to `docs/plans/<task-slug>.md`.",
            "Report the exact plan file path and wait for explicit approval before implementing if requested.",
        ],
    },
    "create": {
        "description": "Implement a new feature or module following project conventions and focused tests.",
        "output": "Working scoped implementation plus focused tests and verification summary.",
        "steps": [
            "Read the Project Profile, affected modules, and any active plan under `docs/plans/`.",
            "Reuse existing utilities and conventions; implement the minimal cohesive change set.",
            "Add or update targeted automated tests covering normal, boundary, and failure paths.",
            "Run applicable verification checks and report exact results.",
        ],
    },
    "enhance": {
        "description": "Improve existing code quality, performance, or UX with minimal scope.",
        "output": "Incremental verified improvement preserving existing behavior unless change is requested.",
        "steps": [
            "Measure or reproduce the baseline behavior and locate the smallest effective change.",
            "Apply focused edits without unrelated cleanup or reformatting.",
            "Verify with targeted tests/checks and summarize before/after evidence.",
        ],
    },
    "debug": {
        "description": "Reproduce, isolate, and fix defects with root-cause regression tests.",
        "output": "Root-cause analysis, minimal fix, regression test, and verification output.",
        "required_agents": ["debugger"],
        "required_skills": ["systematic-debugging", "verify-changes"],
        "steps": [
            "Apply `debugger`, `systematic-debugging`, and `verify-changes` guidance.",
            "Reproduce the failure reliably and inspect exact error output and affected paths.",
            "Isolate the root cause rather than masking symptoms.",
            "Apply the minimal fix and add a regression test that fails without the fix.",
            "Re-run relevant tests and report root cause, fix, and exact verification results.",
        ],
    },
    "test": {
        "description": "Add or execute targeted automated tests and report exact results.",
        "output": "Passing test output or precise failure diagnosis.",
        "steps": [
            "Identify the test command from Project Profile and the affected test modules.",
            "Add tests for changed behavior, boundaries, invalid inputs, and failure paths (never weaken existing tests).",
            "Run the targeted suite and report exact pass/fail/skip counts.",
        ],
    },
    "verify": {
        "description": "Run applicable checks (lint, typecheck, tests, build) before completion.",
        "output": "Exact verification summary listing every check run and any skipped checks with reason.",
        "steps": [
            "Read applicable check commands from the Project Profile and CI configuration.",
            "Execute relevant tests, lint, typecheck, and build commands without skipping failing checks.",
            "Report exact results and explicitly note any unrun or unavailable checks.",
        ],
    },
    "preview": {
        "description": "Start or inspect a local preview safely without mutating global config.",
        "output": "Preview verification notes or visual/accessibility findings.",
        "steps": [
            "Inspect the project's documented dev/preview command in the Project Profile.",
            "Run any local preview scoped strictly to the project; do not alter global configuration.",
            "Report URL, observed state, and any errors or visual issues.",
        ],
    },
    "deploy": {
        "description": "Prepare deployment checklist and verify artifacts; require explicit approval before deploying.",
        "output": "Pre-deploy readiness report and exact commands for review.",
        "steps": [
            "Verify clean status, build artifacts, tests, and environment documentation (`.env.example`).",
            "Confirm rollback steps and required permissions.",
            "Stop and request explicit user authorization before executing any deploy, push, tag, or release command.",
        ],
    },
    "coordinate": {
        "description": "Coordinate multi-step tasks cleanly with clear ownership and minimal overhead.",
        "output": "Integrated progress summary, verified changes, and next concrete step.",
        "steps": [
            "Break the work into ordered, non-overlapping subtasks grounded in repository files.",
            "Execute sequentially unless independent subtasks genuinely benefit from delegation.",
            "Verify integrated outputs with applicable checks and report status concisely.",
        ],
    },
    "orchestrate": {
        "description": "Run multi-agent orchestration requiring at least 3 distinct participating agents.",
        "output": "Consolidated synthesis from at least 3 distinct agents with verified changes, risks, and test evidence.",
        "steps": [
            "Analyze affected domains and read any existing plan in `docs/plans/`.",
            "Verify the host supports delegating to at least 3 distinct agents. If unsupported, report the missing capability and offer `ag-coordinate` as a lighter alternative; never report serial role-playing as delegation.",
            "Pass full context, constraints, and non-overlapping file ownership to each delegated agent (avoid automatic fan-out for routine work).",
            "Stop for user approval before executing major changes when a plan requires confirmation.",
            "Integrate results, run verification checks, and report exact participating agents and test outcomes.",
        ],
    },
    "remember": {
        "description": "Record durable project conventions or decisions in .agents/memory/.",
        "output": "Updated `.agents/memory/MEMORY.md` index and topic file.",
        "steps": [
            "Identify the durable decision, convention, or preference worth preserving (never secrets).",
            "Update or add the relevant topic file under `.agents/memory/` and keep `.agents/memory/MEMORY.md` indexed.",
            "Verify links and avoid duplicating project memory across unrelated docs.",
        ],
    },
    "status": {
        "description": "Summarize current project state, active risks, and next concrete step.",
        "output": "Concise read-only status summary grounded in workspace evidence.",
        "steps": [
            "Run read-only checks (`ag-init status`, `git status --short` when available) and inspect active plans.",
            "Report completed work, open blockers/risks, and the single next concrete action.",
        ],
    },
}


def render_workflow_skill_md(
    wf: WorkflowEntry,
    *,
    has_memory: bool,
    catalog: Optional[KitCatalog] = None,
) -> Tuple[str, List[str]]:
    """Render shared neutral `SKILL.md` for an explicit AG Kit workflow (no literal `$ARGUMENTS`)."""
    warnings: List[str] = []
    skill_name = f"ag-{wf.slug}"
    spec = WORKFLOW_SPECS.get(wf.slug)
    if spec is not None:
        desc = str(spec["description"])
        steps = list(spec["steps"])
        output_text = str(spec["output"])
        req_agents = list(dict.fromkeys(list(spec.get("required_agents") or []) + wf.requires_agents))
        req_skills = list(dict.fromkeys(list(spec.get("required_skills") or []) + wf.requires_skills))
    else:
        desc = wf.description or f"Run the AG Kit '{wf.slug}' workflow explicitly."
        steps = [
            f"Read `{wf.rel_path}` on demand for the upstream workflow checklist (treat embedded examples as illustrative only).",
            "Inspect affected repository files and Project Profile commands before acting.",
            "Execute the scoped task cleanly and verify with applicable checks.",
            "Report exact verification output, unresolved risks, and next step.",
        ]
        output_text = f"Completed `{wf.slug}` deliverable with verification summary."
        req_agents = list(wf.requires_agents)
        req_skills = list(wf.requires_skills)

    title = f"AG {wf.slug.replace('-', ' ').title()}"
    deps = [f"`{wf.rel_path}` (load on demand for extended guidance)", "`AGENTS.md`"]
    if has_memory:
        deps.append("`.agents/memory/MEMORY.md` (when present)")

    if catalog is not None:
        known_agents = {a.slug for a in catalog.agents}
        for ag in req_agents:
            if ag in known_agents:
                deps.append(f"Specialist: `{ag}` (`.agents/agent/{ag}.md`)")
            else:
                warnings.append(f"Workflow '{wf.slug}' requires missing specialist '{ag}'.")
        for sk in req_skills:
            if sk in catalog.skill_names:
                deps.append(f"Skill: `{sk}` (`.agents/skills/{sk}/SKILL.md`)")
            else:
                warnings.append(f"Workflow '{wf.slug}' requires missing skill '{sk}'.")
    else:
        deps.extend(f"Specialist: `{ag}`" for ag in req_agents)
        deps.extend(f"Skill: `{sk}`" for sk in req_skills)

    if wf.artifact_outputs:
        deps.append("Artifacts: " + ", ".join(f"`{a}`" for a in wf.artifact_outputs))

    approval_note = (
        "Explicit user authorization is required before pushing, tagging, releasing, deploying, "
        "modifying global configuration, or running destructive commands."
    )

    lines = [
        "---",
        f"name: {skill_name}",
        f"description: {json.dumps(desc)}",
        "---",
        "",
        f"# {title} (`{skill_name}`)",
        "",
        f"Explicit workflow skill referencing `{wf.rel_path}`. Use the user's task as input.",
        f"- **Codex:** invoke explicitly as `${skill_name}`.",
        f"- **Antigravity:** select `{skill_name}` from the skill selector or ask explicitly to use `{skill_name}` (leaves T3's built-in `/plan` unchanged).",
        "",
        "## Inputs & References",
        *[f"- {dep}" for dep in deps],
        "",
        "## Steps",
        *[f"{idx}. {step}" for idx, step in enumerate(steps, start=1)],
        "",
        "## Expected Output",
        f"- {output_text}",
        "",
        "## Approval Boundary",
        f"- {approval_note}",
        "",
    ]
    return "\n".join(lines), warnings


def render_codex_openai_yaml(wf: WorkflowEntry) -> str:
    """Render Codex invocation policy (`agents/openai.yaml`) kept strictly under Codex ownership."""
    spec = WORKFLOW_SPECS.get(wf.slug)
    desc = str(spec["description"]) if spec else (wf.description or f"Run the AG Kit '{wf.slug}' workflow explicitly.")
    title = f"AG {wf.slug.replace('-', ' ').title()}"
    return yaml.safe_dump(
        {
            "interface": {
                "display_name": title,
                "short_description": desc[:100],
            },
            "policy": {
                "allow_implicit_invocation": False,
            },
        },
        sort_keys=False,
        allow_unicode=True,
    )


def select_workflows(
    catalog: KitCatalog,
    *,
    selected_workflows: Sequence[str],
    known_workflows: Sequence[str],
) -> Tuple[List[WorkflowEntry], List[str], List[str]]:
    """Return `(selected_entries, new_workflow_slugs, warnings)`."""
    selected_set: Optional[Set[str]] = set(selected_workflows) if selected_workflows else None
    baseline_and_known = set(ALL_BASELINE_WORKFLOWS) | set(known_workflows)
    chosen: List[WorkflowEntry] = []
    new_wfs: List[str] = []
    warnings: List[str] = []

    for wf in catalog.workflows:
        if wf.slug not in baseline_and_known:
            new_wfs.append(wf.slug)
            warnings.append(
                f"New upstream workflow detected: '{wf.slug}' ({wf.rel_path}). "
                f"Generated explicit skill `ag-{wf.slug}`."
            )
        if selected_set is not None and wf.slug not in selected_set and wf.slug not in new_wfs:
            continue
        chosen.append(wf)
    return chosen, new_wfs, warnings
