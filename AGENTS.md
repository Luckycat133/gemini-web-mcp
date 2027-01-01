# Gemini Web MCP

## Runtime and ownership

Python 3.11+, MCP Python SDK v2. `src/server.py` owns the main surface; `src/skill_server.py` the compact surface; `src/surfaces/assist.py` the five-tool assist surface; `src/onboarding.py` public installation examples. All surfaces stay thin adapters over `src/services/`.

- `src/domain/` defines results/artifacts; `src/adapters/mcp_sdk.py` is the single SDK/protocol-model import boundary; adapters preserve text/structured compatibility.
- Shared Web RPC contracts, pure parsers, client/session/cookie/cleanup managers, and Web task approvals live in `gemini-web-core` (Mac AX approvals in `gemini-auto-approver`; HTTP proxy in `gemini-web-gateway`).
- `src/infrastructure/` retains MCP-side browser/action adapters. `src/tools/manage.py` is only a compatibility registration adapter, never a dependency of compact or unrelated services.

## Change contracts

- Keep `gemini_` tool names stable. Cross-surface workflow logic belongs in services; rendering and argument compatibility belong in adapters.
- Tool changes preserve registration, annotations, result states and relevant primary/compact parity. Update `evaluations/gemini_web_mcp_contract.xml` when capabilities or safety metadata change.
- RPC changes belong in `gemini-web-core` (`gemini_web_core.infrastructure.rpc_contracts`), with fixtures for success, empty, rejection and changed shape. Mutation services return read-back status; never turn missing evidence into success.
- **Task auto-approval invariants**: Approve Mac `local_machine` tool cards via Mac `Gemini.app` UI (`gemini-auto-approver`, `GEMINI_TASK_MAC_APP_APPROVALS=true` by default); never route Mac local tasks through Web RPC.
- **Web RPC approvals**: In `gemini-web-core` (`gemini_web_core.services.web_task_approvals`), preserve each conversation's existing model (`neon`/`carbon`/`auto`) instead of hardcoding `hydrogen`, and decouple Web RPC polling from Mac AX tree walks.
- **Gateway boundaries**: In `gemini-web-gateway`, never inject language-steering prompts; fix dropped tools via tool-bridge prompt/schema fidelity; prioritize native behavior, quality, and stability over speed; keep incremental sticky-session turns inline.
- **Core / API parity & lightweight design**: When updating `gemini-web-core` protocols, error handling, or contracts, sync upper MCP / API / `gemini-web-gateway` surfaces together; keep adapters thin without over-engineered layers.
- For artifact, onboarding, account CLI, tool-surface, packaging or release work, read [verification contracts and commands](docs/agent-verification.md). Offline/mock results and live-account results are separate evidence.

## Commands

- Setup: `python -m venv .venv && . .venv/bin/activate`, then `pip install -e ".[all,dev]"`.
- Business surfaces: `gemini-mcp-function` for Gemini functionality and `gemini-mcp-account` for explicit account work. `gemini-mcp-server` defaults to the function surface when `GEMINI_TOOLS` is unset.
- Compatibility profiles: `GEMINI_TOOLS=core python -m src.server`; use `all` only for broader maintenance. The published 0.2.2 interface divergence is documented in `docs/source-update-integration.md`.
- Static gates: `python -m ruff check src tests scripts` and `python -m mypy src scripts`.
- Offline suite: `python -m pytest -q`; architecture/distribution gate: `python scripts/run_contract_checklist.py`.

## Verification and contribution

- Write pytest tests as `tests/test_*.py` with behavior-focused names. For tool-surface changes, assert registration and MCP annotations, and update `evaluations/gemini_web_mcp_contract.xml` when capabilities or safety metadata change.
- Artifact-producing changes must cover stable identity, remote/local/queued/empty/failed state, save verification, backend evidence, and primary/compact parity where both surfaces expose the workflow.
- Public-onboarding changes must parse every checked-in client config, call a real auth-free text tool over stdio, and verify local image artifacts independently from response prose.
- Reverse-engineered RPC changes belong in `gemini-web-core` (`gemini_web_core.infrastructure.rpc_contracts`) with fixture cases for success, empty, rejection, and changed shape; every mutation service returns read-back verification status.
- Run focused checks first; for broad runtime or release changes, run Ruff, Mypy, offline pytest, contract checklist, and profile/clean-wheel smokes. Doc-only changes only need content/link checks.
- Live compatibility probes are never part of PR CI: conform to `compatibility/live-canary-report.schema.json`, omit raw responses/account content/credentials/session IDs, and use only `gemini-live-canary` with a dedicated account.

## Privacy and contribution

- Private chat reads and account deletion require explicit user intent. Public onboarding live examples require `--allow-live-account`; live canaries require their opt-in flag and dedicated account/env, never PR CI.
- Never commit `.env`, `cookies.json`, `prompts.json`, generated media/artifacts, or logs; `.env.example` holds variable names only. Follow Ruff/Mypy settings in `pyproject.toml` and 4-space Python indentation.
- Keep commits scoped to one logical change with concise imperative/conventional messages. PRs describe actual evidence plus any tool-surface, privacy, or destructive-operation effects; link issues when available.
- Prefer read-only discovery tools and `GEMINI_TOOLS=core` unless broader account access is required.
