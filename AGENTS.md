# Gemini Web MCP

## Runtime and ownership

Python 3.11+, MCP Python SDK v2. `src/server.py` owns the main surface; `src/skill_server.py` the compact surface; `src/surfaces/assist.py` the five-tool assist surface; `src/onboarding.py` public installation examples. All surfaces stay thin adapters over `src/services/`.

`src/domain/` defines results/artifacts; `src/adapters/mcp_sdk.py` is the single SDK/protocol-model import boundary; adapters preserve text/structured compatibility. `src/infrastructure/` owns evidence-backed Web RPC contracts and pure parsers. Shared client/session/cookie/cleanup managers remain the lifecycle owners. `src/tools/manage.py` is only a compatibility registration adapter, never a dependency of compact or unrelated services.

## Change contracts

- Keep `gemini_` tool names stable. Cross-surface workflow logic belongs in services; rendering and argument compatibility belong in adapters.
- Tool changes preserve registration, annotations, result states and relevant primary/compact parity. Update `evaluations/gemini_web_mcp_contract.xml` when capabilities or safety metadata change.
- RPC changes belong in `src/infrastructure/rpc_contracts.py`, with fixtures for success, empty, rejection and changed shape. Mutation services return read-back status; never turn missing evidence into success.
- **Task auto-approval invariants (2026-12-08)**: Keep Mac `local_machine` tool cards approved via Mac `Gemini.app` UI (`GEMINI_TASK_MAC_APP_APPROVALS=true` by default), never route Mac local tasks through Web RPC; Web RPC approvals in `src/services/web_task_approvals.py` must preserve each conversation's existing model (`neon`/`carbon`/`auto`) instead of hardcoding `hydrogen`, and keep Web RPC polling decoupled from Mac AX tree walks.
- For artifact, onboarding, tool-surface, packaging or release work, read [verification contracts and commands](docs/agent-verification.md). Offline/mock results and live-account results are separate evidence.

## Commands

- Setup: `python -m venv .venv && . .venv/bin/activate`, then `pip install -e ".[all,dev]"`.
- Business surfaces: `gemini-mcp-function` for Gemini functionality and `gemini-mcp-account` for explicit account work. `gemini-mcp-server` defaults to the function surface when `GEMINI_TOOLS` is unset.
- Compatibility profiles: `GEMINI_TOOLS=core python -m src.server`; use `all` only for broader maintenance. The published 0.2.2 interface divergence is documented in `docs/source-update-integration.md`.
- Static gates: `python -m ruff check src tests scripts` and `python -m mypy src scripts`.
- Offline suite: `python -m pytest -q`; architecture/distribution gate: `python scripts/run_contract_checklist.py`.

## Verification
- Start focused. Documentation requires content and link checks. Name pytest contracts by behavior in tests/test_*.py. Assert registration and annotations for tool changes.
- Artifacts need stable identity, remote/local/queued/empty/failed states, save checks, backend evidence and surface parity. For onboarding parse all checked-in configs, call a real auth-free stdio text tool and verify local image files independently.
- Broad runtime changes or releases require Ruff, Mypy, all offline tests and the contract checklist. Include profile, protocol and clean-wheel smokes for entrypoint, tool, package or release changes.

## Privacy and contribution
Prefer read-only discovery and GEMINI_TOOLS=core. Private chat reads and account deletion require explicit user intent. Onboarding live examples require --allow-live-account. Live canaries need their flag, both opt-ins and a dedicated account in gemini-live-canary, never PR CI. Follow compatibility/live-canary-report.schema.json and omit raw responses, account content, credentials and session IDs.

Never commit .env, cookies, prompts.json, generated media, artifacts or logs. Only variable names in .env.example. Follow pyproject.toml, four spaces and existing Python names. Scope imperative commits to one change. PRs link related issues and state behavior, tests, config, protocol, privacy and destructive effects.
