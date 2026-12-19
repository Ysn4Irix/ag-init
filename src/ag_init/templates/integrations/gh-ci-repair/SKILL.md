---
name: gh-ci-repair
description: Diagnose and fix failing GitHub Actions CI checks using local logs and targeted verification.
---

# GitHub CI Repair

Use this skill on demand when a pull request or push to `main` fails CI checks.

## Steps
1. Inspect failing job logs (`gh run view <run-id> --log-failed` if `gh` is available, or ask for the pasted log excerpt).
2. Reproduce the exact failing command locally using the project's profile commands.
3. Identify the root cause in the smallest affected surface; do not skip, weaken, or disable tests/checks to make CI green.
4. Implement the minimal fix and add a regression test when behavior changes.
5. Re-run the exact CI command set locally (lint, typecheck, tests, build as applicable).
6. Report the root cause, fix, verification output, and push command (do not push without explicit user authorization).
