# Project skills

Use the matching project skill in `.agents/skills/` first. Add specialists only as needed. Follow the user and repository rules.

| Skill | Use here for |
|---|---|
| `gemini-web-mcp` | Runtime compatibility router for Gemini Web MCP workflows (chat, search, understanding, Deep Research, media, Task, account) |
| `gemini-assist` | Focused runtime Skill for pure assistance, grounded search, image/mixed-input understanding, and async Deep Research (`gemini-mcp-assist`) |
| `gemini-web-mcp-development` | Implemented versus target MCP surfaces; focused shared-service, package and live-evidence checks |
| `mcp-builder` (global) | Existing MCP authoring guidance (provided via global Skills directory; no local duplicate) |
| `github-actions` | CI, canary, and release workflows |
| `managing-python-dependencies` | Python environment and dependency changes |
| `architecture-patterns` | Opt-in boundaries for MCP and external-service architecture |
| `python-packaging` | Python package metadata, builds, and distribution checks |
| `python-pypi-package-builder` | End-to-end PyPI packaging, PEP 440/SemVer versioning, and OIDC Trusted Publishing |
| `github-release` | GitHub Releases, SemVer tagging, and Keep a Changelog release workflows |
| `distribution-publisher` (Claude Agent) | Dedicated agent (`~/.claude/agents/distribution-publisher.md`) for MCP/Skill registries, ClawHub, `skills.sh`, GEO/`llms.txt`, and launch copy |

Keep reusable local knowledge here. Link clients to the maintained source, never an archived copy. Start with focused checks.

Source maps record inspection, not runtime or deployment verification.
