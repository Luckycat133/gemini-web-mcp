<p align="center">
  <img src="docs/assets/gemini-web-mcp-banner.svg" alt="Gemini Web MCP" width="100%">
</p>

<h1 align="center">Gemini Web MCP (0.25.37)</h1>

<p align="center">
  An agent-first MCP Python SDK v2 gateway, local Anthropic/OpenAI HTTP proxy, and skills for Gemini Web workflows.
</p>

<p align="center">
  <a href="https://github.com/Luckycat133/gemini-web-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Luckycat133/gemini-web-mcp/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/Luckycat133/gemini-web-mcp/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/Luckycat133/gemini-web-mcp?color=1F8A70"></a>
  <a href="https://github.com/Luckycat133/gemini-web-mcp/tree/main/.agents/skills/gemini-web-mcp"><img alt="Codex Skill" src="https://img.shields.io/badge/Codex%20Skill-installable-0B6BFF"></a>
  <a href="https://www.gnu.org/licenses/agpl-3.0.html"><img alt="License" src="https://img.shields.io/badge/License-AGPL--3.0--only-blue.svg"></a>
  <a href="docs/changelog.md"><img alt="Verified" src="https://img.shields.io/badge/tests-CI%20verified-1F8A70"></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

> **Prefer a native macOS UI?** Try **[Gemini Web Studio](https://github.com/Luckycat133/gemini-web-app)** ([latest DMG/ZIP releases](https://github.com/Luckycat133/gemini-web-app/releases/latest)) — a native macOS 14+ SwiftUI desktop & menu bar hub for one-click `api`/`mcp`/`approve` setup, live Gemini 4 (`Auto`/`Helium`/`Neon`/`Carbon`) queue telemetry, structured logs, and cookie refresh.

HTTP Chat preserves upstream 1095 error text and the selected model. Text attachments share the SDK generation lane to avoid cross-request upload interruption; fileless Helium Chat (and legacy `hydrogen` alias) can still run concurrently. Active and queued turns protect their remote chat and serial lock from idle cleanup; unverified outcomes remain retained.

> **Status: `0.25.37` — Part of the modular Gemini Web Ecosystem ([Gemini Web Studio macOS App](https://github.com/Luckycat133/gemini-web-app) · [gemini-web-gateway](https://github.com/Luckycat133/gemini-web-gateway) · [gemini-web-core](https://github.com/Luckycat133/gemini-web-core) · [gemini-auto-approver](https://github.com/Luckycat133/gemini-auto-approver))**

> [!NOTE]
> **Unofficial research & local-only tool:** Not affiliated with Google. Uses reverse-engineered Gemini Web behavior, which may violate Google Terms of Service and carry account restriction risk (use the official Gemini / Vertex AI API for production or ToS-compliant workloads). Runs 100% locally (`127.0.0.1`) with zero telemetry—session cookies and request data stay on your machine.

## Ecosystem & Desktop App

Prefer a native UI instead of managing CLI flags and cookie helpers by hand?

- **[Gemini Web Studio (`gemini-web-app`)](https://github.com/Luckycat133/gemini-web-app)**: Native macOS 14+ SwiftUI desktop & menu bar hub for installing/managing `api`, `mcp`, and `approve` modules independently, monitoring live queues (`max_concurrency` / `max_queue`), reading structured logs, and refreshing cookies. Documents an [Open Control Plane HTTP API v1](https://github.com/Luckycat133/gemini-web-app/blob/main/docs/CONTROL_PLANE_SPEC.md) for community **Windows / Web / TUI** clients.
- **[gemini-web-gateway](https://github.com/Luckycat133/gemini-web-gateway)**: Standalone local Anthropic (`/v1/messages`) & OpenAI (`/v1/chat/completions`, `/v1/images/generations`, `/v1/images/edits`) HTTP gateway with sticky-session caching and per-model concurrency lanes.

## What It Does

Gemini Web MCP exposes Gemini Web capabilities to MCP-compatible clients such as Codex, Claude Desktop, VS Code MCP clients, and other agent runtimes — including **Nano Banana 3** (`1K`/`2K`, 5 aspect ratios, GIF, multi-image reference & edits), **Gemini Omni** video (`10s`/`15s`, up to 5 reference photos, uploaded video editing/remix, Video GIF), **Lyria 3.5** music (duration/vocals/18 genres + Photo-to-Music), Deep Research, NotebookLM, and async Tasks.

Current version is `0.25.37`. Stable verified releases live on `main` and active development on `dev`. The historical [0.3.0 release](https://github.com/Luckycat133/gemini-web-mcp/releases/tag/v0.3.0) and earlier [0.2.2 interface and storage history](docs/version-history.md#022---2026-10-25) remain documented. Read the [source integration notes](docs/source-update-integration.md) before switching an existing installation.

Configure the unified `gemini-web-mcp` entrypoint alongside companion `gemini-web-cli`. The local Anthropic/OpenAI-compatible HTTP gateway is the separate [`gemini-web-gateway`](https://github.com/Luckycat133/gemini-web-gateway) package, with native Temporary Chat, `/v1/processSession` Chat transport for Auto, Helium, Neon and Carbon, strict Chat-only execution, sticky prompt caching and bounded concurrency. Enable the 8 verb-object MCP tools (`ask-gemini`, `generate-image`, `generate-video`, `generate-music`, `run-research`, `run-task`, `get-operation`, `check-quota`) for Chat & multimodal input analysis (`inputs`), Image generation/editing, Video, Music, Deep Research, Task (with default-on auto-approval across confirmation cards), async handle recovery, and live 5h/weekly credit quota inspection. Account administration (chat history, Notebooks, Skills, cleanup) uses zero-context `gemini-web-cli`. Compatibility catalogs remain available via `--full` / `function-full` and `account-full`.

`ask-gemini` handles ordinary questions, current-web questions, up to 16 mixed multimodal `inputs` (images, local files, URLs, text), multi-turn sessions (`start_session`/`session_id`), and Notebook Q&A (`notebook_ids`), defaulting to discovered `helium` (`4 Helium`, keeping legacy `hydrogen` aliases) with `medium` thinking (`low`/`medium`/`high`; selectable LLMs: `helium`, `neon`, `carbon`, `auto`). Long-running tools (`generate-image`, `generate-video`, `generate-music`, `run-research`, `run-task`) return an operation handle immediately and resume via `get-operation`. A positive `wait_seconds` can emit MCP progress while observing the same operation.

Ordinary chat, mixed input, and session turns in `ask-gemini` wait for the Gemini reply without an MCP generation time limit. Notebook Chat, Task, Deep Research, and media return an `operation_id` immediately by default on the unified surface. A positive `wait_seconds` observes the original operation for that call only. Use `get-operation` with the same ID to continue, including after reconnecting.

Use `check-quota` to verify account credit balances after a request is rate-limited. Honor an explicit cooldown. If the retry time is unknown, wait about 10 minutes or try again off-peak. For pending or unverified work, resume the original handle with `get-operation`. The quota check retries initialization once after a known local browser cooldown.

Automatic cleanup of a Web media conversation requires a verified saved artifact or a confirmed upstream rejection. When read-back reaches its retry limit, recover the same operation with `get-operation`.

See [Notebook, Chat and Task workflows](docs/notebook-task-workflows.md) for examples, automatic cleanup and restart recovery. The default account surface includes bounded Task progress. The `account-full` profile provides Task schedules and explicit browser inputs. Verify external app changes by reading back their actual effects.

Supported native Task file attachments are saved and verified before cleanup. See [native Skills and Notebook management](docs/native-account-resources.md) and the [Web feature coverage matrix](docs/web-feature-coverage.md) for actual live evidence and remaining gaps. Saved permission read-back does not establish that a Task will skip confirmation.

Account history defaults to compact metadata and bounded explicit text reads. `gemini_manage_chat` renames, pins, unpins or moves an exact chat ID into a Notebook with fresh read-back verification. Deletion uses the separate `gemini_delete_chat` tool. See [chat management](docs/web-chat-management.md) and [official model calling distinctions](docs/models.md).

## MCP Protocol Compatibility

This server delegates MCP protocol behavior — discovery, version negotiation, JSON-RPC framing, the legacy `initialize` handshake, result validation, and structured protocol errors — to the official `mcp` Python SDK v2 through a dedicated `MCPServer` adapter. It contains no custom protocol stack; the codes in `error_handler.py` (`NO_COOKIE`, `INVALID_COOKIE`, `SESSION_NOT_FOUND`, …) are application-level errors returned in tool content, not JSON-RPC protocol errors.

The supported runtime is `mcp>=2,<3` plus `mcp-types>=2,<3`. CI exercises both current `server/discover` clients on protocol `2026-07-28` and compatibility clients using the `2025-11-25` initialize path. The unified tools return a single text block with typed evidence in `_meta.domain_result`. Compatibility profiles continue to advertise an `outputSchema` and return validated `structuredContent`. See the explicit [SDK/client compatibility and v1 end-of-support policy](docs/mcp-sdk-compatibility.md).

## Install The Runtime Skill

The current source runtime Skill is `0.25.37`. Install the public listing from ClawHub (and verify its displayed version when publication state matters):

```bash
clawhub install gemini-web-mcp
```

Or install directly from GitHub `main` with the cross-agent `skills` CLI:

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp \
  --agent codex --copy --yes
```

This runtime skill teaches an agent how to operate the installed tools safely. Repository contributors should install the separate development skill:

```bash
npx --yes skills@1.5.21 add \
  "https://github.com/Luckycat133/gemini-web-mcp#main" \
  --skill gemini-web-mcp-development \
  --agent codex --copy --yes
```

The two roles are intentionally separate: `gemini-web-mcp` is for tool use; `gemini-web-mcp-development` owns implementation, tests, packaging, compatibility, and releases. `.agents/skills` is the single repository source so clients that scan both `.agents` and `.codex` do not discover duplicate names.

The runtime skill bundle is released on ClawHub under MIT-0. The MCP server source and the
repository-development skill remain [AGPL-3.0-only](LICENSE).

## Account CLI: local diagnostics and verified results

`gemini-web-cli` provides explicit account and workspace management without adding MCP context.

```bash
gemini-web-cli --help
gemini-web-cli --compact doctor --browser ""
gemini-web-cli --compact inventory --surface capabilities
# For a known Gemini project (not a NotebookLM source):
gemini-web-cli --compact notebooks chats --notebook-id "<project-id>"
gemini-web-cli --compact inventory --surface notebook_chats --notebook-id "<project-id>"
```

The CLI emits one JSON envelope on stdout after dispatch; diagnostics go to stderr. `ok` and the exit code describe the tool result, not independent proof of every upstream effect. Typed `meta` and `warnings` carry operation state and verification evidence; partial results remain partial. Legacy JSON read-back fields stay in `data`. An unknown outcome (`CLI_RESULT_UNVERIFIED`) or an interactive input request is not a successful receipt: check the existing target before retrying. An explicitly requested browser image is returned in `images`; local artifact identity remains in `data`. Doctor's warning/skip status is a diagnostic, not live authentication evidence.

The CLI may load unset `GEMINI_*` defaults from `~/.gemini/config/mcp_config.json`, then `~/.gemini/antigravity/mcp_config.json`. It selects one recognized Gemini server stanza, never merges credential components from another account, and refuses conflicting account selections. Set the intended environment explicitly or use `GEMINI_WEB_CLI_NO_CONFIG=1` to disable automatic config reading. An explicit browser validation or account operation can access the selected account; ordinary doctor does not prove live access.

## Local Anthropic / OpenAI HTTP Gateway (`gemini-web-gateway`)

Expose your signed-in Gemini Web session as a local Anthropic (`/v1/messages`) and OpenAI (`/v1/chat/completions`, `/v1/models`, `/v1/images/generations`) API server for Claude Code, Cherry Studio, OpenWebUI, LobeChat, ChatBox, or any OpenAI/Anthropic SDK:

Install the standalone gateway using its [repository instructions](https://github.com/Luckycat133/gemini-web-gateway), then run:

```bash
gemini-web-gateway --host 127.0.0.1 --port 18090
```

The historical `gemini-web-cli serve` command now prints the migration notice and exits with status 2; it does not start a gateway.

Connect **Claude Code** (Anthropic API):

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:18090 \
ANTHROPIC_API_KEY=dummy \
ANTHROPIC_MODEL=gemini-4-neon \
claude
```

Connect **OpenAI-compatible clients** (Cherry Studio / OpenWebUI / LobeChat / OpenAI SDK):

- Base URL: `http://127.0.0.1:18090/v1`
- API Key: any non-empty string (or your configured `GEMINI_GATEWAY_API_KEY`)
- Models: `gemini-4-auto` (Auto routing), `gemini-4-helium` (fast pure Chat; legacy `gemini-4-hydrogen` / `hydrogen` aliases map here), `gemini-4-neon` (Pro coding/reasoning), `gemini-4-carbon` (Deep Thinking)

The HTTP gateway waits for full client initialization and resolves the current client before transport selection, preventing a stale connection from causing a false Helium cooldown error.

Oversized HTTP context is written completely to `message.txt`; retries retain the full payload instead of truncating Neon/Carbon context. Native text attachments bind the same validated reference and UUID to Init and Prompt in one batch. SDK multipart uploads use type 1; browser resumable uploads use type 3. Other file formats keep their existing transport. Installed-wheel checks verified a Carbon native Chat Read-tool round trip with a 110 KB system prompt, and complete head/middle/tail retrieval from 276,093-byte HTTP inputs on both Carbon and Neon. The larger HTTP checks used the existing fallback and took about 107 seconds; first-content timeouts, canned upstream errors and `1095` can still occur.

HTTP generation and queue waiting have no default local time cutoff. Long-poll reconnects observe the same turn; they do not submit another prompt. An unverified result is retained and blocks automatic replay of the same request within the running gateway. These recovery paths remain subject to live acceptance; offline checks alone do not prove continuous crouter reliability.

Key optional gateway environment variables:
- `GEMINI_API_UPSTREAM_TIMEOUT=0` (default: no generation deadline; a positive value opts into a model-scaled budget)
- `GEMINI_API_QUEUE_TIMEOUT=0` (default: wait for an available slot; the bounded queue still rejects excess requests)
- `GEMINI_API_TEMPORARY_CHAT=1` (default `1` — native Temporary Chat keeps personal memory & history clean; set `0` to retain chats)
- `GEMINI_API_PROCESS_SESSION_MODELS=auto,helium,neon,carbon` (default — native non-Task Chat for all four Gemini 4 models, with legacy `hydrogen` mapped to `helium` and the existing prompt byte cap; native failures return their original error without switching transport. An explicit list overrides the default; excluded models use ordinary SDK Chat with Task mode disabled)
- `GEMINI_API_CONTEXT_FILE_BYTES=96000` (full context above this UTF-8 byte threshold is attached as `message.txt`; `0` disables auto-spill)
- `GEMINI_API_PS_MAX_PROMPT_BYTES=160000` (native Chat inline budget; auto-spill uses the smaller of this budget, `GEMINI_API_INLINE_MAX_BYTES`, and the context-file threshold; `0` removes this inline eligibility cap)

- `GEMINI_GATEWAY_API_KEY` (optional Bearer / `x-api-key` secret, or pass `--api-key`, recommended if binding `--host 0.0.0.0`)
- `GEMINI_API_CORS_ORIGINS=*` (default `*` for browser UIs; set comma-separated origins or `off`)

## Install The MCP Server

For this split checkout, install `gemini-web-core` 0.1.2 and `gemini-auto-approver` 0.1.1 alongside MCP from matching local wheels or source checkouts.

```bash
uv pip install -e ../gemini-auto-approver -e ../gemini-web-core -e '.[all,dev]'
```

Set `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true` on the watcher to prefer “Allow in this conversation” on verified permission cards and otherwise choose “Allow once”. Local Mac actions require Gemini.app. Keep one watcher active across the gateway and MCP.

One-command, credential-free proof (requires [uv](https://docs.astral.sh/uv/)):

```bash
uv run --no-project --with 'gemini-mcp-server @ git+https://github.com/Luckycat133/gemini-web-mcp@main' python -m src.onboarding
```

This installs into an isolated environment, starts the actual `gemini-web-mcp` entrypoint in its explicitly identified verification-only mode, checks the same eight registered tools and tests the typed `INVALID_ARGUMENT` response to an empty `ask-gemini` prompt. It uses a private home/config/cache/ledger and refuses all other tool calls. This proves installation and the offline protocol, not normal startup or live account behavior. Replace `@main` with a reviewed commit SHA (or an existing published release tag) for an immutable install.

Desktop MCP client configuration for automatic Cookie discovery from an authorized, signed-in Chrome profile. The `all` extra includes browser access, image verification, and Task browser dependencies:

```json
{
  "mcpServers": {
    "gemini": {
      "command": "uvx",
      "args": [
        "--from",
        "gemini-mcp-server[all] @ git+https://github.com/Luckycat133/gemini-web-mcp@main",
        "gemini-mcp-function"
      ]
    }
  }
}
```

For local development from source:

```bash
git clone https://github.com/Luckycat133/gemini-web-mcp.git
cd gemini-web-mcp
python -m venv .venv
. .venv/bin/activate
pip install -e ".[all,dev]"
```

Use the command for the surface you want to connect.

```bash
gemini-mcp-function
gemini-mcp-account
```

`gemini-mcp-server` without `GEMINI_TOOLS` also serves the function surface. To use either previous 17-tool catalog, run `GEMINI_TOOLS=function-full gemini-mcp-server` or `GEMINI_TOOLS=account-full gemini-mcp-server`. Configure these as separate client entries only when their tools are needed.

Run the compact, low-token facade:

```bash
gemini-mcp-skill-server
```

The five-tool assistance server remains available for compatibility:

```bash
gemini-mcp-assist
```

`gemini_create_media` starts image generation, image editing, video and music in the background. Deep Research also defaults to background execution. Keep the returned `operation_id`. Use `gemini_get_operation_status` to observe progress and `gemini_get_operation_result` to recover verified files. Result recovery can trigger cleanup of the owned remote conversation, so it has a separate tool annotation. The compact server uses `session(action="operation_status" | "operation_result", session_id=operation_id)` and assist uses `gemini_research(action="status" | "result", operation_id=...)`.

Image creation and editing accept ordered `image_paths`. A follow-up edit can pass `source_operation_id` and an optional `source_artifact_id` to use a verified saved image from an earlier job. The source is attached first in a new chat. The [2026-11-21 matrix](docs/live-model-matrix-2026-11-21.md) verified three models for both workflows, including visual fidelity and saved-artifact lineage; native same-chat editing remains unverified. [Image workflow examples](docs/tools.md#gemini_create_media)

Media defaults to discovered Helium (keeping legacy `hydrogen` alias compatibility). Web music and video use the native browser composer and ProcessSession workflow, verifying the selected model after entering the prompt and before one send. They require Chrome/Chromium; `GEMINI_WEB_MEDIA_TRANSPORT=sdk` explicitly selects compatibility transport without changing image routing. Video preserves Web `duration_seconds=10|15` and `aspect_ratio="16:9"|"9:16"` only when the current UI supports them. The App chooses the media generator; route labels do not establish its exact version. [Media routing and evidence](docs/models.md)

Native video accepts one local `image_path`, uploaded and verified in the composer before Send; missing or changed attachment evidence blocks submission. A separately recorded Carbon test verified a 10.026667-second reference video and primary `background=false` returning local artifacts with completed cleanup. Legacy primary/compact native calls wait on one protected operation; unknown results and failed saves keep the original operation protected. [Media argument and recovery contracts](docs/api-reference.md)

Music may produce an MP4 with a verified audio track; MP3 is not guaranteed. Authorized installed-MCP tests have saved usable Hydrogen/Neon videos and music, including explicit Neon Low/Short/Instrumental music, with independent artifact QA and cleanup. Other requests returned refusal, notation or pre-submit errors. Keep the exact operation and generation identity when recovering results; success for one request does not establish every model, option or prompt. [Per-build live evidence and limitations](docs/live-media-diagnosis-2026-11-22.md)

The [19-case cohort report](docs/live-model-matrix-2026-11-22.md) and [separate follow-up](docs/live-model-followup-2026-11-22.md) retain their original successes and failures, including ordered references, saved-artifact editing and reference video. The [current diagnosis](docs/live-media-diagnosis-2026-11-22.md) records later prompt, authentication, selector and recovery fixes with their actual build identities. Each active client connection needs its own reload and invocation evidence; a shared runtime update does not prove that an existing App connection loaded it.

When the user explicitly requests short instrumental music, the controls are `music_duration="short"` and `music_vocals="instrumental"`. Otherwise leave them unset to keep actual webpage defaults. Duration also accepts `standard`; vocals accepts `vocals` or `auto`. Explicit SDK transport rejects these controls before dispatch. The current delivery includes them; actual generation can still be refused or time out. [Music controls](docs/models.md#音乐生成)

Video generation uses the signed-in Gemini Web Create video path only (`duration_seconds=10|15`, `aspect_ratio="16:9"|"9:16"`, up to 5 reference photos or uploaded video editing/remix). Paid `GEMINI_API_KEY` / official API video routing is disabled and rejected with `INVALID_ARGUMENT`. See [video routing and usage](docs/models.md#视频生成).

Media submission returns its operation handle. Use a positive `wait_seconds` to observe the original operation, or call `gemini_get_operation_result(wait_seconds=30)` later with the same ID.

Music and Deep Research accept `thinking_level="standard"` by default. Native music/video report thinking strength as unverified rather than claiming this input selected a Web setting; Chat and SDK routes preserve their existing behavior. Research recovery keeps the original level. Thinking strength does not identify a media generator version.
An authorized local Flash/standard test produced verified music files and a separate Flash/standard research report; both conversations were independently verified absent after cleanup. Other requests and account conditions can produce different results.

See [copyable Codex, Claude Desktop, Claude Code, and VS Code configurations plus verified text/image walkthroughs](docs/client-examples.md). Live examples require explicit account opt-in; no live Gemini request is part of PR CI.

Unified replies keep the useful output in one text block. Background starts surface the operation ID and state, and recovery includes any file path, artifact ID, or Task confirmation fields needed for the next call.

## Compatibility Tool Profiles

| Profile | Use When | Surface |
| --- | --- | --- |
| `function-full` | An existing workflow needs the prior function schema | Separate media, understanding and session tools, plus Research derivatives |
| `account-full` | The task needs advanced account management | Prior account catalog with schedules, browser input, preferences, Skills and cleanup |
| `model` / `chat` | The agent only needs Gemini model calls | Smallest model-call surface |
| `history` / `history-read` | The agent is searching or exporting chat history | Read-only history facade and granular reads, no delete |
| `history-organize` | The agent can move chats into native Gemini notebooks | History reads, Notebook reads, explicit move tool; no chat delete |
| `account-read` | The agent needs read-only account inventory | Account facade and granular inventory reads |
| `scheduled-read` | The agent only needs to inspect scheduled actions | Read-only scheduled actions |
| `scheduled-admin` | The user explicitly authorized scheduled-action create/delete | Scheduled mutation tools |
| `core` | General content workflows | Chat, media, files, research, manifest/cookie helpers |
| `admin` | Maintainers need explicit management | History, account, schedules, Notebooks, Gems, local prompts |
| `all` | Maintainers are verifying the full legacy surface | `core` + `admin` |

The function surface is the default for ordinary work; connect the account surface for explicitly requested account operations. Explicit `model`, `core` and other profiles plus the compact server remain compatibility options. `all` is not a general default. Comma-separated legacy groups combine only their named scopes; blank or unknown groups do not expand to management. The old bare `manage` value is not a registered server profile; use an explicit named group instead. The manifest reports actual registered names on the running legacy server (not a newly changed environment variable); a standalone diagnostic labels configuration-only estimates as such.

## Capabilities

The table includes workflows available through the default and explicit compatibility profiles.

| Area | Supported Workflows |
| --- | --- |
| Models | Current-account Auto, Helium (replacing Hydrogen, legacy `hydrogen` alias preserved), Neon and Carbon selectors; Flash compatibility default prefers Helium; unavailable legacy models are refused; gated Lite quota fallback |
| Chat | One-shot chat, normalized collection of Gemini upstream streams, local sessions, temporary chat, saved Gem usage |
| Media | Image generation/editing, music and video through MCP with verified local artifacts; inspect artifact type and completion evidence |
| History | List, scan, search, read, export, delete, and cleanup test artifacts |
| Notebooks | Discover NotebookLM/Gemini Notebook sources, use them in chat or Task, and inspect the Gemini project view for verified chat moves |
| Account Inventory | Public links, usage limits, library capabilities, modes, models, scheduled actions |
| Safety Metadata | MCP annotations, tool manifest, privacy/destructive-operation guidance |
| Distribution | Standalone Codex skill zip, wheel, source distribution, launch kit |

## Development Status

On 2026-11-06, the signed-in Chrome session verified Flash image generation and editing through MCP, including result retrieval after reconnecting and automatic conversation cleanup. Task browser controls with the saved Always allow setting completed without prompting when the run used a remote browser. Plain Flash Chat, grounded search, session follow-up, ordinary Notebook Chat, and image understanding did not produce verified answers in those checks.

See the [live verification record](docs/development-status.md#flash-and-browser-permission-follow-up-2026-11-06) and [tool quality matrix](docs/tool-quality.md) for the evidence and remaining gaps. The [Unreleased changelog](docs/changelog.md#unreleased) covers the current source build.

## Distribution Assets

The one-command preflight installs this development branch (or a pinned commit) through `uvx`. For the published interface, use the matching tag and asset from [release history](https://github.com/Luckycat133/gemini-web-mcp/releases).

The tag release workflow builds:

- `gemini-web-mcp-skill-*.zip`: standalone Codex compatibility skill package
- `gemini-assist-skill-*.zip`: standalone Codex assistance skill package
- `gemini_mcp_server-*-py3-none-any.whl`: Python wheel
- `gemini_mcp_server-*.tar.gz`: source distribution with docs, evaluations, and public skill files

Build the same package set locally:

```bash
python scripts/package_release.py --outdir dist
```

## Documentation

- [Quickstart](docs/quickstart.md)
- [Client installation and verified onboarding](docs/client-examples.md)
- [Configuration](docs/configuration.md)
- [Tool reference](docs/tools.md)
- [Live UI coverage](docs/live-ui-coverage.md)
- [Development status and next steps](docs/development-status.md)
- [Architecture](docs/architecture.md)
- [MCP SDK and client compatibility](docs/mcp-sdk-compatibility.md)
- [Opt-in live compatibility canary](docs/live-canary.md)
- [Launch kit](docs/launch-kit.md)
- [Changelog](CHANGELOG.md) ([detailed validation log](docs/changelog.md) · [release tag archive](docs/version-history.md))
- [Ecosystem Roadmap](https://github.com/Luckycat133/gemini-web-app/blob/main/ROADMAP.md) · [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Discussions](https://github.com/Luckycat133/gemini-web-app/discussions)

## Verification

Maintained baseline:

```bash
./.venv/bin/python -m ruff check src tests scripts
./.venv/bin/python -m mypy src scripts
./.venv/bin/python -m pytest -q
./.venv/bin/python scripts/run_contract_checklist.py
./.venv/bin/python scripts/smoke_profiles.py
./.venv/bin/python scripts/smoke_mcp_protocol.py
git diff --check
```

Skill packaging check:

```bash
for path in \
  .agents/skills/gemini-web-mcp-development \
  .agents/skills/gemini-web-mcp; do
  skills-ref validate "$path"
done
```

## Security Notes

Completed one-shot requests verify their results and attempt owned-chat cleanup by default. `retain_chat=true` opts into retention and `delete_after_seconds` sets a delay. Active sessions remain available for subsequent turns. Research workers save and verify the full local Markdown report before source cleanup. The original operation handle can recover and verify that file after restart or interrupted delivery. Background media uses the same handle-based recovery. Pending and unverified work remains protected.

The account-scoped SQLite cleanup queue survives process exit. Failed or unverified deletion remains pending for retry while the server runs or after restart with the same account. The server scans for due work every 15 seconds; failure retries use backoff, and a process killed during a claimed deletion can leave a lease in place for up to 600 seconds. Neither interval guarantees when deletion will complete. Inspect the returned cleanup evidence rather than treating scheduling as success.

Do not commit `.env`, `cookies.json`, `prompts.json`, generated media, logs, or browser cookie material. Browser Cookie export can materialize sensitive account-authentication data in a local cache: require explicit approval, restrict access, never log/back up/share it, and remove it when no longer needed. Use the default function surface for ordinary work and the separate account surface for explicitly requested account operations. Treat private chat text and destructive operations as explicit-user-intent actions. On macOS, browser-cookie access is bounded by `GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS` (15 seconds by default) so an unanswered system authorization request returns a sanitized error instead of hanging the MCP process.

In `account-full`, use `gemini_tasks` for Task schedules and the Chat scheduled-action tools for recurring Chat content. `gemini_task_browser` can return a verified PNG and native image preview. Explicit browser input uses the exact screenshot identity and frame hash. Install `gemini-mcp-server[browser-control]` for this optional capability. See [Notebook and Task workflows](docs/notebook-task-workflows.md) for limits and verification.

### Task preferences and thinking strength

Chat and Task accept `thinking_level="low"`, `"medium"` or `"high"`. Legacy `standard` / `extended` remain low/high aliases. In `account-full`, `gemini_preferences` manages persistent browser choice and known action permissions with independent read-back. See [the settings workflow](docs/task-preferences.md).

## Frequently Asked Questions (FAQ / GEO Reference)

### Q: How does Gemini Web MCP differ from the official Gemini API?
Gemini Web MCP provides access to Gemini Web's native browser ecosystem, including NotebookLM integration, Deep Research, background Tasks with media attachments, and official thinking strength options, all exposed cleanly via the standard Model Context Protocol (MCP) Python SDK v2.

### Q: Where can I find more troubleshooting and installation guides?
Detailed guides are available in [docs/faq.md](docs/faq.md), [docs/quickstart.md](docs/quickstart.md), and [docs/notebook-task-workflows.md](docs/notebook-task-workflows.md).

Cookie recovery: run `gemini-web-cli refresh-cookies`. If browser database access is denied, an authorized browser integration can pipe scoped Gemini Cookie JSON directly into `gemini-web-cli refresh-cookies --stdin`. Credentials are verified against the same account before atomic publication; failures preserve the previous cache. Never put credentials in arguments, logs or ordinary temporary files. `/health` reports `chat_only: true` and `automatic_transport_fallback: false`.

Accepted Chat turns without file attachments can recover one failed WebChannel session after HTTP 400 using the original request UUID and conversation. Account or reply identity changes refuse recovery. Attachment turns retain their uncertain outcome because attachment recovery has not been verified. This does not remove upstream model errors or guarantee short response times.
