---
name: gemini-web-mcp-development
description: "Develop, refactor, evaluate, package, and release gemini-web-mcp as two focused business tool surfaces: Gemini functions and explicit Gemini account management. Use for repository audits, MCP surface design, task-first Agent Skills, shared services, long-operation recovery, artifacts, live compatibility, tests, packaging, or releases."
license: AGPL-3.0-only
metadata:
  author: Luckycat133
  project: gemini-web-mcp
  scope: development
  version: "0.25.25"
---

# Gemini Web MCP Development

Use this Skill to change the repository. Use the runtime Skills to operate installed MCP servers.

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp-development \
  --agent codex --copy --yes
```

## Mission

Turn Gemini Web into focused capabilities that another agent can discover and compose:

1. assistance, web search, image/file/URL understanding, and Deep Research;
2. image, video, and music creation with usable Artifacts;
3. explicit Gemini account management.

Optimize for task completion, small deterministic tool catalogs, truthful structured state, usable files, restart-safe long work, and reproducible installation. Do not optimize for raw tool count or complete Gemini UI imitation.

## Inspect the Actual Baseline

Before non-trivial work:

```bash
git status -sb
git log --oneline -20
```

Inspect the affected source/tests or documentation first. Read `pyproject.toml`, release history, development status, PRs/issues, CI/CodeQL, live-canary evidence, and public Skill state when needed for the task or a current compatibility/distribution claim.

Read the branch version from `pyproject.toml` and compare it with fetched published tags before preparing an update. Preserve published tags. This branch's function/account design diverges from the published 0.2.2 facades; repository integration notes describe the schema and state-store differences. A source push does not establish release compatibility or authorize a new package publication.

A green offline suite proves repository contracts. It does not prove current Gemini Web behavior.

## Update local IDE installations

When the local clients use `~/.local/bin/gemini-mcp-function`, deploy verified changes to that shared runtime. Run `.venv/bin/python scripts/update_local_mcp.py` from the tested checkout. If the branch predates the updater, build its wheel with `uv build --wheel` and pass the wheel's absolute path with `--wheel` to the updater in the deployment worktree. Use `git worktree list` to locate it. Reconnect active MCP sessions to load the updated tools.

## Current source before target topology

The source/contract routing table in [validation.md](references/validation.md)
separates implemented entrypoints from the create/account/SQLite target design.
Inspect it before exposing a tool or claiming restart recovery. A target catalog
in this Skill is not proof that the corresponding package entrypoint exists.

## Current Compatibility Baseline

The repository already has:

- MCP Python SDK v2 plus modern/legacy protocol smoke;
- profile-based primary server and fixed four-tool low-token server;
- shared client, chat, session, lifecycle, Artifact, and typed-history services;
- text/session, image, video, music, file, URL, and Deep Research workflows;
- Notebook, Scheduled, account, Gem, Prompt, Cookie, Doctor, and Cleanup surfaces;
- centralized reverse-engineered RPC contracts and parsers;
- verified Gem mutations and evidence-based chat deletion;
- wheel/sdist/runtime-Skill packaging, clean install, and isolated onboarding;
- an opt-in compatibility canary and a bounded 2026-08-08 live observation.

Do not rebuild these foundations. Treat the current broad/compact servers as compatibility surfaces while implementing the focused products below.

## Business Tool Architecture

Before changing tool boundaries, profiles, chat, account access, Task or media, read the business tool catalog in [architecture.md](references/architecture.md). Keep function and account connections independent. Preserve the default function surface, compatibility schemas, original session identity, recovery and bounded account reads. Never resubmit an uncertain operation.

## Working Method

For each change:

1. Reproduce the defect or characterize the current contract.
2. State the user task that should become easier or more reliable.
3. Choose the lowest shared owner: domain, service, infrastructure, MCP adapter, or Skill presentation.
4. Add a focused failing regression or agent-use evaluation.
5. Implement one coherent vertical slice without duplicating execution logic.
6. Verify the dedicated surface and any compatibility surface that exposes the same workflow.
7. Synchronize schemas, annotations, manifest, Skills, examples, evaluations, packaging, and docs only when the contract changes.
8. Run focused tests, then repository, protocol, installed-product, Skill, and authorized-live checks as appropriate.
9. Report fixture, protocol, package, agent-use, and live evidence separately.

## Engineering Invariants

### Small, Deterministic Tool Catalogs

Each dedicated MCP exposes only tools relevant to its capability lane. Tool order and schemas are deterministic. Do not require every agent to discover dozens of unrelated account and maintenance operations.

### Task-First Skills

Skill descriptions describe user intent because description matching is the trigger boundary. Main `SKILL.md` files route tasks; focused references carry details. Add positive trigger evaluations and near-miss negative evaluations for every dedicated Skill.

Do not publish a dedicated Skill before its MCP surface is actually installable and usable.

### Structured State Is Authoritative

Compatibility prose must not contradict error code, operation state, Artifact state, source evidence, pagination, lifecycle, or verification status. Define `outputSchema` and validated structured content for public tools.

### Accepted Is Not Verified

A successful request is not proof that a remote create/update/move/delete took effect. Use read-back or another authoritative observation and preserve ambiguous states.

### Opaque, Explicit Handles

Long work must not depend on connection-local MCP state. Return a high-entropy opaque `operation_id`; every status/result call receives it explicitly. Preserve provider/research/chat IDs in structured metadata when observed.

### Local SQLite Persistence Is Settled

Use local-only SQLite tables such as `operations` and `cleanup_jobs`. Persist IDs, type, state, timestamps, attempts, stable errors, verification status, and Artifact locators only.

Never persist Cookies, prompts, chat/report text, raw Gemini responses, or generated bytes. Long-operation metadata defaults to seven-day retention. Support restart and cross-client resume. Cancellation is not implemented.

### Artifact-First Creation

Image/video/music/report completion requires a usable Artifact—not response prose. Return a resource link or verified local file plus structured metadata. The calling agent should use the Artifact in the user's next step rather than merely report its path.

### Thin Adapters

Dedicated and compatibility servers own schemas, dispatch, defaults, and presentation. Reusable request construction, parsing, normalization, Artifact handling, operation recovery, mutation verification, and cleanup live in shared services.

### Authentication Boundary Is Settled

Treat browser Cookies as sensitive authentication material, but do not turn ordinary feature development into repeated policy debate. Session reset changes only MCP/Gemini state.

### Test Doubles Do Not Prove the Product

`tests._fastmcp_shim` proves registration/branch behavior only. Product evidence still requires real MCP stdio calls, installed-wheel smoke, Skill installation, agent-use evaluations, and explicitly authorized live verification.

## Active Development Order

1. Verify function and account catalogs, annotations, package entrypoints and compatibility profiles.
2. Validate background operation recovery, artifact verification and MCP-owned cleanup with scoped evidence.
3. Keep onboarding, Skills, evaluations and client examples aligned; distinguish fixture and live evidence.
4. Expand the client/OS support matrix and targeted compatibility evidence.

Read [roadmap.md](references/roadmap.md) for issue-sized validation packages.

## Settled Product Decisions

- One repository and shared services support the function and account surfaces.
- Preserve `gemini_ask` as a distinct assistance tool.
- Media, Research, Task and Notebook-backed Chat use explicit background operation handles; no cancel is promised.
- SQLite stores operation metadata and cleanup state, not prompts or credentials.
- Explicit legacy profiles, assist and compact remain compatibility surfaces.
- Manifest is for discovery/recovery, not a mandatory first call.

The remaining owner-level choice is the first officially supported client/OS/distribution matrix.

## Testing and Real Experience

Use [validation.md](references/validation.md) for the evidence ladder and [tool-design.md](references/tool-design.md) for agent-use and handoff evaluations.

Start with focused checks for the affected behavior. Documentation-only changes use relevant content/link checks. The following full offline gates apply to broad runtime changes and release readiness; retain profile/protocol and package checks whenever those contracts are affected:

```bash
python -m ruff check src tests scripts
python -m mypy src scripts
python -m pytest -q
python scripts/run_contract_checklist.py
python scripts/smoke_profiles.py
python scripts/smoke_mcp_protocol.py
git diff --check
```

Do not claim a live capability from fixtures, package smoke, a skipped canary, or generated prose alone.

## Focus Rules

- Do not reopen the two-surface split, `gemini_ask`, asynchronous research, SQLite, or task-first Skill decisions.
- Do not add generic unprefixed names such as `search` to public aggregated tool surfaces.
- Do not put account/admin tools into assist or create catalogs.
- Do not publish a Skill whose named tools do not exist.
- Do not introduce modality-specific operation stores or duplicate polling logic.
- Do not add tools only to mirror every observed Gemini UI entry.
- Do not scatter volatile RPC IDs or response indices outside the registry/parser boundary.
- Do not hardcode volatile passing-test counts.
- Preserve published tags. `pyproject.toml` defines the active development version and the matching tag name for an authorized release.

## References

- [architecture.md](references/architecture.md): current compatibility stack and target focused topology.
- [tool-design.md](references/tool-design.md): task-first tools, Skills, Artifacts, and agent-use evaluations.
- [validation.md](references/validation.md): repository, protocol, package, Skill, operation, Artifact, and live evidence.
- [roadmap.md](references/roadmap.md): settled decisions and issue-sized development packages.

## Handoff

Use the relevant fields below for development handoff; omit unaffected fields for small changes and mark required but unrun checks explicitly:

```text
Baseline commit:
User workflow:
Contract or defect:
Root cause:
Shared implementation boundary:
Dedicated surface impact:
Compatibility surface impact:
Structured result / Artifact / operation impact:
Focused tests and agent-use evaluations:
Full repository checks:
Package and MCP protocol checks:
Runtime Skill impact:
Actual client or live Gemini observations:
Remaining gaps:
Owner decision required:
```

Use `account-full` for Task schedules and explicit browser inputs. Preserve timezone and up to nine fractional seconds, and independently verify schedule mutations. Associated schedules protect MCP-owned Task threads. For `gemini_task_browser`, install `[browser-control]`. Input requires exact reply IDs, the prior frame hash and a unique action ID. The Task must remain in state 3 or 5. Verify website effects independently of frames and input dispatch.
