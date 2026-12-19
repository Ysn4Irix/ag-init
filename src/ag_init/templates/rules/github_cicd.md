---
id: github-cicd
name: GitHub CI/CD & Releases
category: devops
default: true
description: Standard git conventions, Conventional Commits, SemVer, and remote authorization rules
---
## Git & Releases

- **Commits:** Use Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`, `ci:`). Keep each commit focused and verified.
- **Branch policy:** {git_policy_directive}
- **CI/CD:** Run relevant checks on PRs and pushes to `main`; use least-privilege `permissions:`; never commit secrets or bypass failing checks.
- **Versioning (SemVer):** Change versions and `CHANGELOG.md` only when preparing a release.
- **Remote authorization:** Local commits need no approval. Explicit user approval is required **each time** before `git push`, tagging, PR creation/merge, GitHub releases, publishing, deploying, or writing global MCP config.
- **Reporting:** Always show exact commands run (or exact push/tag commands for user review).
