# Curated Project Skill Routing

This repository keeps task-specific Skills in .agents/skills. Codex and Claude entry directories point to the same project-owned copies where links are present.

This table records the Skills reviewed or added by the 2026-09-11 audit; it does not remove or replace other project-owned Skills already present in the repository.

Load only the Skill whose trigger matches the current task. A Skill may be reused by several projects, and this project may use several Skills. Existing repository instructions and the user's current request take priority over a Skill.

| Skill | Use here for |
|---|---|
| `gemini-web-mcp` | Runtime compatibility router for Gemini Web MCP workflows (chat, search, understanding, Deep Research, media, Task, account) |
| `gemini-assist` | Focused runtime Skill for pure assistance, grounded search, image/mixed-input understanding, and async Deep Research (`python -I -m src.surfaces.assist`) |
| `gemini-web-mcp-development` | Implemented versus target MCP surfaces; focused shared-service, package and live-evidence checks |
| [github-actions](skills/github-actions/SKILL.md) | CI, canary, and release workflows |
| `managing-python-dependencies` | Python environment and dependency changes |
| `architecture-patterns` | Opt-in boundaries for MCP and external-service architecture |
| `python-packaging` | Python package metadata, builds, and distribution checks |
| `python-pypi-package-builder` | End-to-end PyPI packaging, PEP 440/SemVer versioning, and OIDC Trusted Publishing |
| `github-release` | GitHub Releases, SemVer tagging, and Keep a Changelog release workflows |

## Maintenance rules

- Keep domain and implementation Skills in the project instead of the global Codex Skill directory.
- Preserve project-specific Skills as the source of truth; do not replace them with an archived global copy.
- Prefer links for IDE-specific discovery so Codex and Claude read the same maintained content.
- Add or expand a Skill only when it captures repeatable project knowledge that is not already clear from code or repository documentation.
- For small changes, run focused checks first and expand testing only when failures, risk, or new scope justify it.

## Source-based routing update — 2026-10-03

Start with the project-specific skill above for product/data/runtime work; load
UI, testing or architecture specialists only when that narrower task needs them.
The source maps record an inspection date, not a new runtime or deployment pass.

## Bundled GitHub Actions references

The community `github-actions` 1.0.0 skill card uses an older `artifact/`
layout. Keep that source unchanged; use these existing sibling documents:
[setup](skills/github-actions/setup.md),
[workflow patterns](skills/github-actions/workflow-patterns.md),
[security](skills/github-actions/security-model.md),
[debugging](skills/github-actions/debugging-playbook.md),
[releases](skills/github-actions/release-patterns.md), and
[performance](skills/github-actions/performance-tuning.md).
The [Skill entry](skills/github-actions/SKILL.md) also lists the correct paths.
