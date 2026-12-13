# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses `0.x.y` pre-1.0 Semantic Versioning.

Detailed per-build validation logs live in [docs/changelog.md](docs/changelog.md), and original published release tags (`v0.2.0`, `v0.2.1`, `v0.2.2`, mainline `v0.3.0`) and acceptance archives live in [docs/version-history.md](docs/version-history.md). Local `0.18.0`–`0.21.0` entries reflect the active working tree on branch `codex/gemini-tools-polish-20261101` (`pyproject.toml` at `0.21.0`); no new public tag is implied.

## [Unreleased]

### Changed

- Prioritize `Always allow` / `始终允许` over one-time approval on multi-button confirmation cards across Web RPC, DOM approval scripts, and Mac `Gemini.app` AX approvals.

### Fixed

- Detect and isolate field `151` multi-question clarification cards (`clarification_required`) so they remain human-answered and are never auto-approved or misclassified as unparsed Mac tasks.
- Recognize cloud sandbox shell confirmation cards (`terminal_rond100` / `shield_lock_rond100`) under `sandbox_command`.
- Extract descendant `AXStaticText` button labels in native macOS AX snapshots and accept expanded confirmation `AXGroup` prefixes for Mac `Gemini.app` cards.

## [0.25.32] - 2026-12-13

### Changed

- Prioritize native conversation quality and uncapped slow-turn completion on the HTTP gateway:
  - Default `GEMINI_API_PS_NOOP_STALL_SECONDS` to `0` (disabled / uncapped, opt-in) so deep slow Neon/Carbon thinking turns are never prematurely aborted; refresh `_DEFAULT_BUILD_LABEL` fallback to `boq_gemini-web-uiserver_20261212.10_p0` and allow up to `1.5s` for `GET` stream readiness before sending `POST prompt`.
  - Increase default heavy-model (`/v1/processSession` `neon`/`carbon`) pacing from `1.0s` to `2.0s` (configurable via `GEMINI_API_PS_HEAVY_PACE_SECONDS`) to give upstream WebChannel teardown clean headroom between back-to-back turns.
  - Keep normal inline sticky turns free of synthetic reminder injections (attach `[Local Client Tools Bridge Active]` only when a session actually spilled to `message.txt`), tighten `[Local Client Tools Bridge]` runtime instructions, and preserve fuller multi-line tool and parameter descriptions in tool signatures (`_TOOLS_BRIDGE_INLINE_MAX_BYTES = 64000`).

## [0.25.31] - 2026-12-13

### Changed

- Strengthen `[Local Client Tools Bridge]` instructions to explicitly explain live `<tool_call>` text-interception execution (countering Gemini Web's built-in "no local tools" prior) and reinforce active tool names on long (`>= 20k` cached tokens) or spilled sticky continuations across both tool-result and follow-up user turns.
- Keep HTTP gateway prompts strictly language-agnostic (remove language-steering wording from spillover and continuation wrappers).

## [0.25.30] - 2026-12-13

### Changed

- Raise native `/v1/processSession` inline prompt limits (`512 KB` context-file threshold, `700 KB` inline/processSession ceiling) to avoid unnecessary `message.txt` uploads on long sessions.
- Default the HTTP gateway concurrency queue (`GEMINI_API_MAX_QUEUE`) to unbounded FIFO waiting instead of rejecting requests with HTTP 529 after 8 queued items (explicit integer caps remain supported).

### Fixed

- Preserve `[Local Client Tools Bridge]` and the latest user-authored goal inline when spilling oversized conversations to `message.txt`, and anchor sticky `[tool_result:...]` continuations of spilled chats so models retain local tools and user language even if `message.txt` cannot be reopened.
- Parse XML-style `<function=...><parameter=...>...</parameter></function>` tool calls, markdown-fenced JSON, stray `[cite: N]` markers, and unclosed `<tool_call>` blocks in `_StreamTagFilter`, and clarify `<tool_call>` instructions to forbid `<function=...>` syntax.
- Synchronize `/v1/processSession` `POST prompt` after `GET` connects, detect field-7 thinking-status progress frames, abort silent `['noop']`-only server stalls (default `180s`, configurable via `GEMINI_API_PS_NOOP_STALL_SECONDS`) instead of hanging 15 minutes and head-of-line blocking other sessions, and pace back-to-back serialized heavy-model turns.
- Reject attachment uploads on explicitly unauthenticated SDK clients and hot-reload fresher verified browser cookie caches from disk in `ClientManager` (including valid caches older than 15 minutes during auth restore).
- Deduplicate revised cumulative stream chunks in `StreamTextAccumulator`.

## [0.25.29] - 2026-12-12

### Fixed

- Protect HTTP Task cleanup schedules from older MCP processes sharing the same SQLite database. A legacy repair could claim an active conversation before Claude Code returned its tool result, causing HTTP 502.

## [0.25.28] - 2026-12-12

### Fixed

- Keep the HTTP gateway’s cleanup deadline and Task metadata cleanup policy when reconciling completed operations. This prevents premature cleanup from blocking the next tool result with HTTP 502.

## [0.25.27] - 2026-12-12

### Fixed

- Reject marked native Chat failures before streaming or parsing tools. Known Chinese failure notices require both a verified terminal failure marker and an exact message match for recovery. Unknown diagnostics and policy refusals do not trigger a replay.
- In auto mode with Task available, retry confirmed generic Chat failures once after 2 seconds, then use one same-model Task. Preserve explicit Chat and Task behavior and handle cooldown changes while queued.
- Return auto conversations to Chat with the full submitted history and files after the 120-second model cooldown expires or a successful native Chat clears it.

## [0.25.26] - 2026-12-12

### Changed

- Restore Chat and Task execution across Anthropic and OpenAI HTTP APIs. Select `execution_mode=auto|chat|task` per request or with `GEMINI_API_EXECUTION_MODE` (default `auto`). Keep the requested model. Task records the requested thinking level without verifying the effective level. Auto retains Chat first and bounded confirmed-failure retries, then recovers through one same-model Task; a model already in Chat retry cooldown can use Task directly.
- Preserve unknown-outcome, cancellation, refusal, rate-limit, emitted-output, tool and image boundaries when changing modes. Each Task turn is submitted once and observed by its durable operation ID. Exact CID/RID/candidate bindings continue the original Task conversation; a later legitimate turn receives a new operation handle.
- Keep detached workers connected to the parent verified same-account Cookie snapshot while isolating their SDK cache; worker cache preparation cannot delete the shared snapshot.
- Preserve complete context and attachments through anonymous-pipe dispatch and private worker temporary files. Deliver only a complete verified answer Artifact, including long virtual-tool JSON. HTTP cleanup leases own Task retention; Task does not claim native Temporary Chat semantics. Existing MCP Chat, Task, media and on-demand Cookie recovery remain available.
- Advertise all execution modes in health diagnostics and expose the final mode/Task operation in non-streaming response headers. See [HTTP execution modes](docs/http-execution-modes.md).

## [0.25.25] - 2026-12-12

### Changed

- HTTP native Chat also recognizes the exact terminal sentence `I seem to be encountering an error. Can I try something else for you?` for guarded same-model retries. After retry exhaustion, suppress automatic retries for that model for 120s, still allow new calls, expose `process_session_cooldowns` in `/health`, and clear on success. JSON and streaming errors report the model, attempt count, and remaining pause alongside the original error.

## [0.25.24] - 2026-12-12

### Changed

- Replace periodic macOS Cookie synchronization with authentication-triggered one-shot refresh. Migrate the known five-minute service by stopping its exact legacy worker, preserve the existing signed App and permission grant, and load a job with no timer, KeepAlive or automatic login run.
- Join concurrent same-account refresh requests through a separate cross-process request lock. Bound observation to 95 seconds, accept only a newly verified same-account snapshot, preserve credentials on failure, and adopt the helper's published signature before client recovery. Background metadata scans cannot launch the helper or consume foreground recovery; the refresh CLI never recursively launches it.
- Retry confirmed terminal native Chat generic generation failures up to three times after 2, 5 and 10 seconds (four total attempts), retaining the selected model, native protocol, full history and attachments. Preserve no-replay guards for uncertain outcomes, refusals, tools, images, emitted output and account/transport changes. Exhaustion returns the original error; retries do not guarantee upstream success.

## [0.25.23] - 2026-12-12

### Fixed

- Verify same-account replacement credentials before publishing or retiring the client. Failed refreshes preserve the previous shared Cookie snapshot, environment and active sessions; concurrent refreshes are serialized with a short failure backoff and cache publication guard.
- Preserve verified browser snapshots when an initialized session expires. Re-enter shared initialization instead of deleting the cache or clearing the bound account.
- Stop background Task metadata and managed authentication failures from resetting the shared API client. Preserve authentication backoff and recheck active requests before background transport recovery.

### Added

- Optional fixed macOS `Gemini Cookie Refresh.app` and login-session installer to synchronize verified Chrome Cookies every five minutes (retry failures after one minute). Store only a private redacted status receipt; bound failed probes and prevent overlapping workers. macOS permissions require explicit user grants. This synchronizes browser credentials and does not guarantee browser-side session renewal; see [macOS Cookie refresh](docs/cookie-refresh-macos.md).

## [0.25.22] - 2026-12-12

### Fixed

- Retry a confirmed terminal (`is_final=true`) native `processSession` Chat generic generation failure (`I'm having a hard time fulfilling your request. Can I help you with something else instead?`, `I encountered an error doing what you asked. Could you try again?`, or `Sorry, something went wrong. Please try your request again.`) once after a 2-second backoff when no tool calls, images, or downstream output were emitted. Discard the failed remote chat, preserve the same model and native transport (refusing if the account or transport eligibility changes during backoff), and rebuild the full conversation history and attachments (`message.txt`).
- Keep unconfirmed/unknown outcomes, cancellations, non-final responses, SDK EOF without exact native completion, policy refusals, and second consecutive failures non-replayed (`x-should-retry: false`).

## [0.25.21] - 2026-12-12

### Fixed

- Share authentication failures for 30 seconds while credentials and the shared browser cache stay unchanged. Newly published same-account credentials bypass the delay immediately, including refreshes arriving during a failed probe.
- Bound authentication-failure connection close and isolate an old client when close cannot finish, so a late close cannot interrupt a recovered connection.
- Retry only initial, undispatched Chat handshakes up to three times for transient network errors and HTTP 5xx. Honor server Retry-After and explicit time budgets, while retaining model, account and request identity. Never repeat the Prompt.
- Reconnect DNS and connection failures (curl 5/6/7) while observing the original Chat SID/AID. Certificate, account, cancellation and HTTP 4xx failures retain their existing refusal behavior.

## [0.25.20] - 2026-12-12

### Fixed

- Reconnect native Chat GET observation after TLS connection failures (`curl 35`) using the original SID/AID. Preserve the accepted turn and avoid repeating the Prompt or permanently fencing later requests after a recoverable observation failure.
- Cover fileless and attachment turns with regression tests that verify a single Prompt submission and successful same-session observation.

## [0.25.19] - 2026-12-12

### Fixed

- Recover an accepted fileless Chat turn after a WebChannel HTTP 400 using the native same-request recovery handshake. Preserve the original request UUID, conversation, prompt frame, model and thinking level; never switch to Task or create a replacement request UUID.
- Limit session recovery to one attempt with a known conversation identity. Account drift, changed reply identity, attachment turns and failed recovery preserve the original uncertain outcome instead of dispatching a fresh generation. Keep uncertain work protected from cleanup.
- Do not send End or terminate frames for accepted turns with an unverified outcome, including an interrupted recovery. Verified completed turns still close their final active channel.
- Tell supported HTTP clients not to retry accepted turns whose outcome remains unknown. Preserve their original error and existing replay fence instead of repeatedly resending an unrecoverable request.

## [0.25.18] - 2026-12-12

### Fixed

- Keep HTTP inference strictly in Chat mode. Native ProcessSession errors, completed failure replies and cooldowns preserve the selected model and original error instead of switching transport or re-dispatching the completed turn. Explicit SDK compatibility Chat disables Task mode locally; explicit MCP Task tools remain available.
- Make Cookie refresh transactional: verify fresh credentials and the existing account before atomic cache publication, preserve the previous cache on failure, and reject account drift. Add `refresh-cookies --stdin` for secure in-memory browser integration when local browser database access is denied.
- Expose `chat_only` and `automatic_transport_fallback` in gateway health diagnostics.
- Mark completed upstream failure replies with `x-should-retry: false` on HTTP errors, preserving the original status and message while preventing supported clients from repeatedly dispatching the failed request.

## [0.25.17] - 2026-12-11

### Fixed

- Protect HTTP Chat identities while turns are queued or generating, including the first observed upstream identity. Idle expiry and LRU eviction must preserve active chats and their existing per-chat serial locks; release verified results back to the normal idle-retention policy.
- Preserve accepted turns with uncertain outcomes under their original account instead of allowing background cleanup to delete them. Cleanup guards apply before deleting associated Task metadata as well as the conversation.
- Return the original recognized upstream generation-failure reply when retries are exhausted, rather than replacing it with a generic transient-error message. The requested model remains unchanged.
- Bind ProcessSession dispatch diagnostics to the selected model, thinking level, continuation state and first observed chat identity, without logging request text or credentials.

### Known limitations

- A prepared HTTP response that is never consumed conservatively retains its referenced chat. That persisted retention survives a gateway restart and requires explicit result verification before cleanup.

## [0.25.16] - 2026-12-11

### Fixed

- Preserve the original upstream 1095 message in HTTP and SSE errors, while retaining HTTP 429 and Retry-After. Remove the automatic model-switch suggestion; the selected model is unchanged.
- Serialize native Chat attachments with StreamGenerate's shared SDK lane, so another request's SDK close cannot interrupt a Hydrogen text upload. Fileless Hydrogen Chat retains its independent concurrency.

## [0.25.15] - 2026-12-11

### Fixed

- Remove implicit HTTP generation and first-content deadlines. `GEMINI_API_UPSTREAM_TIMEOUT=0` now consistently means uncapped generation; explicit positive budgets remain available. Queued requests also wait without a default time cutoff while the existing queue-size limit still applies.
- Reconnect temporary ProcessSession GET failures and empty polls using the original SID/AID. Preserve complete server Retry-After delays and skip replayed frames instead of submitting another prompt.
- Observe the original turn after a lost prompt-POST response. Unverified outcomes retain their owned chat and fence automatic retries of the same payload in the current gateway process.
- Preserve execution timeout errors and queue counters. Re-enter the serialized StreamGenerate lane if transport eligibility changes while a request waits for a slot.

## [0.25.14] - 2026-12-11

### Fixed

- Preserve oversized HTTP Chat system/history/tool context as a full UTF-8 `message.txt` attachment for every model, replacing Neon/Carbon truncation. Add native `processSession` text-file references with account/client/session checks, sticky continuation, identical Init/Prompt attachment bindings and one native batch submission.
- Keep the full context and attachments during `1095` retries. Unverified uploads or account changes stop dispatch instead of silently falling back; other attachment formats and existing generation fallbacks retain their routes.
- Match uploaded-file type to its transport: SDK multipart uses type 1, browser resumable uses type 3. Installed-wheel checks verified Carbon native Chat with a 110 KB system prompt and a real Read-tool round trip; Carbon/Neon HTTP checks read all markers from 276,093-byte inputs through fallback. Upstream timeouts/canned errors and `1095` remain possible.

## [0.25.13] - 2026-12-11

### Fixed

- Await full `ClientManager` initialization before reusing HTTP gateway clients. The SDK sets `_running` before its account/model RPCs finish, so the former shortcut could return a partially initialized client or hide initialization failure.
- Reacquire the current ready client before choosing the transport/cooldown lane. A cached connection closed by another request no longer incorrectly sends an eligible Hydrogen Chat request into a `StreamGenerate` 429 cooldown.

## [0.25.12] - 2026-12-11

### Fixed

- Prefer native `processSession` Chat for Hydrogen, Neon and Carbon in the HTTP gateway. Neon/Carbon previously defaulted to `StreamGenerate`, which returned upstream `1095` during local checks while native Chat succeeded. Explicit model allowlists, prompt byte limits and pre-emission fallback remain available.

## [0.25.11] - 2026-12-11

### Fixed

- Fixed Mac scheduled Task local-machine approval cards being skipped when the latest Web turn omits the card. The background AX path rechecks the account, waiting state, exact conversation and local tool card, verifies UI dismissal without claiming Task completion, and shares the existing AX lock without blocking Web polling. Native AX snapshots now preserve card-group context, local prompt text and truncation evidence.

## [0.25.10] - 2026-12-10

### Fixed

- Added a hard `45s` outer deadline (`GEMINI_CLIENT_INIT_TIMEOUT_SECONDS`, min `5s`) around `client.init()` in both `_initialize_generation()` and `_restore_browser_authentication()` (`src/client_manager.py`) so an upstream `status code 0` / stalled socket inside `gemini_webapi.client.init()` can never deadlock `_init_task`, block HTTP requests, stall `watch_web_task_approvals()`, or halt `cleanup_due_remote_chats()`.
- Bounded `_cleanup_if_due()` in `_sweep_loop()` with a `30s` timeout (`src/http_api.py`) so overdue temporary/sticky chats cannot accumulate behind a stalled sweep.

## [0.25.9] - 2026-12-08

### Performance

- Decoupled Web RPC Task approvals from Mac `Gemini.app` UI AX approvals in `watch_web_task_approvals()` (`src/services/web_task_approvals.py`): background Mac AX cards now execute asynchronously (deduplicated and lock-serialized) so Web/cloud confirmation cards approve immediately in 2–4 seconds instead of waiting behind 15–25s Mac AX walks.
- Parallelized subagent parent turn fetches and subagent card dispatch (`Semaphore(4)`), reduced Web RPC dispatch wait to `6s`, sped up watcher polling (`2s` active burst / `3s` active / `8s` idle), shortened Mac AX post-click verification waits (`0.6s`/`1.8s`), and skipped redundant background tab-restore AX walks by default (`GEMINI_MAC_APP_RESTORE_TAB=false`, opt-in via `true`).

## [0.25.8] - 2026-12-08

### Fixed

- Stopped Web RPC Task approvals (`_approve_web_task_browser`) from overwriting a conversation's selected model (e.g. `neon`, `carbon`, or `auto`) with hardcoded `"hydrogen"`: extracted the conversation's exact `model_id` from `turn[2][4]` in `src/infrastructure/rpc_parsers.py`, forwarded it through `fetch_task_progress_turn` (`src/services/web_context_transport.py`), and resolved the matching `AvailableModel` from `client._model_registry` in `src/services/web_task_approvals.py` before dispatching approval replies.

## [0.25.7] - 2026-12-08

### Fixed

- Restored Mac `Gemini.app` local-machine approval as the default on macOS (`GEMINI_TASK_MAC_APP_APPROVALS` defaults back to `true`, opt-out via `false`) because macOS local-machine tool cards require Mac-side approval in `Gemini.app`, while keeping cloud/web cards on the fast concurrent Web RPC path.
- Eliminated the 3 main Mac `Gemini.app` approval failure modes in `src/services/web_task_approvals.py`:
  - Combined window-title, sidebar-row, and approval-button lookup into a single AX walk (`_MAC_COMBINED_QUERY`) and verified active-tab identity before clicking so multi-task windows never misclick another chat's `Allow` button.
  - Released SQLite approval claims for bounded retry (up to 5 attempts with `8s` cooldown) when an AX click returns unverified and the exact same pending card is still active, eliminating permanent `dispatch_unverified` lockouts; also recognized `upstream_status` transitions to running/completed (`2`/`3`) as verified continuation and serialized concurrent Mac AX clicks via an event-loop lock.
  - Fixed `_run_cua_tool("list_windows")` falling through to `cua-driver` when native `AXWindows` returns an empty list for off-Space `Gemini.app` windows, and raised `_WATCHER_SCAN_TIMEOUT_SECONDS` to `120s`.

## [0.25.6] - 2026-12-08

### Fixed

- Fixed cross-platform Linux test ordering in `tests/test_web_task_approvals.py` (`test_local_machine_card_skips_web_rpc_and_approves_via_mac_gemini_app`) by setting `sys.platform = "darwin"` before asserting `local_app_required` when `GEMINI_TASK_MAC_APP_APPROVALS=true`.

## [0.25.5] - 2026-12-08

### Changed

- Routed all Task confirmation cards (including `local_machine` cards) through the faster, zero-GUI Web RPC approval path (`_approve_web_task_browser`, falling back to Web DOM only when no RPC option exists) by default, and paused Mac `Gemini.app` UI Accessibility auto-approvals (`GEMINI_TASK_MAC_APP_APPROVALS` now defaults to `false`, opt-in only) to eliminate 40s+ AX tree timeouts, cross-chat misclicks, and focus interference.
- Dispatched multiple concurrently pending Task approval cards in parallel (bounded concurrency of 4) in `WebTaskApprovalWatcher.scan()`, lowered per-card RPC dispatch wait to `12s`, treated `upstream_status` transitions to running/completed (`2`/`3`) as verified continuation, and exposed `mac_app_approvals_enabled` on `/health`.

## [0.25.4] - 2026-12-08

### Fixed

- Enabled instant zero-restart gateway self-healing in `_restore_browser_authentication()` (`src/client_manager.py`): when macOS `launchd` TCC blocks Chrome cookie reads (`BROWSER_COOKIE_ACCESS_DENIED`), short-circuit unchanged stale cache hashes (zero repeated Chrome/Google probes) and immediately reload fresher on-disk `.cli_browser_session.json` cookies written by `gemini-web-cli refresh-cookies` or any interactive CLI/MCP call.
- Kept Mac `Gemini.app` auth-fallback approval polling responsive (`5s` when actively approving cards, `10s` max idle backoff instead of `30s`) in `src/services/web_task_approvals.py`, and silenced benign macOS Keychain `rc=44` (`errSecItemNotFound`) warnings for uninstalled browsers in `src/cookie_manager.py`.
- Updated `gemini-web-mcp` and `gemini-assist` Skills to instruct agents to autonomously run `gemini-web-cli refresh-cookies` and retry once on `401` / `AUTH_REQUIRED` / `UNAUTHENTICATED` / `BROWSER_COOKIE_ACCESS_DENIED`.

## [0.25.3] - 2026-12-07

### Fixed

- Prevented the background Task approval watcher (`watch_web_task_approvals`) from calling `recover_client_connection()` / resetting the shared `GeminiClient` while live HTTP gateway requests are in flight, on transient `WebContextUnavailable` RPC hiccups, or repeatedly when macOS TCC blocks Chrome cookie reads (`BROWSER_COOKIE_ACCESS_DENIED`), eliminating mid-stream `"connection to Gemini was lost"` disruptions and truthful `/health` `auth_status: "expired"` reporting.
- Switched verified browser session cache tracking to SHA-256 content hashes in `src/client_manager.py` and updated `try_auto_refresh_auth()` in `src/services/resilience.py` to check and preserve fresher on-disk `.cli_browser_session.json` cookies before invalidation instead of deleting and rewriting stale bytes.
- Eliminated `cua-driver` orphan subprocess leaks on `asyncio.CancelledError`, added non-overlapping Mac AX scan serialization, tightened fallback probe timeouts (`8s`/`12s`, max 2 sidebar chats, `60s` outer deadline), and limited unauthenticated Mac App fallback to real auth failures (fixing repeated `TimeoutError` storms).
- Added secret-free diagnostic warnings in `src/cookie_manager.py` for Chrome file permission vs macOS Keychain lookup failures and returned an actionable HTTP `401` recovery hint in `src/http_api.py` when `BROWSER_COOKIE_ACCESS_DENIED` occurs.

## [0.25.2] - 2026-12-07

### Added

- Built-in zero-dependency native macOS Accessibility (`AXUIElement` via stdlib `ctypes` against `CoreFoundation` + `ApplicationServices`) backend (`src/infrastructure/macos_ax.py`) for Mac `Gemini.app` local-machine confirmation card auto-approval: eliminates any external `cua-driver` requirement for public macOS releases while retaining background `AXPress` (no focus steal), sidebar conversation switching/restoration, delete-dialog protection, and automatic fallback to optional `cua-driver` (configurable via `GEMINI_MAC_APP_AX_BACKEND=auto|native|cua-driver`, surfaced as `mac_app_ax_backend` in `/health`).
- One-command `gemini-web-cli refresh-cookies` subcommand to read fresh browser cookies from an authorized terminal, verify Gemini auth, and update the shared verified session cache for background `launchd` gateways.
- Side-effect-free `auth_status` (`ready` / `expired` / `uninitialized`) and `auth_reason` fields in `/health`.

### Fixed

- Defaulted the shared verified browser session cache path (`_verified_browser_session_cache_path()`) to `~/.local/state/gemini-web-mcp/cookies/.cli_browser_session.json` when `GEMINI_COOKIE_PATH` is unset, so any interactive `gemini-web-mcp` / `gemini-web-cli` session automatically refreshes the shared session snapshot for background gateways.
- Tracked rejected stale cache file signatures (`(mtime_ns, size)`) in `ClientManager` so a `launchd` gateway blocked by macOS Chrome TCC stops repeatedly reloading the same expired `.cli_browser_session.json` against Google `client.init()` while recovering immediately the instant the cache file is refreshed on disk.

## [0.25.1] - 2026-12-06

### Added

- HTTP gateway shareability & OpenAI/Anthropic ecosystem parity in `src/http_api.py` and `src/cli.py`: default CORS middleware (`GEMINI_API_CORS_ORIGINS`, default `*`, set `off` to disable) with exposed gateway headers for browser UIs (Cherry Studio, OpenWebUI, LobeChat, ChatBox), single-model lookup endpoint `GET /v1/models/{model_id}` (supporting both canonical IDs and short aliases), optional Bearer / `x-api-key` authentication via `GEMINI_GATEWAY_API_KEY` or `gemini-web-cli serve --api-key` (constant-time `hmac.compare_digest`, leaving `/health`, `/api/hello`, and `OPTIONS` accessible and zero-config when unset), enriched `/health` diagnostics (`client_initialized`, `process_session_max_prompt_bytes`, `auth_required`, `cors_origins`), and a copy-pasteable startup banner on `gemini-web-cli serve`.
- Configurable `/v1/processSession` inline prompt byte cap (`GEMINI_API_PS_MAX_PROMPT_BYTES`, default `160000`, `0` disables) so oversized prompts route straight to `StreamGenerate` without wasting a roundtrip.
- Ready-to-copy Local Anthropic / OpenAI HTTP Gateway quickstart sections in both `README.md` and `README.zh-CN.md`.

### Changed

- Narrowed default `/v1/processSession` Chat routing (`_DEFAULT_PS_MODELS`) to empirically verified `hydrogen` (tested stable up to `150 KB` in 5–7s), routing `neon` and `carbon` directly to `StreamGenerate` (`temporary=True` + `delete_task_metadata` cleanup) by default while keeping `neon`/`carbon` `/v1/processSession` opt-in via `GEMINI_API_PROCESS_SESSION_MODELS=hydrogen,neon[,carbon]`.
- Promoted canonical source-install references (`CANONICAL_GIT_SOURCE` in `scripts/release_metadata.py`, `README.md`, `README.zh-CN.md`, `docs/`, `examples/clients/`, and `.agents/skills/`) from the legacy `@codex/gemini-tools-polish-20261101` development branch to stable `@main` and removed stale "development / 开发版" labels.

### Fixed

- Expanded `_CANNED_REFUSAL_RE` in `src/http_api.py` to catch newly observed Google localized canned error replies (`"I'm having a hard time fulfilling your request..."`, `"我只是一个语言模型..."`, `"我只会生成文本..."`, `"I seem to be encountering an error..."`, `"I encountered an error doing what you asked..."`) before emission so retries and `StreamGenerate` fallback trigger cleanly instead of leaking generic error prose.
- Made `/health` read client initialization status without triggering side-effect browser cookie discovery when started unauthenticated.

## [0.25.0] - 2026-12-06

### Added

- Local Anthropic/OpenAI-compatible HTTP API gateway (`gemini-web-cli serve`) with native Gemini Web Temporary Chat enabled by default (`GEMINI_API_TEMPORARY_CHAT=1`, per-request `X-Gemini-Temporary: 0/1` override, surfaced in `/health` and `X-Gemini-Temporary-Chat`), 10-minute sliding prompt-cache sticky sessions (`600s` TTL, Anthropic `cache_creation_input_tokens`/`cache_read_input_tokens` and OpenAI `prompt_tokens_details.cached_tokens` usage reporting, `X-Request-Id`/`X-Gemini-Cache-TTL`/`X-RateLimit-*` headers), bounded concurrency + queue backpressure (`_ConcurrencyLimiter` returning Anthropic `529 overloaded_error` / OpenAI `429 rate_limit_error` + `Retry-After`), per-session locking before global slot acquisition, client tool-call XML bridge, generated media `/v1/media/{filename}` serving, SSE keepalives, and client warmup.
- Native Gemini Web `/v1/processSession` (WebChannel `VER=8` + Protobuf) streaming transport (`src/services/process_session_transport.py`) with `SAPISIDHASH` auth + `X-Server-Token` (`PI9WOb`) shell extraction, non-Task `4 Hydrogen` and `4 Neon` Chat routing across `low`/`medium`/`high` thinking levels (`GEMINI_API_PROCESS_SESSION=1`, configurable via `GEMINI_API_PROCESS_SESSION_MODELS`, surfaced in `/health` alongside `process_session_cooldowns`), WebChannel `AID=<last_seq>` long-poll reconnect across Google's 60s GET rotation, `first_content_timeout` fast stall watchdog (`35s` Hydrogen / `45s` Pro) + empty-stream detection, 1-try pre-emission fallback to `StreamGenerate` with per-model adaptive circuit-breaker (`2` consecutive failures -> `120s` per-model cooldown with half-open self-healing), multi-turn `field 72` continuation, and mandatory active cleanup of any server-assigned `c_...` IDs.
- Automatic background Task confirmation approval (`gemini-web-cli approve-tasks [--watch]` and persistent activation inside `gemini-web-cli serve`): `button[9]` post-click label support, multi-card and recursive subagent Task discovery, adaptive 5s active / 15s idle poll cadence, on-demand background `cua-driver` `AXPress` inside `/Applications/Gemini.app` for Mac local-machine cards (zero idle AX polling, VoiceOver shortcut labels, targeted sidebar switch + tab restoration, plus auth-independent Mac `Gemini.app` fallback whenever Web RPC cookies temporarily expire under `launchd` TCC denial), stdio MCP watcher yielding to a running local `18090` gateway, and exponential rate-limit backoff up to 300s.
- macOS Safari browser cookie fallback discovery and session cache protection (`try_auto_refresh_auth()` preserves `.cli_browser_session.json` across `launchd` Chrome TCC denials and blocks `RotateCookies` on browser sessions).
- Direct runtime dependency declarations for `starlette` and `uvicorn` in `pyproject.toml` and `scripts/dependency_contract.py`, parent-death orphan auto-exit in `server_lifespan`, automatic gateway LaunchAgent kickstart + `--refresh-mcp` recycling + inactive release pruning in `scripts/update_local_mcp.py`, and a 2-check gateway-restart grace period before stdio MCP watchers take over.

### Fixed

- Hardened `StreamGenerate` stability and `Unknown API error code: 1095` handling in `src/http_api.py`: paid-tier `no_hang_scope`, `message.txt` context spillover on Hydrogen paired with bounded inline compaction (`_fit_inline_prompt`, `180 KB` / `130 KB` on retry) on Neon/Carbon, single-flight Pro/`StreamGenerate` serialization with parallel Hydrogen in slot 2, serialized `_reinit_lock` preventing duplicate `client.init()` storms, `2s` backoff retry + `4s` in-lane pacing on first `1095` + `20s` `StreamGenerate` cooldown (`429 rate_limit_error`), model-aware upstream watchdog timeouts (`carbon` `90s`/`180s`, `neon` `60s`/`90s`/`120s`, `hydrogen` `45s`/`90s`), positional-safe `[cid, rid, rcid]` sticky metadata normalization (preventing Turn-4 HTTP 400 corruption), pre-emission retries on transient curl/SSL/stream/recovery-timeout/sticky-400 errors and short CN/EN canned refusals, and resilient `<tool_call>` XML parsing.
- Persistent `cleanup.sqlite3` registration (`observe_cleanup_frames` + sticky TTL scheduling + Task-aware `delete_task_metadata` in immediate `_cleanup_chat_ids()` and scoped `http_api:*` deferred cleanup without breaking single-dispatch MCP Task fencing), immediate cleanup of one-shot utility calls (`max_tokens <= 128` without tools), startup overdue drain, and 30s active background expiration sweeping.

## [0.24.10] - 2026-11-29

### Fixed

- Report domain failures from all unified tools as MCP tool errors with one actionable text reply. Pending operations and elapsed observation windows remain readable successes. Compatibility profiles retain their response contracts.

## [0.24.9] - 2026-11-29

### Changed

- Return a single readable reply from all eight unified MCP tools. Surface operation IDs, status, Task confirmation fields and artifact locators directly, while keeping typed evidence in `_meta.domain_result`. Long answers and report previews appear only once.

## [0.24.8] - 2026-11-29

### Fixed

- Return one answer from unified `ask-gemini` without a duplicate JSON result. Preserve typed errors, grounding, retention evidence, and session or operation handles. Omit Gemini's trailing suggestion cards and automatically cleaned chat IDs from the visible reply.

## [0.24.7] - 2026-11-29

### Changed

- Remove generation deadlines and public `timeout_seconds` options for Chat, file analysis, Task, Deep Research, and media. Old operation payloads keep their original handles.
- Return operation handles immediately by default for Notebook Chat, Task, Deep Research, image, video, and music in the unified surface. Optional result waits only observe the original operation.

## [0.24.6] - 2026-11-29

### Fixed

- Let unified `ask-gemini` chat, mixed-input, and session generation wait for the upstream response by default. Disable the MCP wait deadline, the SDK stream watchdog, and the HTTP stream cutoff for those requests. Explicit timeouts, connection setup, and Notebook background work keep their own limits.

## [0.24.5] - 2026-11-29

### Fixed

- Report `ask-gemini` timeouts as MCP tool errors and preserve the structured timeout result and diagnostic ID.
- Accept a 30–900 second `timeout_seconds` override for `ask-gemini`. Keep existing defaults, share a single generation deadline across eligible retries, and do not replay timed-out requests.

## [0.24.4] - 2026-11-29

### Fixed

- Protect Web media conversations until a local artifact is verified or an upstream rejection is confirmed. Read-back retry limits and stale workers preserve the original conversation. The cleanup guard also protects unresolved media with a legacy queued deletion.
- Pause automatic read-back when its retry cap is reached. Use the same operation ID to resume observation without repeating generation.

## [0.24.3] - 2026-11-28

### Fixed

- Separate request throttling and browser initialization cooldown from observed compute quota depletion. Honor explicit retry timing when available. If the cause is unconfirmed, suggest one delayed retry or an off-peak attempt.
- Retry the read-only quota check's initialization once after a known local cooldown. Report cached balances as cached. Recover pending media on its original operation handle.

## [0.24.2] - 2026-11-28

- Enforce advertised JSON Schema for inputs and structured outputs, including media wait limits, across the eight public MCP tools without changing legacy profiles.
- Exercise offline recovery for expired sessions and upstream rate limits, and pin the agent-skills-setup v0.11.1 migration contract.

## [0.24.1] - 2026-11-27

### Fixed

- Verify the installed unified CLI and current MCP stdio surface instead of invoking removed entrypoints and unsupported smoke flags.
- Keep browser auto-approval disabled during offline checks and prevent test doubles from stalling the asyncio event loop.

## [0.24.0] - 2026-11-27

### Changed

- Unified the package CLI surface to `gemini-web-mcp` (MCP server) and `gemini-web-cli` (account admin companion), retiring redundant legacy entrypoints (`gemini-mcp-function`, `gemini-mcp-account`, `gemini-mcp-server`, `gemini-mcp-assist`, `gemini-mcp-skill-server`, `gemini-mcp-onboarding`) from `[project.scripts]` and cleaning stale symlinks on deploy (`pyproject.toml`, `scripts/update_local_mcp.py`, `src/onboarding.py`, `src/surfaces/function.py`).
- Adopted 8 consistent verb-object tool names (`ask-gemini`, `generate-image`, `generate-video`, `generate-music`, `run-research`, `run-task`, `get-operation`, `check-quota`), merged `understand` into `ask-gemini` (`inputs` up to 16 local images/files/URLs/text, also attaching local files in multi-turn sessions), removed low-frequency `learning_mode`/`gem_id`/`operation_id` clutter from generation & chat tools, and added MCP `notifications/progress` heartbeats plus default waits to `run-research` & `run-task`.
- Added `check-quota` (`src/services/quota.py`) querying `GRPC.GET_USAGE_INFO` (`/usage`) to return exact 5-hour and weekly remaining/total credits, percentages, and reset timestamps, and surfaced the same 5h/weekly breakdown in `gemini_get_usage_limits` / `gemini-web-cli quotas`.
- Enabled automatic Task confirmation approval by default across both MCP-started and Web-created Tasks (`task_auto_approve_enabled()` / `web_task_approvals_enabled()` default `True`) and generalized interactive card recognition + Chrome DOM click fallback (`src/infrastructure/task_confirmation.py`, `src/services/web_task_approvals.py`, `src/data/task_card_approval.js`).

## [0.23.0] - 2026-11-26

### Changed

- Simplified `gemini-mcp-function` to 8 unprefixed, token-lean tools (`ask`, `understand`, `image`, `video`, `music`, `research`, `task`, `operation`), merging image generation/editing into `image` (`image_paths`/`source_operation_id`), merging operation status/result recovery into `operation` (`status_only`/`wait_seconds`), and removing hidden media engine parameters from tool schemas (`src/surfaces/catalogs.py`, `src/surfaces/function.py`, `src/surfaces/assist.py`, `src/tools/operations.py`, `src/tools/task_generation.py`).
- Aligned exposed LLM selectors strictly with live discovered Gemini 4 families (`hydrogen` default, `neon`, `carbon`, `auto`), set default `thinking_level` to `medium` (`low` / `medium` / `high`), allowed bare string paths/URLs/text in `understand`, and stripped autogenerated JSON Schema `"title"` keys when `strict_arguments=True` (`src/adapters/mcp_sdk.py`), cutting total tool+instructions footprint by ~49%.
- Made rate-limit reset guidance IDE-agnostic (`src/services/resilience.py`, `SKILL.md`) without hardcoding host-specific timer/slash commands, and cleaned legacy alias/engine marketing labels out of `gemini_list_models` (`src/tools/manage.py`) and skill docs.

### Fixed

- Fixed intermittent native music generation text-only / `CAPABILITY_UNAVAILABLE` failures by pinning native music browser runs to `low` thinking level, expanding refusal & text-blueprint regexes (`src/constants.py`, `src/data/native_media_browser.js`), fast-failing stalled text-only music turns with actionable retry hints (`src/services/media_jobs.py`, `src/services/operations.py`), and wiring mode-21 music companion options in `ThinkingLevelGeminiClient._media_companion_options` (`src/thinking_client.py`).

## [0.22.0] - 2026-11-25

### Changed

- Split the overloaded `gemini-mcp-function` surface into 10 single-purpose tools (`gemini_ask`, `gemini_understand`, `gemini_generate_image`, `gemini_edit_image`, `gemini_generate_video`, `gemini_generate_music`, `gemini_research`, `gemini_run_task`, `gemini_get_operation_status`, `gemini_get_operation_result`), removing monolithic `gemini_create_media` and moving mixed-input understanding out of `gemini_ask` (`src/surfaces/catalogs.py`, `src/surfaces/function.py`, `src/surfaces/assist.py`).
- Updated Gemini 4 routing and surface descriptions to current creative engines (**Nano Banana 2.1 / Nano Banana Pro** for image/edit, **Gemini Omni** for video, **Lyria 3.5** for music) with `pro` mapping to discovered `4 Neon` when legacy `gemini-pro` is absent (`src/thinking_client.py`, `src/tools/manage.py`, `src/server.py`, `src/tools/manifest_data.py`), and removed dead `omni_job=False` branches in `src/services/background.py`.
- Replaced fixed 2s result-wait polling in `OperationService.get_result` (`src/services/operations.py`) with adaptive `0.5s`/`1.0s`/`2.0s` local SQLite polling and removed duplicate ownership checks in `src/services/chat.py`.

### Added

- Added `src/services/resilience.py` with automatic single-retry recovery for pre-mutation transient network/transport blips, stateless generic generation failure notices, and silent expired-cookie browser refresh (`try_auto_refresh_auth`), wired into `ChatService`, `ResearchService`, and `execute_media_job`.
- Added persistent quota reset snapshots (`quota_reset_snapshots` in `src/infrastructure/model_policy_store.py`, populated in `ThinkingLevelGeminiClient.init`) and enriched `RATE_LIMITED` / `UPSTREAM_LIMIT_EXCEEDED` responses (`ClientRateLimited`, `result_from_exception`, `OperationService._operation_read_result`) with `reset_at`, `reset_timestamp`, `retry_after_seconds`, `quota_window`, and explicit scheduled-retry (`schedule` / `/schedule`) instructions.
- Added official prompting blueprints (`references/prompting_guides.md`) and updated `SKILL.md` for Nano Banana 2.1/Pro, Gemini Omni, and Lyria 3.5 with explicit no-sensitive-word-list / no-pre-interception rules and scheduled rate-limit auto-retry guidance.

## [0.21.0] - 2026-11-25

### Added

- Added companion zero-context-tax JSON CLI `gemini-web-cli` (`src/cli.py`, registered in `pyproject.toml` & `scripts/update_local_mcp.py`) covering `doctor`, `models`, `quotas`, `inventory`, `public-links`, `library`, `notebooks`, `gems`, `skills`, `scheduled`, `tasks`, `history`, `chats`, `preferences`, and `cleanup`, auto-loading unset defaults from `~/.gemini/config/mcp_config.json`.
- Added 18 canonical `music_genre` slugs (`auto`, `pop`, `hip_hop`, `rock`, `kpop`, `latin`, `electronic`, `rnb`, `country`, `afrobeats`, `reggae`, `jazz_blues`, `classical`, `folk`, `lofi`, `acoustic`, `cinematic`, `ambient`) across `gemini_create_media`, `gemini_generate_music`, native browser automation (`src/data/native_media_browser.js`, `src/infrastructure/native_media_browser.py`), and `music_options_error`.
- Added image `aspect_ratio` support (`16:9`, `9:16`, `1:1`, `4:3`, `3:4`), `gem_id` & `learning_mode` on `gemini_ask`, and `report_action` (`list_actions`, `webpage`, `infographic`, `quiz`, `flashcards`, `audio_overview`, `custom_app`) on `gemini_research`.
- Added `canvas=True` (including immersive document extraction on `candidate_data[30][0]`) and `guided_learning`/`guided` + `canvas` to `LEARNING_MODE_CONFIG` (`src/constants.py`, `src/thinking_client.py`, `src/surfaces/assist.py`).
- Added native headless Chrome Deep Research submission (`src/data/native_research_browser.js`, `src/infrastructure/native_research_browser.py`, wired in `src/services/research.py`) for Gemini 4 BotGuard compliance, plus Gemini 4 `resolve_deep_research_transport_model` mappings (`hydrogen`/`neon`/`carbon`).

### Fixed

- Fixed `create_gem()` (`src/services/gems.py`) to forward `""` instead of `None` when `description` is omitted, surfaced explicit `CAPABILITY_UNAVAILABLE` guidance on migrated Gemini 4 accounts where `/gems/create` redirects to Gemini Skills (`src/tools/manage.py`), and updated `gemini-web-cli` `_extract_domain_payload` (`src/cli.py`) to mark legacy `"❌ ..."` and `structured_content={"result": [...]}` error responses as `ok=False` with non-zero exit code.
- Enforced synchronous `INVALID_ARGUMENT` validation for reference-image 15s videos (`video_options_error(..., image_path=...)` in `src/services/media_generation.py`, `src/surfaces/function.py`, `src/services/background.py`) and added single-retry resilience on transient `is_generation_failure_reply` responses for stateless `request.files` turns (`src/services/chat.py`).
- Fixed detached `operation_worker` image save (`src/operation_worker.py` pre-init `GEMINI_PSID` + `notify=False`, `src/services/media_storage.py` in-memory `get_extra_cookies()` + bounded Keychain / `Network/Cookies` 403 fallback, and wired Gemini 4 `mode=14` `apply_image_companion_options` in `src/infrastructure/rpc_contracts.py` & `src/thinking_client.py`).
- Added fast-fail handling for `_ResearchPlanRejection` / canned Deep Research refusals (`UPSTREAM_REJECTED`), merged fresh `client.cookies` + post-confirm settle window in `src/services/research.py` & `src/infrastructure/native_research_browser.py`, stealth `--headless=new` launch + `Chrome/` UA override in `src/infrastructure/native_media_browser.py`, `"显示思路"`/`"Show thinking"` response-prefix stripping in `src/data/native_media_browser.js` & `src/data/native_research_browser.js`, `BardErrorInfo` rejection mapping (`1124..1195` -> `UPSTREAM_REJECTED`) in `src/services/managed_skill_transport.py` & `src/services/managed_skills.py`, generalized finite Gemini 4 music tool-unavailable prefixes (`"I cannot generate audio files directly right now, as the music generation tool is unavailable."`, `"I don't have a built-in music generation tool..."`, `"No audio generation tool is currently active..."`) & dedicated Veo high-traffic `video_capacity` -> `UPSTREAM_LIMIT_EXCEEDED` routing (`src/constants.py`, `src/data/native_media_browser.js`, `src/services/media_jobs.py`), Gemini 4 music genre companion option IDs (`44..57, 68` in `src/infrastructure/rpc_contracts.py`), and specific failure messages in `_operation_read_result` (`src/services/operations.py`).
- Separated `_MAX_MEDIA_ARTIFACT_POLLS` (`image`: 4, `music`: 12, `video`: 15) from `_STATIC_FAILURE_PHASES` and removed unconditional `partial` cleanup on `media_resume` in `src/operation_worker.py` so long-running music/video generations are not deleted before completion.
- Updated `native_media_browser.js` and `native_media_browser.py`: added direct `media_tool` check in `open_tools_for` before hovering `more`, expanded `editors()` placeholders (`问问 Gemini`, `描述视频`, `描述要创作的音乐`, `描述任务`, `[role="textbox"]`), added fast `INVALID_ARGUMENT` rejection for disabled video controls (`video_option_target_disabled` / `video_option_menu_disabled`), relaxed `hasMusicControls()` to not require `Genre`/`流派` button presence, and forwarded signal messages into `NativeMediaObservation.error_message` / `NativeMediaGenerationError`.
- Added `_recover_exact_chat_response()` in `src/services/media_jobs.py` to recover missing `rid`/`rcid` from single-turn `read_chat(cid, limit=10)` before reporting `media_identity_incomplete`.
- Added `__Secure-OSID`, `S`, `SNID` cookie handling (`src/cookie_manager.py`), cache clearing when `GEMINI_COOKIE_PATH` is explicitly configured, and one-shot browser cookie hot-reload in `ClientManager.initialize()` (`src/client_manager.py`).
- Raised `MAX_RESULT_WAIT_SECONDS` to `300` with modality-aware `wait_seconds` defaults (`120` image, `240` music, `300` video, `0` immediate) on `gemini_create_media`, and disabled paid `gemini-omni-1.2-flash` (`GEMINI_API_KEY`) route by default with `INVALID_ARGUMENT`.
- Hardened `init_startup_infrastructure()` (`src/client_wrapper.py`) to tolerate `ClientRateLimited` on startup without crashing MCP servers, wrapped `gemini_account_inventory` (`src/tools/manage.py`) with structured `exception_text` error responses, and hardened `gemini-web-cli` (`src/cli.py`) with stdout->stderr isolation, SDK wrapper unwrapping, and a 900s `.cli_browser_session.json` session cache.

## [0.20.8] - 2026-11-23

### Fixed

- Released `cleanup_protected` and finalized remote chat deletion at worker retirement (`src/operation_worker.py`) for non-retained terminal failed/cancelled/unavailable media operations, unrecoverable `media_identity_incomplete` partials, and exhausted `media_resume` partials while preserving `retain_chat`, `RATE_LIMITED`, and fresh recoverable partial protection.
- Updated `repair_operation_cleanup` (`src/services/background.py`) to release stale protected `partial` and dead `running` media rows past the 1800s recovery TTL and expedite overdue unprotected `PENDING` cleanup rows (such as `WORKER_START_FAILED`), healing stuck `media_job:in_progress` backlogs on subsequent drain ticks.
- Hardened `CleanupStore.schedule` (`src/infrastructure/cleanup_store.py`) to tighten earlier `delete_at` deadlines on non-leased pending rows via `ON CONFLICT DO UPDATE` without pushing deadlines later or overriding `retained`/`completed`/leased rows, and prevented double-incrementing `attempts` per failed cycle.
- Extended per-account `_media_account_lock` (`src/services/media_jobs.py`) to serialize concurrent `"image"` generation alongside `"video"` and `"music"`, removing the need for external caller-side file locks during parallel batch runs.
- Added checkpoint identity fallback in `media_jobs._save_response` when a response carries verified media but drops trailing metadata (preserving strict rejection checks for text-only replies), and added bounded transient `OSError`/`ConnectionError` readback retry in `recover_media_job` (keeping `asyncio.TimeoutError` and single-shot `None`/mismatch semantics intact).
- Ensured SDK retry suppression (`current_retry=0`) in `src/services/media_generation.py` whenever CID observation/checkpointing is active to avoid duplicate stray conversations.
- Enabled SQLite WAL mode + 30s busy timeout and added `OperationStore.reap_stale_workers` (`src/infrastructure/operation_store.py`, `src/services/operations.py`), plus thread-safe `BoundedSemaphore(2)` and race-free `os.environ.copy()` worker dispatch in `src/services/background.py`.

## [0.20.7] - 2026-11-22

### Fixed

- Recognized the narrowly observed Chinese program-limitation refusal notice in both service and native browser signals so exact completed-empty video replies finalize as `UPSTREAM_REJECTED` instead of remaining indefinitely pending, while preserving reply/account/lease fences and unknown/pending/URI/media guards.

## [0.20.6] - 2026-11-22

### Fixed

- Verified unique model/thinking menu rows and closed/open transitions, allowing one exact stale reset while blocking unknown shapes, dialogs, and visible panels; re-select media tools only on positive `tool_unselected` evidence.
- Bounded empty-editor refocus and pre-submit native reopen to one guarded attempt under the original browser deadline (`submitted is False`, no observed reply identity or media, unchanged owner, at least 60s remaining), never retrying after Send or upstream rejection.
- Kept Low/medium/high thinking levels explicit and preserved native Web `standard` defaults without automatic High-to-Low downgrade.
- Required strict completed-empty exact-turn evidence before classifying generic failures as `UPSTREAM_REJECTED` and releasing cleanup protection.
- Included documentation JSON sidecars in source distributions so bundled verification-report links resolve.
- Retired owned worker leases in the `finally` path even when cancelled heartbeats fail or cleanup-proof reads raise.

## [0.20.5] - 2026-11-22

### Fixed

- Classified known NoTool notices, complete ABC-score fallbacks, and verified technical error cards only with exact completed replies and strict empty-media evidence, protecting quoted/code refusal examples from premature DOM signals.
- Stopped local observation once exact terminal proof is available without cancelling or replaying remote generation, preserving handles, owner bindings, and build identities through recovery.
- Reconciled verified owned Web cleanup with original-snapshot CAS before dispatch, worker observation, or recovery while excluding protected, retained, foreign-account, and API operations.

## [0.20.4] - 2026-11-22

### Fixed

- Preserved actual browser Cookie attributes instead of forcing every Cookie `HttpOnly`, and forwarded completed Google-verification Cookies only for the exact allowed root domain/path, non-expired value, and authenticated owner.
- Classified HTTP 429 responses as `RATE_LIMITED` with media-scoped quiet backoff, surfacing swallowed media readback limits without adding automatic SDK retries.
- Bounded read-only authentication network retries by the original candidate deadline and isolated worker SDK Cookie caches from parent/user caches.

## [0.20.3] - 2026-11-22

### Fixed

- Routed native Web music and video generation through the real browser composer / ProcessSession workflow, preserving the original user prompt and verifying model/options before one Send while keeping explicit SDK, image, and paid API paths separate.
- Preserved optional `music_duration` (`short` / `standard`) and `music_vocals` (`instrumental` / `vocals` / `auto`) controls, leaving Web defaults untouched when unspecified and rejecting unsupported controls on explicit SDK transport before dispatch.
- Verified single local video reference attachments before Send and reused one protected operation across inline waiting, opaque filenames, original-handle recovery, and verified local saves.
- Rechecked captured account identity after awaited reads before checkpointing reply metadata and retained the artifact-first canonical cleanup contract.

## [0.20.2] - 2026-11-22

### Fixed

- Supported reading both historical PBKDF2 and current SHA-256 account scopes when derived from the same authenticated credential, failing closed on ambiguous or cross-account claims without rewriting existing SQLite ledgers.
- Preserved stored ownership, cleanup leases, retained protection, browser-action deduplication, and schedule guards across account-hash formats.

## [0.20.1] - 2026-11-22

### Fixed

- Resolved current-account Hydrogen, Neon, and Carbon model selectors from the account registry and verified plan, keeping explicit selectors intact and refusing unavailable legacy or ambiguous matches across distinct Chat, Task, and media gates.
- Aligned SDK image/video/music modes and provider-declared companion choices (including Web video duration, aspect ratio, and format) with observed frontend contracts.
- Persisted actual Task selectors independently of requested labels and classified initialization errors without weakening worker/account fences.

## [0.20.0] - 2026-11-20

### Added

- Added background Task approval visibility and opt-in one-time permission grant submission for MCP-owned Tasks (with separate opt-in for website-created Tasks).
- Added exact-match preapproved Google Tasks deletion card authorization with persistent claim deduplication.

## [0.19.0] - 2026-11-20

### Added

- Accepted ordered local `image_paths` references for background image creation and editing.
- Added follow-up image editing from earlier verified operations via `source_operation_id` and `source_artifact_id`, recording source lineage.

### Fixed

- Re-verified source image identity, account ownership, saved bytes, and decoding before upload, preserving lineage across restarts and source-chat cleanup.

## [0.18.0] - 2026-11-20

### Changed

- Streamlined default `gemini-mcp-function` and `gemini-mcp-account` entrypoints to six focused tools each, retaining the prior 17-tool catalogs under explicit `function-full` and `account-full` profiles.
- Consolidated ordinary chat, typed inputs, and session turns under `gemini_ask`, and background image/edit/video/music submission under `gemini_create_media`.
- Bounded default account Task reads to list/get/progress and placed verified Notebook chat moves in `gemini_manage_chat`.

### Fixed

- Rejected undeclared tool arguments before dispatch while preserving text and structured MCP result compatibility.

## [0.17.8] - 2026-11-13

### Docs

- Added `llms.txt` and generative engine FAQ sections for AI discovery (`6702644`).
- Clarified remote chat retention defaults and session max-age behavior across documentation (`10760d1`).

## [0.17.7] - 2026-11-06

### Fixed

- Bounded session sends and automatic exact-turn recovery under a single shared 300-second deadline, preserving pending turns for later recovery when the budget expires (`bbf8652`).

## [0.17.6] - 2026-11-06

### Fixed

- Returned typed upstream rejections when Chat, search, or understanding yields an exact recognized generation failure notice while avoiding false positives on quoted notices (`4e0becd`).

## [0.17.5] - 2026-11-06

### Fixed

- Bounded single-session reset waits for in-flight sends to 30 seconds while keeping the original session and pending cleanup recoverable on timeout (`4e0becd`).

## [0.17.4] - 2026-11-06

### Fixed

- Decoded saved image bytes before reporting verified artifacts and checked the optional image decoder before upstream initialization (`4e0becd`).

## [0.17.3] - 2026-11-06

### Fixed

- Preserved discovered model selectors when encoding thinking levels across supported SDK capacity layouts and kept body/header thinking selection aligned (`19b4245`).

## [0.17.2] - 2026-11-06

### Changed

- Avoided redundant write locks on initialized operation databases and redundant report re-verification during uninterrupted reads (`0548968`).

## [0.17.1] - 2026-11-06

### Fixed

- Verified exact conversation deletion for the originating account (including Notebook chats omitted from ordinary history lists) and required independent Task-goal absence while respecting associated schedules (`00d7c42`, `fa1e852`).
- Ended Task pagination cleanly at an empty final cursor and returned usable Task entries alongside unaddressable-entry counts (`4cbffc6`).

## [0.17.0] - 2026-11-06

### Added

- Added opt-in explicit API-backed **Gemini Omni 1.2 Flash** video generation via `GEMINI_API_KEY` and the Interactions API (3–15s duration, restart-safe retrieval, verified MP4 output, and automatic interaction cleanup) (`bbf8652`).

### Changed

- Extended Gemini account tools and trimmed MCP payload verbosity (`f395991`).
- Kept Cookie-authenticated video on Gemini Web's native Create video route and reported transport/backend separately (`bbf8652`).

## [0.16.0] - 2026-11-01

### Added

- Saved exact completed Task and Notebook Chat answers and verified Task attachments before scheduling owned-chat cleanup (`d71736d`).
- Added Task browser previews and frame-bound one-shot browser input with idle/shutdown connection cleanup, plus native Task schedules and persistent browser/action preferences (`d71736d`).

### Fixed

- Recovered original Tasks and saved answers across process restarts while keeping uncertain work protected (`d71736d`).

## [0.15.5] - 2026-10-28

### Changed

- Consolidated server startup lifecycle and Cookie infrastructure initialization across entrypoints and extracted shared tool-registry helpers (`2ccf447`, `762b4ba`, `a02d987`).

## [0.15.4] - 2026-10-28

### Fixed

- Added cross-platform browser credential discovery across macOS, Windows, and Linux with preferred-browser priority and fallback (`cf8dcb5`).

## [0.15.3] - 2026-10-24

### Fixed

- Auto-initialized `CookieManager` and browser Cookie discovery on compact `skill_server` startup (`ee722c7`).

## [0.15.2] - 2026-10-24

### Changed

- Layered tool surfaces and scoped infrastructure/management tool registration to requested profiles (`dac5aba`).

## [0.15.1] - 2026-10-18

### Fixed

- Aligned public-link listing and native Remy schedule read-back with observed RPC shapes (`da76156`).
- Resolved agent instruction and skill conflict markers and deduplicated skill discovery aliases (`3dafa0f`, `02b17f0`).

## [0.15.0] - 2026-10-18

### Added

- Added native Gemini account workflows: Notebook CRUD/sources, Remy schedules (six recurrences), native Skill management with ZIP import, Canvas creation/versions/export/replacement, Library asset reads/removal, public-link CRUD, typed Drive/Photos/NotebookLM references, and exact chat rename/pin/unpin (`e7b5f8f`).

### Fixed

- Verified account writes against exact targets and rejected incomplete inventories as proof of empty state or deletion (`e7b5f8f`).

## [0.14.4] - 2026-10-18

### Fixed

- Made cleanup-lease heartbeat regression tests deterministic using persisted lease renewal and controlled time advancement (`5868296`).

## [0.14.3] - 2026-10-17

### Fixed

- Retained unfinished media sources when history text reported completion without a matching media card, preserving queued/partial artifact locators (`04b319e`).

## [0.14.2] - 2026-10-17

### Fixed

- Persisted requested output filenames across interrupted operations and declared local save / source cleanup effects in Create and Research annotations (`f6ab22c`).

## [0.14.1] - 2026-10-03

### Fixed

- Bounded concurrent first-time SQLite initialization retries under a single three-second busy budget (`2b497ec`).

## [0.14.0] - 2026-10-03

### Added

- Added focused Create and Account entrypoints with typed results and durable metadata-only SQLite operations (opaque handles, idempotency keys, claims, renewable leases, cancellation, and verified artifact locators) (`576e573`).

### Fixed

- Preserved original operation identity across interrupted calls and restarts (`576e573`).

## [0.13.1] - 2026-10-02

### Fixed

- Retained observed source conversation IDs across SDK failure/rollback and normalized media failure categories without leaking arbitrary SDK prose (`985e8f8`).

## [0.13.0] - 2026-10-02

### Changed

- Aligned native image and music generation with observed Web composer modes, sharing primary and compact generation paths and saving verified local artifacts by default (`dd5780b`, `ce21e6e`).

### Fixed

- Validated output modality, byte integrity, image decoding, and audio/video streams; derived MIME/filenames from real output and prevented hidden SDK replays (`dd5780b`).

## [0.12.3] - 2026-08-23

### Fixed

- Required per-input reply acknowledgment before marking mixed understanding inputs as analyzed, skipping empty files and preserving inline spacing (`bad80ed`).

## [0.12.2] - 2026-08-23

### Changed

- Consolidated Doctor diagnostics and split management registration, compact history, Research execution, and creation result handling into shared services (`fb11c58`, `0cf9601`).

## [0.12.1] - 2026-08-23

### Fixed

- Supported SDK `READ_CHAT` / `LIST_CONVERSATION_TURNS` enum layouts and hardened source URL filtering and deduplication (`f43df2d`, `41da032`).

## [0.12.0] - 2026-08-23

*(Corresponds to tagged release `v0.2.1` on 2026-08-23; see [docs/version-history.md](docs/version-history.md#021---2026-08-23).)*

### Added

- Introduced focused `gemini-mcp-assist` surface (Ask, grounded search, image/screenshot understanding, up to 16 mixed typed inputs, and asynchronous Deep Research) plus the standalone `gemini-assist` Skill (`fcc4493`, `05167db`).

## [0.11.3] - 2026-08-13

*(Corresponds to tagged release `v0.2.0` on 2026-08-13; see [docs/version-history.md](docs/version-history.md).)*

### Fixed

- Hardened Research source-host URL parsing to match exact Google asset hostnames (`f0c738c`).

## [0.11.2] - 2026-08-13

### Fixed

- Packaged AGPL-3.0-only license metadata/text in wheel and source distributions and enforced package/Skill/banner version consistency (`e090cf6`, `4341253`).

## [0.11.1] - 2026-08-09

### Fixed

- Bounded macOS browser credential lookups to prevent Keychain prompts during offline checks and required positive read-back for deletion (`f6819ee`).

## [0.11.0] - 2026-08-03

### Added

- Added credential-free `gemini-mcp-onboarding`, four client configuration examples, opt-in live compatibility canary with sanitized reports, and CI wheel/sdist/Skill/license verification (`50c5a31`, `a73db59`).

## [0.10.0] - 2026-08-03

### Changed

- Migrated from FastMCP to a project-owned adapter over official MCP Python SDK v2 (`mcp>=2,<3`) with `outputSchema`, `structuredContent`, and modern (`2026-07-28`) + legacy (`2025-11-25`) protocol negotiation (`957b811`).

## [0.9.2] - 2026-08-03

### Fixed

- Aligned compatibility text error-code prefixes with attached typed failures and exported the shared failure renderer (`12119d0`, `de93849`).

## [0.9.1] - 2026-08-03

### Changed

- Shared conversation retention metadata and cleanup state across primary and compact chat/session paths (`a68eafd`).

## [0.9.0] - 2026-08-02

### Added

- Introduced typed domain results/errors, stable artifact identities, and centralized evidence-backed management RPC contracts and parsers (`f08649b`, `e814246`, `60e257f`).

## [0.8.0] - 2026-08-02

### Fixed

- Shared asynchronous client initialization across callers with cancellation isolation, opaque session handles, serialized sends, and separate single vs. all-session reset (`19aea1a`, `fd40357`).

## [0.7.1] - 2026-08-01

### Fixed

- Capped legacy FastMCP dependency at `mcp<2` ahead of the SDK v2 migration and aligned runtime version banners (`28681e7`).

## [0.7.0] - 2026-07-18

### Changed

- Split compact-server account, schedule, session, and Research handlers and aligned Skills with progressive-disclosure conventions (`573edde`).

### Fixed

- Protected client and Prompt manager initialization with locks and expanded lifecycle regression tests (`573edde`).

## [0.6.1] - 2026-07-04

### Added

- Added unified release packaging for wheel, source distribution, and standalone Skill ZIP (`ad3177f`).

## [0.6.0] - 2026-07-04

### Added

- Added the public runtime Skill directory, GitHub installation guide, and consistency checks (`20a44ea`).

## [0.5.1] - 2026-07-04

### Fixed

- Validated local attachments before dispatch, scheduled compact-path cleanup, and preserved omitted fields during partial Gem updates (`9162126`).

## [0.5.0] - 2026-07-04

### Added

- Added native Notebook listing and verified chat moves, daily scheduled actions (separate read/admin profiles), multi-source history, and Research report-derived content workflows (`7ead82c`).

## [0.4.0] - 2026-06-27

### Added

- Added history search/read/export, account inventory with bounded pagination, browser profile selection, Doctor diagnostics, dry-run cleanup, and MCP privacy/mutation annotations (`1b3d017`, `f949c3c`).

## [0.3.0] - 2026-05-23

*(Local scope milestone; distinct from the published mainline `v0.3.0` GitHub release of 2026-11-22 archived in [docs/version-history.md](docs/version-history.md#030---2026-11-22).)*

### Changed

- Made `core` the default profile, kept local Prompt management opt-in, aligned model aliases and image/music routing with Gemini Web, and separated thinking from model selection (`e1da89c`).

### Removed

- Removed the low-value feature enumeration tool (`e1da89c`).

## [0.2.2] - 2026-05-17

*(Local scope milestone; distinct from tagged release `v0.2.2` on 2026-10-25 archived in [docs/version-history.md](docs/version-history.md#022---2026-10-25).)*

### Fixed

- Deduplicated requested tool-group expansion and validated file paths/URLs locally before remote client initialization (`c2c2f53`).

## [0.2.1] - 2026-05-10

### Fixed

- Corrected early Pro model selector/capacity settings and restored the `image` module import compatibility alias (`d6ad449`).

## [0.2.0] - 2026-05-05

### Added

- Modularized chat/session, media, file/URL analysis, Deep Research, and management server entrypoints (`c17eed6`, `47f9c57`).

## [0.1.0] - 2026-05-05

### Added

- Initial `gemini-web-mcp` package scaffold, basic Gemini Web authentication, and conversation tools (`2ee01c7`, `323d738`).
