# Changelog

The development history below uses focused `0.x` iterations. The `0.1.x`–`0.19.x` history was reconstructed on 2026-11-20; the `0.20.1`–`0.20.6` correction groups were assigned on 2026-11-22 to this same local working tree. They are scope milestones, not evidence of six historical commits, packages or releases. Original tags and published versions, including mainline `v0.3.0`, remain in the [version archive](version-history.md).

Each minor iteration introduces a workflow; patch iterations group related corrections. Dates on local milestones record the reconstruction or work snapshot, not a publication date. New uncompleted work stays in `Unreleased`. This follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) without inventing release history.

## [Unreleased]

## [0.25.41] - 2027-01-01

### Fixed
- **Shutdown Deadline Test Seam**: Patched `gemini_web_core.client_wrapper_lifespan._await_shutdown_step` and `asyncio` directly in `tests/test_cleanup_runtime.py` to match the split `gemini-web-core >= 0.1.32` lifespan module.

## [0.25.40] - 2027-01-01

### Fixed
- **Task Continuation Recovery & Pre-Dispatch Failures**: Recover continuation turns after `task_input`, bound incomplete-identity polling, and mark pre-dispatch auth/config initialization failures (`task_initialize_failed`) as terminal `failed` instead of stalled `partial`.
- **Cleanup, Checkpoint & Finite-Duration Hardening**: Expand uncollected non-retained cleanup coverage (`gemini_run_task` and stale non-retained chats), enforce finite duration guards (`math.isfinite`) on media/timeout probes, deduplicate chat operations, and port `dev-2026-12-15` task checkpoint and worker shutdown (`SIGTERM`/`SIGINT`) hardening.
- **Boundary, Security & Stability**: Centralize `mcp` SDK imports behind `src/adapters/mcp_sdk.py` with downward-layer AST enforcement, harden atomic research artifact writes/fsync and account-mismatch scrubbing, and deflake expired remote chat cleanup tests.

### Changed
- **Fine-Grained Modularization**: Refactored all 166 Python source files across `src/` (services, infrastructure, domain, tools, surfaces, skill server, CLI) into cohesive single-responsibility modules (`<= 450L` per file, 0 circular imports) while preserving 100% public exports, MCP tool contracts, and monkeypatch seams under strict `mypy` and `ruff`.

## [0.25.39] - 2026-12-20

### Added
- **Multi-Channel Distribution Manifests**: Added Claude Code Plugin Marketplace manifests (`.claude-plugin/marketplace.json`, `.claude-plugin/plugin.json`, `.claude-plugin/icon.png`, `.mcp.json`), Official MCP Registry `server.json`, updated `smithery.yaml`, and automated version-consistency checks in `scripts/release_metadata.py`.

### Fixed
- **Deep Research DOM & Terminal-State Handling**: Synced `src/data/native_research_browser.js` with Gemini Web's updated composer/plan DOM (Chinese/English model aliases and dedicated immersive progress detection so Chrome confirms `"Start research"` cleanly) and preserved `timed_out`/`cancelled` terminal states when `upstream_chat_id` is absent.
- **Uncollected One-Shot Task Cleanup**: Released `cleanup_protected` after 24h for uncollected expired `retain_chat=False` `gemini_run_task` operations while preserving scheduled and retained chats.
- **ClawHub Skill Security Hygiene**: Clarified explicit user authorization for browser cookie refresh, manual confirmation controls (`GEMINI_TASK_AUTO_APPROVE=false`), pinned release tag guidance, and safe prompt-clarity wording in `.agents/skills/gemini-web-mcp`.

## [0.25.38] - 2026-12-20

### Fixed
- **MCP SDK 2.4.0 Compatibility**: Updated `_compact_content_output` title-insensitive `$defs` matching and regenerated `tests/fixtures/mcp_v2_tool_contract.json` for `mcp>=2.4.0`.
- **Compact `skill_server` Reload Isolation & Mypy Cleanliness**: Bound `owner_mod` across all exported handlers/helpers/`PromptManager`/`_chat_service`, fixed all 49 `mypy src scripts` errors, and removed stale pre-split `uv.lock` (clearing 43 Dependabot alerts on `pillow==12.3.0`).

### Changed
- **Modular Splitting**: Split `src/skill_server_handlers.py` into `skill_server_account.py`, `skill_server_media.py`, and `skill_server_handlers.py`, and extracted `src/tools/research_artifacts.py` from `src/tools/research.py`.

## [0.25.37] - 2026-12-19

### Changed
- Adapt MCP surfaces, default model routing, v2 tool contract, runtime Skills, and documentation to **Gemini 4 Helium** (`56fdd199312815e2`, replacing Hydrogen on 2026-12-19) while preserving legacy `hydrogen` / `gemini-4-hydrogen` / `氢` alias compatibility and Web-only media documentation.
- Align `gemini-web-core>=0.1.22,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.22"`).

## [0.25.36] - 2026-12-18

### Added
- Support up to 5 reference photos (`image_paths`) and uploaded video editing/remix (`video_path`) for **Gemini Omni** video generation across `generate-video`, `gemini_generate_video`, `gemini_generate_media`, `skill_server.create`, `native_media_generation`, and `native_media_browser` (`js`/`py`).
- Support Photo-to-Music (`image_path`) for **Lyria 3.5** music generation across `generate-music`, `gemini_generate_music`, `gemini_generate_media`, `skill_server.create`, and the native music composer.

### Fixed
- Enforce live Gemini Web `PI8Ctf` video-upload companion stripping (`video_path` rejects `duration_seconds`, `aspect_ratio`, `output_format`, and mixing with `image_path`/`image_paths`) and keep reference-image video generation constrained to `duration_seconds=10`.
- Accept verified `image/gif` artifacts and `AnimatedGeneratedImage` items under `media_type="video"` in `media_storage.py` and detect Video GIF `<img>` elements in `native_media_browser.js`.
- Update stale tool descriptions from Nano Banana 2 / Veo 3.1 to **Nano Banana 3** (images) and **Gemini Omni** (videos), and align `gemini-web-core>=0.1.18,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.18"`).

## [0.25.35] - 2026-12-18

### Added
- Expose Gemini Web image `resolution` (`"1K"` or `"2K"`, companion group `23`, options `80`/`81`) across `generate-image`, `gemini_generate_image`, `gemini_edit_image`, `gemini_generate_media`, and `skill_server` `create`/`edit`.
- Expand `aspect_ratio` on `gemini_generate_media` and `skill_server` `create`/`edit` to cover all 5 observed Web image ratios (`"16:9"`, `"9:16"`, `"1:1"`, `"4:3"`, `"3:4"`).

### Fixed
- Enforce live Gemini Web `otAQ7b` GIF mutual-exclusion rules: Image GIF (`64`) rejects `resolution` and non-`16:9`/`9:16` aspect ratios; Video GIF (`66`) rejects `duration_seconds` and skips the disabled duration chip in `native_media_browser.py` / `native_media_browser.js`.
- Accept animated `image/gif` responses in `media_storage.py` for Video GIF mode (`format_code=1`) and `"gif"` saved artifact keys.
- Align `gemini-web-core>=0.1.17,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.17"`).

## [0.25.34] - 2026-12-18

### Removed

- Remove all official Gemini API (`generativelanguage.googleapis.com` / `gemini_api_models`) additions introduced in `0.25.33`, including `gemini-nano-banana-3` / `lyria-4` routing, `OfficialApiMediaError` / `is_official_api_media_request` / `official_api_media_error` / `generate_official_api_media_response`, and the "Official Gemini API Models" section in `gemini_list_models`, keeping `gemini-web-mcp` focused on reverse-engineered Gemini Web features (Web GIF `output_format`, `music_genre` parity, `auto` Deep Research resolution, and Web model listing with the retired `argon` → `carbon` note).

### Changed

- Align `gemini-web-core>=0.1.16,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.16"`).

## [0.25.33] - 2026-12-17

### Added

- Expose optional `output_format` (`"image"`/`"gif"` for images, `"video"`/`"gif"` for videos) across `generate-image`, `gemini_generate_image`, `gemini_edit_image`, `generate-video`, `gemini_generate_video`, `gemini_generate_media`, and compact `create`, with validation and signature-safe forwarding to `image_generation_scope(...)`, `video_generation_scope(...)`, and the native video composer.
- Add `music_genre` parity to compact `skill_server.create`, `gemini_generate_media`, and `gemini_generate_music`.
- Append the Dec 2026 "Official Gemini API Models (Dec 2026, opt-in via GEMINI_API_KEY)" catalog section from `gemini_web_core.services.gemini_api_models.list_gemini_api_models()` to `gemini_list_models`, while documenting that retired `argon` migrates to `carbon`.
- Route explicit opt-in `model="gemini-nano-banana-3"` / `"nano-banana-3"` (image) and `model="lyria-4"` (music) requests via `resolve_media_request()` with a fail-closed `GEMINI_API_KEY` guard (`AUTH_REQUIRED` when unset) and existing verified local artifact storage (`_save_generated_media`).

### Changed

- Align `gemini-web-core>=0.1.15,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.15"`).
- Add `auto` / `gemini-自动` discovered-registry family matching in `resolve_deep_research_transport_model` while keeping legacy `argon` behavior intact.

## [0.25.32] - 2026-12-17

### Fixed

- Align `gemini-web-core>=0.1.14,<0.2` across `pyproject.toml`, `scripts/dependency_contract.py`, and `compatibility/upstream-matrix.json` (`fixture_verified: "0.1.14"`).
- Harden `auto_approve_task_input` to fail closed on Mac-attached conversations: check `store.is_mac_attached_chat(...)` (failing closed on exceptions), bound `fetch_recent_task_turns(..., limit=20)` with `await_before_deadline(..., timeout=TASK_INPUT_READ_SECONDS)`, fail closed on exceptions or empty history, re-verify `operation_account_matches(record)` after the await, and remove unreachable `ImportError` compatibility shims.
- Prevent `run_native_research_browser` from reporting `state="started", confirmed=True` on a post-confirm `TimeoutError`; return `state="unverified", error_code="TIMED_OUT"` when confirmation dismissal/progress is not verified, and give late confirmation clicks a bounded post-confirm verification window.
- Pass an owner-matching `guard` callback to `_save_verified_browser_session_cache` in `_save_cli_browser_session` so slow CLI invocations cannot overwrite a newer account's cache published concurrently by `refresh-cookies`.
- Remove duplicate shadowed `_call_tool` helper in `tests/test_server_core_tools.py`.

## [0.25.31] - 2026-12-17

### Fixed

- Delegate CLI browser cookie cache reads/writes (`_restore_cli_browser_session`, `_save_cli_browser_session`) to `gemini_web_core.client_manager`'s atomic/locked cache helpers so `gemini-web-cli` preserves `"profile"` and never races with `gemini-web-gateway` via non-atomic `O_TRUNC` writes.
- Align `task_inputs` with `gemini-web-core 0.1.12`: delegate `task_auto_approve_enabled()` to `web_task_approvals_enabled()`, guard `auto_approve_task_input()` against Mac-attached (`client_origin == 41` / `bound_device`) conversations, and route detached worker launches through `_run_launch_detached_worker`.
- Bound `run_native_research_browser` post-send polling with `asyncio.timeout(180.0)` so stalled Deep Research UI states fail cleanly instead of hanging indefinitely.
- Check `~/.gemini/antigravity/mcp_config.json` in `load_mcp_env_defaults`, align `run_cli()` dispatch with `main()` (`serve`, `approve-tasks`, `refresh-cookies`), include `gemini-web-core` and `gemini-auto-approver` in compatibility canary distributions, log actual `_register_mode` in `server.py`, and require `gemini-web-core>=0.1.12,<0.2`.

## [0.25.30] - 2026-12-12

### Fixed

- Require `gemini-web-core>=0.1.2,<0.2` in the split MCP package. Both Task workers and the watcher leave local approvals to Gemini.app, including when Mac approval is disabled.
- Verify conversation-scoped Web grants and one-time fallback through the worker. Count background Mac checks as scheduled until a verified response arrives.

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

- Added Mac `Gemini.app` AX local-machine approval handling (`src/services/web_task_approvals.py`) when a Task is waiting for input (`upstream_status=5`, `latest_verified=true`, `candidate[8] == [2]`) but its latest Web turn omits a native confirmation card (and is not an app setup card): matches exact `chat_id` sidebar row and window conversation title, verifies local-machine prompt and paired Allow/Cancel (or Deny) buttons, re-checks account and waiting state before clicking via background Mac AX (no Web RPC), serializes with existing AX paths via `_mac_app_ax_lock()`, runs asynchronously in the background watcher without blocking Web polling, preserves foreground non-switching and `GEMINI_MAC_APP_RESTORE_TAB` (`false` by default), and logs `ui_card_dismissed` without equating UI card dismissal to Task success.

### Verified

- Final offline suite: `5307 passed, 1 skipped`; contract suite: `2976 passed`; static gates (`Ruff`, `Mypy`): passed; Mac approval regression suite: `62 passed` (including native AX context, stale-account refusal, filtered-query read-back, similar titles and background deduplication).
- Installed local gateway read-back: version `0.25.11`, authentication `ready`, Mac approvals enabled, backend `cua-driver`; both installed approval modules match source SHA-256 hashes. The existing Task is running (`status 2`) and there are no pending Tasks in the recent metadata page. The older gateway had already released the original card during auth-failure fallback, so this is not a live click acceptance for the new path.

## [0.25.10] - 2026-12-10

### Fixed

- Bounded `client.init()` in `_initialize_generation()` and `_restore_browser_authentication()` (`src/client_manager.py`) with a `45s` hard timeout (`GEMINI_CLIENT_INIT_TIMEOUT_SECONDS`) so stalled upstream `init()` calls never deadlock the gateway, auto-approval watcher, or remote chat cleanup loop.
- Wrapped `_cleanup_if_due()` in a `30s` timeout (`src/http_api.py`) so overdue chats cannot stall behind a hung sweep.

## [0.25.9] - 2026-12-08

### Performance

- Decoupled Web RPC approvals from Mac `Gemini.app` AX approvals in the background watcher so Web cards never block on Mac AX scans; parallelized subagent parent turn fetches (`Semaphore(4)`); tightened polling (`2s` burst / `3s` active / `8s` idle) and RPC dispatch cap (`6s`); skipped redundant background tab-restore AX walks by default (`GEMINI_MAC_APP_RESTORE_TAB=false`).

## [0.25.8] - 2026-12-08

### Fixed

- Extracted each conversation's exact `model_id` from `hNvQHb` `turn[2][4]` and preserved it in `_approve_web_task_browser()` so Web RPC approvals never downgrade `neon`, `carbon`, or `auto` conversations to `hydrogen`.

## [0.25.7] - 2026-12-08

### Fixed

- Restored Mac `Gemini.app` local-machine approval by default on macOS (`GEMINI_TASK_MAC_APP_APPROVALS=true`), keeping cloud/web cards on concurrent Web RPC.
- Combined Mac AX button + sidebar lookup into a single walk with active-tab matching (preventing cross-chat misclicks), released still-pending unverified Mac AX claims for up to 5 bounded retries instead of permanent lockout, serialized Mac AX window access, and fixed off-Space `list_windows` fallback to `cua-driver`.

## [0.25.6] - 2026-12-08

### Fixed

- Fixed Linux CI test ordering in `tests/test_web_task_approvals.py` so `sys.platform = "darwin"` is patched before evaluating `pending_web_task_card()` with `GEMINI_TASK_MAC_APP_APPROVALS=true`.

## [0.25.5] - 2026-12-08

### Changed

- Routed all Task confirmation cards (including `local_machine` cards) through Web RPC by default and made Mac `Gemini.app` UI AX auto-approvals opt-in (`GEMINI_TASK_MAC_APP_APPROVALS=false` by default) to avoid slow AX tree scans and cross-chat misclicks.
- Added bounded concurrent approval dispatch across multiple pending Tasks (`Semaphore(4)`), `12s` RPC dispatch cap, `upstream_status` `2`/`3` continuation verification, and `/health` `mac_app_approvals_enabled`.

## [0.25.4] - 2026-12-08

### Fixed

- Enabled instant zero-restart gateway self-healing in `_restore_browser_authentication()` (`src/client_manager.py`) by short-circuiting unchanged stale cache hashes and immediately reloading fresher on-disk `.cli_browser_session.json` cookies written by `gemini-web-cli refresh-cookies`.
- Tightened Mac `Gemini.app` auth-fallback polling cadence (`5s` active / `10s` max) in `src/services/web_task_approvals.py`, silenced uninstalled-browser Keychain `rc=44` warnings in `src/cookie_manager.py`, and added autonomous `gemini-web-cli refresh-cookies` recovery guidance to the public Skills.

## [0.25.3] - 2026-12-07

### Fixed

- Prevented the background Task approval watcher from resetting the shared `GeminiClient` during active HTTP gateway requests, on transient `WebContextUnavailable` hiccups, or in a loop under `BROWSER_COOKIE_ACCESS_DENIED`, preserving truthful `/health` `auth_status: "expired"` diagnostics.
- Switched verified session cache tracking to SHA-256 content digests and updated `try_auto_refresh_auth()` to preserve newer on-disk `.cli_browser_session.json` cookies before invalidating.
- Fixed `cua-driver` subprocess cancellation leaks and Mac App auth-fallback `TimeoutError` storms via non-overlapping AX locking, tighter probe timeouts, and a 60s outer deadline.
- Added secret-free Chrome/Keychain denial diagnostics in `src/cookie_manager.py` and actionable HTTP `401` guidance in `src/http_api.py`.

## [0.25.2] - 2026-12-07

### Added

- Built-in zero-dependency native macOS Accessibility (`AXUIElement` via stdlib `ctypes`) backend (`src/infrastructure/macos_ax.py`) for Mac `Gemini.app` local confirmation auto-approval (`GEMINI_MAC_APP_AX_BACKEND=auto|native|cua-driver`), removing any external `cua-driver` dependency for public macOS users.
- `gemini-web-cli refresh-cookies` subcommand and side-effect-free `auth_status`, `auth_reason`, and `mac_app_ax_backend` fields in `/health`.

### Fixed

- Defaulted the shared verified browser session cache to `~/.local/state/gemini-web-mcp/cookies/.cli_browser_session.json` when `GEMINI_COOKIE_PATH` is unset so interactive CLI/MCP calls keep background gateways synced, and tracked rejected stale cache signatures (`mtime_ns`, `size`) to stop repeated `UNAUTHENTICATED` loops under macOS TCC denial while recovering immediately once the cache updates.

## [0.25.1] - 2026-12-06

### Added

- HTTP gateway shareability in `src/http_api.py` and `src/cli.py`: default CORS (`GEMINI_API_CORS_ORIGINS=*`), `GET /v1/models/{model_id}`, optional `GEMINI_GATEWAY_API_KEY` / `--api-key` Bearer & `x-api-key` auth, enriched `/health` metadata (`client_initialized`, `process_session_max_prompt_bytes`, `auth_required`, `cors_origins`), `GEMINI_API_PS_MAX_PROMPT_BYTES` (default `160000`), and a `gemini-web-cli serve` startup summary banner.
- Copy-pasteable Local Anthropic / OpenAI HTTP Gateway quickstart sections in `README.md` and `README.zh-CN.md`.

### Changed

- Narrowed default `/v1/processSession` Chat routing to `hydrogen` (empirically verified up to `150 KB`) while routing `neon` and `carbon` directly to `StreamGenerate` (`temporary=True` + `delete_task_metadata`) by default; `neon`/`carbon` remain opt-in via `GEMINI_API_PROCESS_SESSION_MODELS`.
- Promoted canonical source-install references across `scripts/release_metadata.py`, `README.md`, `README.zh-CN.md`, `docs/`, `examples/clients/`, and `.agents/skills/` from `@codex/gemini-tools-polish-20261101` to stable `@main`.

### Fixed

- Expanded `_CANNED_REFUSAL_RE` in `src/http_api.py` to catch newly observed EN/ZH Google canned error replies before emission and ensured `/health` inspects client readiness without triggering cookie discovery side effects.

## [0.25.0] - 2026-12-06

### Added

- Local Anthropic/OpenAI-compatible HTTP API gateway (`gemini-web-cli serve`) with native Gemini Web Temporary Chat enabled by default (`GEMINI_API_TEMPORARY_CHAT=1`, per-request `X-Gemini-Temporary: 0/1` override), 10-minute sliding prompt-cache sticky sessions (`600s` TTL, Anthropic/OpenAI cache token reporting), bounded concurrency + queue backpressure (`529 overloaded_error` / `429 rate_limit_error`), client `<tool_call>` XML bridge, media `/v1/media/{filename}` serving, SSE keepalives, and client warmup.
- Native Gemini Web `/v1/processSession` (WebChannel `VER=8` + Protobuf) streaming transport with `SAPISIDHASH` auth + `X-Server-Token` (`PI9WOb`) extraction, non-Task `4 Hydrogen` and `4 Neon` Chat routing (`GEMINI_API_PROCESS_SESSION_MODELS`), WebChannel `AID` 60s long-poll reconnect, `first_content_timeout` stall watchdog (`35s`/`45s`), 1-try pre-emission fallback to `StreamGenerate` with per-model adaptive circuit-breaker (`120s` cooldown), multi-turn `field 72` continuation, and active remote cleanup.
- Background Task confirmation auto-approval (`gemini-web-cli approve-tasks [--watch]` and inside `gemini-web-cli serve`), including recursive subagent Task discovery, on-demand background `Gemini.app` `AXPress` for macOS local-machine cards (plus auth-independent fallback when Web RPC cookies expire under `launchd` TCC denial), stdio watcher yielding to local `18090` gateway, and exponential rate-limit backoff.
- macOS Safari cookie fallback discovery, `launchd` TCC verified-session cache preservation, direct `starlette`/`uvicorn` dependency contracts, parent-death stdio orphan auto-exit, and automated local release deploy/pruning in `scripts/update_local_mcp.py`.

### Fixed

- Hardened `StreamGenerate` `1095` resilience: bounded inline prompt compaction (`180 KB` / `130 KB` on retry) on Neon/Carbon, single-flight Pro/`StreamGenerate` serialization with parallel Hydrogen slot 2, serialized `_reinit_lock` preventing duplicate `client.init()` storms, `4s` in-lane pacing + `20s` `429` cooldown on persistent `1095`, model-aware timeouts, positional-safe `[cid, rid, rcid]` sticky metadata normalization, pre-emission retries on transient transport errors/refusals, and Task-aware `http_api:*` remote cleanup preserving single-dispatch MCP Task fencing.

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

- Repair offline test scheduling and verify the installed unified CLI/MCP contracts in CI and releases.

## [0.24.0] - 2026-11-27

Unified `gemini-web-mcp` entrypoint, 8 verb-object MCP tools, `ask-gemini` multimodal merge, `check-quota` (5h & weekly credits), MCP progress heartbeats, and default-on Task auto-approval across interactive cards (`0.24.0`).

### Changed

- Unified `[project.scripts]` to `gemini-web-mcp` and `gemini-web-cli`, purging legacy `gemini-mcp-*` entrypoints (`pyproject.toml`, `scripts/update_local_mcp.py`, `src/onboarding.py`).
- Renamed tools to 8 verb-object identifiers (`ask-gemini`, `generate-image`, `generate-video`, `generate-music`, `run-research`, `run-task`, `get-operation`, `check-quota`), merged `understand` into `ask-gemini(inputs=...)`, streamlined `ask-gemini` / `generate-*` parameters, and wired MCP `notifications/progress` + default wait loops into `run-task` and `run-research`.
- Added `check-quota` backed by `GRPC.GET_USAGE_INFO` (`src/services/quota.py`) reporting both exact remaining/total credits and usage percentages for 5h and weekly windows.
- Enabled Task confirmation auto-approval by default for all interactive cards and tasks regardless of origin (`src/services/task_inputs.py`, `src/infrastructure/task_confirmation.py`, `src/services/web_task_approvals.py`, `src/data/task_card_approval.js`).

## [0.23.0] - 2026-11-26

Lean 8-tool unprefixed MCP surface, live Gemini 4 + `medium` thinking defaults, IDE-agnostic rate-limit guidance, music synthesis failure fixes, and ~49% schema token reduction (`0.23.0`).

### Changed

- Simplified `gemini-mcp-function` to 8 unprefixed tools (`ask`, `understand`, `image`, `video`, `music`, `research`, `task`, `operation`), unifying image generation/editing into `image` and status/result polling into `operation`, while hiding internal media engine selectors from Agent schemas.
- Exposed only live Gemini 4 LLM options (`hydrogen`, `neon`, `carbon`, `auto`) with `medium` thinking default, simplified `understand` to accept plain string paths/URLs/text, and stripped autogenerated schema `"title"` keys (`src/adapters/mcp_sdk.py`).
- Rewrote rate-limit reset guidance (`src/services/resilience.py`) and skills to be IDE-agnostic (no host-specific `/schedule` hardcoding).

### Fixed

- Fixed native music text-blueprint / `CAPABILITY_UNAVAILABLE` failures by forcing `low` thinking on `music`, detecting observed text-only refusal/blueprint replies (`src/constants.py`, `src/data/native_media_browser.js`, `src/services/media_jobs.py`), adding music-specific `ARTIFACT_NOT_RETURNED` guidance (`src/services/operations.py`), and wiring mode-21 companion options (`src/thinking_client.py`).

## [0.22.0] - 2026-11-25

Single-purpose MCP tool split, Gemini 4 creative-model parity, transient auto-recovery, and rate-limit reset guidance (`0.22.0`).

### Changed

- Split `gemini-mcp-function` into 10 single-purpose MCP tools (`gemini_ask`, `gemini_understand`, `gemini_generate_image`, `gemini_edit_image`, `gemini_generate_video`, `gemini_generate_music`, `gemini_research`, `gemini_run_task`, `gemini_get_operation_status`, `gemini_get_operation_result`), moving multimodal inputs out of `gemini_ask` and retiring `gemini_create_media`.
- Aligned Gemini 4 creative model naming (**Nano Banana 2.1 / Nano Banana Pro**, **Gemini Omni**, **Lyria 3.5**) and resolved `pro` -> discovered `4 Neon` when legacy `gemini-pro` is absent (`src/thinking_client.py`, `src/tools/manage.py`, `src/server.py`, `src/tools/manifest_data.py`).
- Switched `OperationService.get_result` to adaptive local SQLite polling (`0.5s`/`1.0s`/`2.0s`) and removed duplicate ownership checks in `ChatService`.

### Added

- Automatic single-retry recovery (`src/services/resilience.py`) for pre-mutation transient network/transport errors, stateless generic failure replies, and silent Chrome cookie refresh on expired sessions.
- Persistent quota reset snapshots (`quota_reset_snapshots` in `ModelPolicyStore`) and enriched `RATE_LIMITED` / `UPSTREAM_LIMIT_EXCEEDED` responses with `reset_at`, `reset_timestamp`, `retry_after_seconds`, `quota_window`, and scheduled-retry (`schedule` / `/schedule`) instructions.
- Official Gemini 4 multimodal prompting guides (`references/prompting_guides.md`) and updated `SKILL.md` with explicit no-sensitive-word-list / no-pre-interception policy.

## [0.21.0] - 2026-11-25

Live-overhaul reliability, native browser, lean-MCP capability parity, and companion CLI release (`0.21.0`, local working tree).

### Added

- Companion CLI `gemini-web-cli` (`src/cli.py`, `pyproject.toml`, `scripts/update_local_mcp.py`) exposing account inventory, models, quotas, Notebooks, Gems, Skills, Scheduled actions, Tasks, History, Chats, Preferences, Public Links, Library, and Cleanup in structured JSON without bloating the 6-tool MCP context.
- 18 `music_genre` choices on `gemini_create_media` / `gemini_generate_music` (`native_media_browser.js` + `native_media_browser.py`), image `aspect_ratio` (`16:9`, `9:16`, `1:1`, `4:3`, `3:4`), `gem_id` & `learning_mode` on `gemini_ask`, and `report_action` on `gemini_research`.

### Fixed

- Worker cleanup durability (`src/operation_worker.py`): raised modality-specific `media_artifact_not_observed` poll budgets (12 polls / ~360s music, 15 polls / ~450s video), stopped `media_resume` from deleting active `partial` chats after one poll, and respected `saved.delete_after_seconds`.
- Native browser composer reliability (`src/data/native_media_browser.js`, `src/infrastructure/native_media_browser.py`): check top-level `media_tool` before `more`, match mode-specific composer placeholders, fail fast (`INVALID_ARGUMENT`) on disabled video options (e.g. `15s + image_path`), relax `hasMusicControls()`, and surface verbatim error messages.
- Media identity recovery (`src/services/media_jobs.py`) via `read_chat` when `rid`/`rcid` lagged behind `cid`.
- Cookie refresh & hot-reload (`src/cookie_manager.py`, `src/client_manager.py`): added `__Secure-OSID`, `S`, `SNID`, purged `.cached_cookies_*.json` under explicit `GEMINI_COOKIE_PATH`, and reloaded browser cookies once if an initialized client becomes unauthenticated.
- Raised `MAX_RESULT_WAIT_SECONDS` to `300` with modality defaults (`120`/`240`/`300`) and disabled paid `gemini-omni-1.2-flash` (`GEMINI_API_KEY`) route cleanly before dispatch.
- Hardened `init_startup_infrastructure()` (`src/client_wrapper.py`) against startup `ClientRateLimited` crashes, wrapped `gemini_account_inventory` (`src/tools/manage.py`) with `exception_text`, and updated `gemini-web-cli` (`src/cli.py`) to guarantee pure JSON `stdout`, unwrap generic SDK `result` wrappers, and reuse a 900s verified browser session cache (`.cli_browser_session.json`).

### Validation

- Offline verification in `.worktrees/live-overhaul`: `ruff check src tests scripts` (0 errors), `mypy src scripts` (155 source files, 0 errors), `scripts/check_version_consistency.py` (`0.21.0`), `scripts/smoke_profiles.py`, `scripts/smoke_mcp_protocol.py`, `scripts/run_contract_checklist.py` (2,908 passed), and full offline `pytest -q` (5,160 passed).

## [0.20.8] - 2026-11-23

Local workspace reliability & cleanup-leak patch on top of `0.20.7` (not a published release tag).

### Fixed

- Release `cleanup_protected` and finalize remote chat cleanup at worker exit (`src/operation_worker.py`) for non-retained terminal failed/unavailable/cancelled media ops, unrecoverable `media_identity_incomplete` partials, and exhausted `media_resume` partials while preserving `retain_chat`, `RATE_LIMITED`, and fresh recoverable partials.
- Heal stuck `media_job:in_progress` and overdue unprotected `PENDING` cleanup rows in `repair_operation_cleanup` (`src/services/background.py`), releasing stale protected `partial` and dead `running` media rows past the 1800s recovery TTL and expediting overdue pending rows for immediate drain.
- Tighten earlier `delete_at` deadlines on non-leased pending rows in `CleanupStore.schedule` (`src/infrastructure/cleanup_store.py`) without pushing deadlines later or overwriting `retained`/`completed`/leased rows, and avoid double-counting failed cleanup attempts.
- Serialize concurrent `"image"` generation per account in `_media_account_lock` (`src/services/media_jobs.py`), add media-only checkpoint identity fallback in `_save_response`, add bounded transient `OSError`/`ConnectionError` readback retry in `recover_media_job`, and apply SDK `current_retry=0` whenever CID observation/checkpointing is active (`src/services/media_generation.py`).
- Enable SQLite WAL mode + 30s `busy_timeout`, add `OperationStore.reap_stale_workers` (`src/infrastructure/operation_store.py`, `src/services/operations.py`), and replace cross-loop/env-racy worker dispatch with thread-safe `BoundedSemaphore(2)` and `os.environ.copy()` (`src/services/background.py`).

### Validation

- Offline verification in local working tree: `ruff check src tests scripts` (0 errors), `mypy src scripts` (153 files, 0 errors), `scripts/check_version_consistency.py` (`0.20.8`), `scripts/run_contract_checklist.py` (2,904+ passed), and full offline `pytest -q` (5,144+ passed, including new `tests/test_cleanup_leak_recovery.py` and `tests/test_media_reliability_concurrency.py`). Not yet packaged or installed into `~/.local/share/gemini-web-mcp/current`.

## [0.20.7] - 2026-11-22

A new evidence-backed local patch, after the actual `0.20.6` builds. This is not another retrospective version allocation.

### Fixed

- Recognize the narrowly observed Chinese program-limitation refusal in the service and native browser signal, so an exact completed-empty video reply does not remain indefinitely pending. Preserve exact reply/account/lease fences and all unknown/pending/URI/media guards; this does not add prompt rewriting, generation replay or broader phrase matching.

### Validation

- Independent readback of the original Default Hydrogen video handle established a completed exact reply, strict empty-media proof and no SDK video/media artifacts, while `0.20.6` still failed to recognize the notice. Build bc4c installed with 144 exact source/data files and 47 distributions/46 pins without drift; Ruff, Mypy153, 5,109 offline/2,904 contracts, modern/legacy installer, profiles and clean-wheel six entrypoints/version passed. Actual original-handle result retrieval returned the expected terminal `UPSTREAM_REJECTED`, completed cleanup, inactive worker and zero artifacts without replay. This verifies refusal handling; previous successful files retain their generating builds.
- Fresh `0.20.7` reads preserved four prior handles (three completed, one known failed) and verified six artifact sizes/hashes with zero create/generate calls. Independent final absence was 3/3 known targets with zero mutation/generation; all three actual observers exited, operation guards were released and no worker remained in that scope. App routing completion remains unverified; no third Restart or fresh-turn validation is claimed.

## [0.20.6] - 2026-11-22

Local workspace correction group: composer recovery and submission budget. This is the preceding actual local package, not a published release.

### Fixed

- Verify unique model/thinking menu rows and closed/open transitions, allowing one exact stale reset while blocking unknown shapes, dialogs and visible panels. Select a tool again only with positive `tool_unselected` evidence; do not cancel an already selected chip because its controls are delayed.
- Allow at most one guarded empty-editor refocus and one native pre-submit reopen only after a structured unverified `TIMED_OUT`, strict `submitted is False`, no media or observed reply identity, no Send/observe stage, unchanged owner and at least 60 seconds of browser budget after the original reserve. Never reset the deadline, change request parameters, switch to SDK or retry after a Send or upstream rejection.
- Keep Low/medium/high explicit. Native `standard` preserves the Web default; no automatic High-to-Low retry or global unsupported claim follows from one failed request.
- Require strict completed-empty exact-turn evidence before a known generic failure can become `UPSTREAM_REJECTED` and release cleanup protection. Opaque/pending/URI-bearing data, identity/account/lease changes and 429 remain guarded; recognized media takes precedence over failure prose.
- Include documentation JSON sidecars in the source distribution so bundled verification-report links resolve.
- Retire the owned worker lease even when the cancelled heartbeat has already failed or the final cleanup-proof read raises. Preserve the operation handle and verified result; this corrects a proven finally-path gap without assigning an unobserved cause to an earlier worker exit.

### Validation

- The preceding `0.20.0` 60fe build passed 5,009 offline/2,804 contract checks, six installed entrypoints/profiles, 13 existing-result reads and the strict recovery regressions. Its latest real Hydrogen video still failed upstream after submission. These remain original-version evidence; subsequent `0.20.6` wheel, installation and live checks are recorded separately below.
- The `0.20.6` source passed Ruff, Mypy (153 files), 5,063 offline checks (81.09 seconds) and 2,858 retained-contract checks (47.48 seconds); the new contract manifest and its nine CI checks passed. New-version installed/live acceptance remains separate.
- An installed60fe observation-only diagnostic saved a real Hydrogen Chinese-prompt video after an observed tool-entry timeout and one pre-submit reopen. This proves that single instrumented run, not a hook-free `0.20.6` result. App60fe English standard/Low calls still returned upstream rejection. [Per-build evidence](live-media-diagnosis-2026-11-22.md)
- Candidate6eab `0.20.6` then saved a real hook-free Hydrogen Chinese-prompt video in 190.14 seconds, with full-decode and sampled-frame QA and cleanup completed. It remains a candidate cohort; the subsequently corrected worker-finally paths passed 12 focused/119 related checks and were included in final64e8. No causal link to that run's interrupted observer is claimed.
- Final64e8 `0.20.6` installed with 144 source/data files exact and no extras, 47 distributions/46 pins without drift. Ruff, Mypy153, 5,075 offline/2,870 contract checks, clean-wheel six entrypoints, profiles and modern/legacy installer passed. The final English video failed upstream in 60.12 seconds; a separately submitted Chinese case saved a 10.000-second 720p H.264 video without audio and a JPEG in 250.10 seconds. Independent decode/hash/sample-frame QA, an earlier three-handle read/2-target absence snapshot passed; active owned workers are zero. Candidate files retain 6eab identity. App tools respond from old 60fe; new-version restart/use remains unverified. A later private-harness import accidentally submitted the same English prompt to Hydrogen again; that distinct operation saved a verified H.264/AAC video through get-result-only recovery. Its8.07-second read is not total generation time; the original rejection remains recorded and Neon was never called.
- Final64e8 fresh result reads verified four original handles (three completed, one failed) and all six artifact sizes/hashes, with zero create/generate calls. Exact final absence was 3/3 with zero mutations/generation and zero active owned workers. Earlier three-handle/2-target, candidate and retained-diagnostic snapshots remain separate; Neon control calls were zero.

## [0.20.5] - 2026-11-22

Retrospectively scoped local correction group: terminal media evidence and cleanup reconciliation; no separate historical package or tag.

### Fixed

- Classify finite known NoTool notices, complete ABC-score fallbacks and verified technical error cards only with the exact completed reply and strict empty-media evidence. Keep unknown shapes partial and protect quoted/code refusal examples from premature DOM signals.
- Stop local observation once exact terminal proof is available, without cancelling or replaying remote generation. Preserve all original handles, owner bindings and generation-build identities through recovery.
- Reconcile already verified owned Web cleanup with an original-snapshot CAS before dispatch, worker observation or recovery. Exclude protected/retained/foreign-account/API operations and preserve existing artifact history.

### Validation

- Original music handles finalized as verified refusal or notation-only failure, with independent cached reads and cleanup evidence. Seven attributable stale observers were retired locally with zero remote generation/delete/cancel calls. Independent fresh absence snapshots remain separate from those seven reconciliations. [Original-version evidence](live-media-diagnosis-2026-11-22.md)

## [0.20.4] - 2026-11-22

Retrospectively scoped local correction group: authentication and rate-limit budgets; no separate historical package or tag.

### Fixed

- Preserve actual browser Cookie attributes rather than forcing every Cookie HttpOnly. Forward the user's completed Google-verification Cookie only for the exact allowed root domain/path, nonexpired value and same authenticated owner; never fabricate verification.
- Classify HTTP 429 as `RATE_LIMITED`, preserve identities/protection and apply media-scoped quiet backoff. Surface swallowed media readback limits without enabling an extra automatic SDK retry or changing ordinary SDK behavior.
- Bound one read-only authentication network retry by the original candidate deadline. Isolate worker SDK Cookie caches from parent/user caches without claiming an unproved root cause for historical failures.

### Validation

- Same-owner preflight succeeded with zero generation after the verification bridge. Offline regressions cover account boundaries, shared deadlines, typed-429 branches and private worker-cache behavior. Individual live limits and failures remain recorded.

## [0.20.3] - 2026-11-22

Retrospectively scoped local correction group: native media transport and usable artifacts; no separate historical package or tag.

### Fixed

- Submit native Web music/video through the real composer/ProcessSession workflow, preserving the original user prompt and verifying model/options before one Send. Keep explicit SDK compatibility, image and billed API behavior separate.
- Preserve optional music duration/vocals controls; unspecified values retain actual Web defaults and explicit SDK requests reject unsupported controls before dispatch.
- Verify one local video reference attachment before Send. Reuse one protected operation for primary/compact inline waiting, opaque filenames, original-handle recovery and verified local saves; unknown/save-failed work stays protected.
- Recheck the captured account after awaited reads before observing or checkpointing new reply metadata. Remove unverified GraphQL/cleanup experiments and retain the existing artifact-first canonical cleanup contract.

### Validation

- Original `0.20.0` builds produced independently verified video/music files and reference-video/image workflows, alongside rejected and unverified requests. The [19-case cohort](live-model-matrix-2026-11-22.md), [follow-up](live-model-followup-2026-11-22.md) and [diagnosis](live-media-diagnosis-2026-11-22.md) retain their separate build identities; these are not six patch-release runs.

## [0.20.2] - 2026-11-22

Retrospectively scoped local correction group: same-credential persistent ownership; no separate historical package or tag.

### Fixed

- Read historical PBKDF2 and current SHA-256 account scopes only when both derive from the same current credential. Unknown/empty/foreign scopes never expand or become unbound.
- Preserve stored ownership, cleanup leases, retained protection, browser-action deduplication and schedule guards across hash formats. Fail closed on ambiguous same-action claims and keep temporary network account fences exact.
- Keep operation/research recovery and cleanup queries within that strict scope without rewriting or rebuilding existing databases.

### Validation

- Focused regressions cover cross-account denial, empty aliases, conflicting rows, legacy leases/bindings/deduplication and schedule protection. Old records remain recoverable without weakening ownership.

## [0.20.1] - 2026-11-22

Retrospectively scoped local correction group: current Web selectors and transport evidence; no separate historical package or tag.

### Fixed

- Resolve Hydrogen/Neon/Carbon from the current account registry and verified plan, preserving explicit selectors and refusing unavailable legacy or ambiguous matches. Keep Chat, Task and media purpose gates distinct.
- Use official frontend-backed SDK image/video/music modes and provider-declared companion choices, including Web video duration/aspect/format. Do not infer exact hidden generator versions from route labels.
- Persist actual Task selectors independently of requested labels and classify initialization errors without losing worker/account fences.

### Validation

- Authorized original-version testing verified the four Chat selectors and Task/G03 workflows; media refusals and missing artifacts stay distinct from selector support. [11-21 matrix](live-model-matrix-2026-11-21.md)

## [0.20.0] - 2026-11-20

Reconstructed local baseline: background Task approval. Original builds carrying this version remain in the [acceptance archive](version-history.md#original-0200-local-build-acceptance-snapshots); this was not a public tag.

### Added

- Show pending Task approvals and link the original card. Submit supported one-time grants for MCP-owned Tasks through the background worker, with a separate opt-in for website-created Tasks.
- Authorize one exact preapproved Google Tasks deletion card only when Task, latest turn, account and item title match; persist the claim against duplicate clicks.

### Validation

- Synthetic native-card activation was verified. Live deletion approval and Linux activation remain unverified; Task continuation requires readback. [Approval configuration](task-preferences.md)

## [0.19.0] - 2026-11-20

Ordered image references and follow-up edits. This is a reconstructed working-tree iteration.

### Added

- Accept ordered local image references in background image creation and editing.
- Let an edit select a verified image from an earlier operation and attach it first. Record the source operation and artifact IDs.

### Fixed

- Recheck source image identity, account, saved bytes, and decoding before upload. Preserve source lineage across restart and cleanup of the earlier source chat.

### Validation

- Offline checks cover multiple references and chained image lineage. Authorized 2026-11-21 testing verified a live two-reference composition and a subsequent Neon edit from the saved artifact, retaining both original shapes and adding the requested triangle. Native same-chat continuation remains unverified. [G03 direction](https://github.com/Luckycat133/gemini-web-mcp/pull/48)

## [0.18.0] - 2026-11-20

Compact function and account interfaces. This is a reconstructed working-tree iteration.

### Changed

- Expose six tools each through the default function and account entrypoints. Keep the earlier 17-tool contracts available through `function-full` and `account-full`.
- Combine ordinary chat, typed inputs, and session turns in `gemini_ask`. Combine background image, edit, video, and music submission in `gemini_create_media`.
- Keep default account Task reads bounded to list, get, and progress. Put verified Notebook moves in `gemini_manage_chat`.

### Fixed

- Reject undeclared arguments before dispatch. Preserve text and structured MCP result compatibility while compacting management JSON.

Migrating from the published Create and Account facades requires new client requests and separate state directories. [Migration guide](source-update-integration.md)

## [0.17.7] - 2026-11-06

One session-send and recovery deadline.

### Fixed

- Bound a session send and its automatic exact-turn recovery by one 300-second deadline. Recovery uses the remaining budget when the send times out or returns no content.
- Preserve the original pending turn for later recovery when that shared budget expires. [Session deadline correction](https://github.com/Luckycat133/gemini-web-mcp/commit/bbf8652)

## [0.17.6] - 2026-11-06

Recognized generation failure notices.

### Fixed

- Return a typed upstream rejection when Chat, search, or understanding yields an exact recognized generation failure notice. Preserve the source cleanup evidence.
- Keep a notice quoted inside an ordinary answer from being classified as a rejection. [Failure classification and regressions](https://github.com/Luckycat133/gemini-web-mcp/commit/4e0becd)

## [0.17.5] - 2026-11-06

Bounded single-session reset.

### Fixed

- Limit waiting for an in-flight session send during reset to 30 seconds.
- Keep the original session and pending cleanup available after a reset timeout so the active send can finish and the caller can recover. [Reset timeout and regression](https://github.com/Luckycat133/gemini-web-mcp/commit/4e0becd)

## [0.17.4] - 2026-11-06

Decoded image verification.

### Fixed

- Decode saved image bytes before reporting a verified artifact, including older ledger records whose hashes still match corrupted content.
- Check the optional image decoder before upstream initialization and dispatch, allowing missing dependencies to fail locally. [Image verification and regressions](https://github.com/Luckycat133/gemini-web-mcp/commit/4e0becd)

## [0.17.3] - 2026-11-06

Model and thinking selector preservation.

### Fixed

- Preserve the discovered model selector when encoding thinking levels in either supported SDK capacity layout.
- Keep body and header thinking selection aligned and skip rewriting a selector that already matches. [Model selector fix](https://github.com/Luckycat133/gemini-web-mcp/commit/19b4245)

## [0.17.2] - 2026-11-06

Operation-read efficiency.

### Changed

- Read initialized operation databases without a redundant write lock and verify a saved report once during an uninterrupted read. [Read optimization diff](https://github.com/Luckycat133/gemini-web-mcp/commit/0548968)

## [0.17.1] - 2026-11-06

Exact cleanup and usable Task pages.

### Fixed

- Verify an exact conversation's deletion for its original account, including Notebook conversations omitted from ordinary history lists.
- Require independent Task-goal absence and respect associated schedules during cleanup.
- End pagination at an empty final cursor and return usable Task entries alongside unaddressable-entry counts. [Conversation cleanup](https://github.com/Luckycat133/gemini-web-mcp/commit/00d7c42) · [Task pages](https://github.com/Luckycat133/gemini-web-mcp/commit/4cbffc6)

## [0.17.0] - 2026-11-06

Explicit API-backed Omni video.

### Added

- Add opt-in Gemini Omni 1.2 Flash through the Interactions API, with 3–15 second duration, restart-safe retrieval of the original interaction, verified MP4 output, and interaction cleanup.

### Changed

- Keep Cookie-authenticated video on Gemini Web's native Create video route. Report the selected transport and backend separately. [Implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/bbf8652)

## [0.16.0] - 2026-11-01

Durable Task answers and browser interaction.

### Added

- Save exact completed Task and Notebook Chat answers before arranging owned-chat cleanup. Preserve available Task attachments and their verified inventory.
- Expose Task browser previews and frame-bound one-shot input. Reuse browser connections in memory and close them on idle or shutdown.
- Add native Task schedules and saved browser/action preferences with exact-target read-back.

### Fixed

- Recover the original Task and saved answer across process restart. Keep uncertain work protected. [Task and recovery implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/d71736d)

## [0.15.5] - 2026-10-28

Shared server startup.

### Changed

- Initialize shared lifecycle and Cookie infrastructure through one startup path for the server entrypoints, removing duplicated primary and compact setup. [Startup consolidation](https://github.com/Luckycat133/gemini-web-mcp/commit/2ccf447)

## [0.15.4] - 2026-10-28

Browser credential discovery portability.

### Fixed

- Resolve supported browser data locations on macOS, Windows, and Linux.
- Try the requested browser first and preserve fallback across supported browsers when the preferred browser yields no usable credentials. [Browser discovery correction](https://github.com/Luckycat133/gemini-web-mcp/commit/cf8dcb5)

## [0.15.3] - 2026-10-24

Compact-server authentication startup.

### Fixed

- Initialize CookieManager integration when the compact server starts.
- Attempt browser discovery when the configured session is absent so the compact entrypoint can reach the same authentication workflow as the primary server. [Compact startup fix](https://github.com/Luckycat133/gemini-web-mcp/commit/ee722c7)

## [0.15.2] - 2026-10-24

Profile-scoped tool registration.

### Changed

- Register infrastructure and management tools through their requested profiles, keeping narrowly selected surfaces from loading unrelated maintenance tools. [Registration refactor](https://github.com/Luckycat133/gemini-web-mcp/commit/dac5aba)

## [0.15.1] - 2026-10-18

Native account read-back alignment.

### Fixed

- Read public-link records through the current shared-conversation listing contract.
- Align native Remy schedule listing and exact-ID inspection with the observed RPC shapes. [Native read-back fixes](https://github.com/Luckycat133/gemini-web-mcp/commit/da76156)

## [0.15.0] - 2026-10-18

Native Gemini account workflows.

### Added

- Add Notebook title, instructions, and source management, Remy schedules with six recurrences, and native Skill management with ZIP import.
- Add Canvas creation, versions, export, and plain-document replacement, Library asset reads and exact media removal, and public-link creation and deletion.
- Add typed Drive, Photos, and NotebookLM references and exact chat rename, pin, and unpin.

### Fixed

- Verify writes against the exact target and reject incomplete inventories as proof of an empty account or successful deletion. [Native account work](https://github.com/Luckycat133/gemini-web-mcp/commit/e7b5f8f)

## [0.14.4] - 2026-10-18

Deterministic cleanup-lease verification.

### Fixed

- Make the heartbeat regression wait for persisted lease renewal and advance controlled time before testing a competing worker. Preserve the single-delete assertion without relying on scheduler timing.

### Validation

- The original correction recorded 20 repeated passes and a negative control that failed when renewal was disabled. This iteration changes verification of the cleanup lease. [Heartbeat regression correction](https://github.com/Luckycat133/gemini-web-mcp/commit/5868296)

## [0.14.3] - 2026-10-17

Incomplete-media protection.

### Fixed

- Retain an unfinished source when history text announces completion without a matching media card.
- Preserve queued or partial artifact locators and recovery state while waiting for missing outputs. [Incomplete-media fix](https://github.com/Luckycat133/gemini-web-mcp/commit/04b319e)

## [0.14.2] - 2026-10-17

Durable filenames and recovery side effects.

### Fixed

- Persist requested output filenames for interrupted operations and upgrade older recovery records without restarting generation.
- Declare local saving and source cleanup in Create and Research status/result annotations. [Recovery metadata diff](https://github.com/Luckycat133/gemini-web-mcp/commit/f6ab22c)

## [0.14.1] - 2026-10-03

Concurrent database initialization.

### Fixed

- Retry pre-transaction SQLite busy errors under one three-second budget during first initialization.
- Execute migrations, caller statements, and commits once after obtaining the initialization lock. [SQLite contention fix](https://github.com/Luckycat133/gemini-web-mcp/commit/2b497ec)

## [0.14.0] - 2026-10-03

Durable multimodal operations.

### Added

- Add focused Create and Account entrypoints with typed results.
- Store opaque operations, idempotency keys, claims, leases, cancellation state, and verified artifact locators in metadata-only SQLite.
- Recover saved media and Research through the original handle and apply the recorded retention or delayed-cleanup policy.

### Fixed

- Preserve original operation identity through interrupted calls. [Durable workflows](https://github.com/Luckycat133/gemini-web-mcp/commit/576e573)

## [0.13.1] - 2026-10-02

Media source identity and safe failures.

### Fixed

- Retain an observed source conversation ID when an SDK request fails or rolls back metadata, keeping exact recovery possible.
- Return stable media failure categories without copying arbitrary SDK response text or inferring quota causes. [Request identity and error diff](https://github.com/Luckycat133/gemini-web-mcp/commit/985e8f8)

## [0.13.0] - 2026-10-02

Verified native media generation.

### Changed

- Select image and music through observed Web composer modes and use the tested SDK interfaces for recovery.
- Share primary and compact media generation and save verified local artifacts by default.

### Fixed

- Check output modality, bytes, image decoding, and audio/video streams. Derive MIME and filenames from actual output.
- Prevent hidden SDK replay and clean owned sources after verified saving or definitive empty output. [Media route](https://github.com/Luckycat133/gemini-web-mcp/commit/dd5780b)

## [0.12.3] - 2026-08-23

Per-input understanding evidence.

### Fixed

- Mark a mixed input analyzed only when the reply acknowledges its input ID, or when it is the sole accepted input. Keep unacknowledged inputs accepted and report the missing evidence.
- Skip empty local files, preserve inline text spacing, and enforce the input bound without letting excess rows consume accepted input identities. The correction entered the Assist merge on August 23. [Input evidence correction](https://github.com/Luckycat133/gemini-web-mcp/commit/bad80ed)

## [0.12.2] - 2026-08-23

Shared Doctor and management implementation.

### Changed

- Consolidate Doctor diagnostics in one service and reuse history helpers for management responses.
- Split management registration, compact history, Research execution, and creation result handling while preserving the existing tool contracts. [Doctor consolidation](https://github.com/Luckycat133/gemini-web-mcp/commit/fb11c58) · [Final shared implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/0cf9601)

## [0.12.1] - 2026-08-23

Assist compatibility and shared implementation.

### Fixed

- Accept the SDK's `READ_CHAT` and `LIST_CONVERSATION_TURNS` enum layouts.
- Harden source filtering for percent-encoded favicon paths, invalid hostnames, and blank titles. Normalize URLs before deduplication. [History compatibility](https://github.com/Luckycat133/gemini-web-mcp/commit/f43df2d) · [Source extraction](https://github.com/Luckycat133/gemini-web-mcp/commit/41da032)

## [0.12.0] - 2026-08-23

Focused assistance.

### Added

- Introduce `gemini-mcp-assist` with Ask, grounded search, image understanding, mixed-input understanding, and asynchronous Research.
- Report observed search grounding and individual outcomes for up to 16 typed inputs.
- Ship the Assist Skill and verify its installed stdio interface in modern and legacy negotiation. [Assist implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/fcc4493)

## [0.11.3] - 2026-08-13

Research source-host filtering.

### Security

- Parse source URLs and match exact Google asset hostnames, preventing path, userinfo, or lookalike-domain text from affecting source classification. [Source URL fix](https://github.com/Luckycat133/gemini-web-mcp/commit/f0c738c)

## [0.11.2] - 2026-08-13

Distribution license and version consistency.

### Fixed

- Include AGPL-3.0-only metadata and license text in wheel and source archives. Align package, Skill, banner, and asset versions. [License packaging](https://github.com/Luckycat133/gemini-web-mcp/commit/e090cf6) · [Version consistency](https://github.com/Luckycat133/gemini-web-mcp/commit/4341253)

## [0.11.1] - 2026-08-09

Browser and cleanup hardening.

### Fixed

- Bound macOS browser credential lookup and avoid Keychain prompts during offline protocol checks.
- Require positive read-back for deletion and protect pending conversation cleanup. [Workflow hardening](https://github.com/Luckycat133/gemini-web-mcp/commit/f6819ee)

## [0.11.0] - 2026-08-03

Installation and release verification.

### Added

- Add credential-free onboarding, four client configuration examples, and opt-in image verification.
- Add an independent compatibility canary with read-only probes and sanitized reports.
- Verify wheel, source archive, Skill assets, license contents, and package versions in CI.

[Onboarding implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/50c5a31) · [Canary implementation](https://github.com/Luckycat133/gemini-web-mcp/commit/a73db59)

A separate 2026-08-08 authorized local run observed text, session, history, and delete behavior. It was not recorded as a dedicated-account full canary. CI and package checks are offline evidence, and current Gemini behavior is never inferred from those gates.

## [0.10.0] - 2026-08-03

MCP SDK v2 adaptation.

### Changed

- Replace the FastMCP runtime boundary with a project-owned adapter over MCP SDK v2.
- Adopt structured results, output schemas, discovery, and modern/legacy negotiation while preserving tool response text. [SDK migration](https://github.com/Luckycat133/gemini-web-mcp/commit/957b811)

## [0.9.2] - 2026-08-03

Consistent failure reporting across MCP output formats.

### Fixed

- Align an explicit error-code prefix in compatibility text with the attached typed failure, preventing one response from advertising conflicting error categories.
- Export the shared failure renderer for adapters that need the same behavior. [Renderer correction](https://github.com/Luckycat133/gemini-web-mcp/commit/12119d0) · [Adapter export](https://github.com/Luckycat133/gemini-web-mcp/commit/de93849)

## [0.9.1] - 2026-08-03

Conversation retention and cleanup.

### Changed

- Share retention metadata and cleanup state across primary and compact chat/session paths.
- Distinguish cleanup scheduling from verified deletion and preserve active-session ownership. [Lifecycle changes](https://github.com/Luckycat133/gemini-web-mcp/commit/a68eafd)

## [0.9.0] - 2026-08-02

Shared results, artifacts, and RPC contracts.

### Added

- Add typed domain results and errors and stable identities for remote, local, queued, empty, and failed artifacts.
- Centralize evidence-backed management RPC contracts and parsers with success, empty, rejection, and changed-shape fixtures.

### Changed

- Share chat and management application services across primary and compact adapters. [Results](https://github.com/Luckycat133/gemini-web-mcp/commit/f08649b) · [Artifacts](https://github.com/Luckycat133/gemini-web-mcp/commit/e814246) · [RPC registry](https://github.com/Luckycat133/gemini-web-mcp/commit/60e257f)

## [0.8.0] - 2026-08-02

Shared client and session lifecycle.

### Fixed

- Share asynchronous client initialization across callers and isolate it from individual cancellation or stale completion after reset.
- Use opaque session handles, serialize sends, and distinguish single-session reset from all-session reset. [Initialization](https://github.com/Luckycat133/gemini-web-mcp/commit/19aea1a) · [Sessions](https://github.com/Luckycat133/gemini-web-mcp/commit/fd40357)

## [0.7.1] - 2026-08-01

Legacy SDK compatibility.

### Fixed

- Cap the existing FastMCP implementation at `mcp<2` pending migration.
- Synchronize package and runtime banners during the original `2.2.0` to `1.3.0` renumbering. [Original dependency and version change](https://github.com/Luckycat133/gemini-web-mcp/commit/28681e7820822656c0ab92ae07ab8223c2a91ba5)

## [0.7.0] - 2026-07-18

Compact-server maintenance.

### Changed

- Split account, schedule, session, and Research dispatch into smaller handlers.
- Align Skills with discovery and reference conventions and share manifest and rendering data.

### Fixed

- Protect client initialization and Prompt manager creation with locks. Expand direct lifecycle and mutation regression coverage. [Original refactor](https://github.com/Luckycat133/gemini-web-mcp/commit/573eddefd00995cc64c9a333de8baac800e8bdf6)

## [0.6.1] - 2026-07-04

Distribution automation.

### Added

- Build wheel, source archive, and standalone Skill ZIP together. Include documentation and evaluations in source archives and publish an installation guide. [Original asset build change](https://github.com/Luckycat133/gemini-web-mcp/commit/ad3177f6a0b4372cd9addb25663b943f963e5251)

## [0.6.0] - 2026-07-04

Public runtime Skill.

### Added

- Add the discoverable public Skill directory, GitHub installation instructions, and consistency checks for public and local copies. [Original Skill distribution](https://github.com/Luckycat133/gemini-web-mcp/commit/20a44eaf16069850eebf05ac17c1c57f6a12f941)

## [0.5.1] - 2026-07-04

Attachment and partial-update safety.

### Fixed

- Validate local attachments before dispatch through primary and compact tools.
- Schedule cleanup for compact chat and media paths and preserve fields omitted from a partial Gem update. [Tool safety diff](https://github.com/Luckycat133/gemini-web-mcp/commit/9162126)

## [0.5.0] - 2026-07-04

Notebook organization and scheduling.

### Added

- List native Notebooks and their chats, and move an existing chat to an exact Notebook with verification.
- Create, list, inspect, and delete daily schedules through separate read and administration profiles.
- Add multi-source history coverage and report-derived content workflows. [Original management iteration](https://github.com/Luckycat133/gemini-web-mcp/commit/7ead82cbdd286c9376ae0eccf757f7da44bee0b5)

## [0.4.0] - 2026-06-27

Account reads and diagnostics.

### Added

- Add history search, reads, export, account inventory, and bounded pagination.
- Add browser profile selection, Doctor diagnostics, and dry-run cleanup of marked test artifacts.

### Changed

- Scope profile catalogs and expose MCP privacy and mutation annotations. [Account groundwork](https://github.com/Luckycat133/gemini-web-mcp/commit/1b3d017) · [Doctor and cleanup](https://github.com/Luckycat133/gemini-web-mcp/commit/f949c3c)

## [0.3.0] - 2026-05-23

Web model and tool routing. This is a reconstructed local milestone, not the published `v0.3.0` release of 2026-11-22. The original May date and scope numbering remain intact; see the [archive distinction](version-history.md#reconstructed-local-030-scope-2026-05-23).

### Changed

- Make `core` the default and keep local Prompt management opt-in.
- Align model aliases and image/music routing with the observed Web interface. Keep thinking separate from model selection.

### Removed

- Remove the low-value feature enumeration tool. [Original Web alignment](https://github.com/Luckycat133/gemini-web-mcp/commit/e1da89c)

## [0.2.2] - 2026-05-17

Tool-group registration and input validation.

### Fixed

- Expand requested tool groups through one selection set and register the image compatibility group only when media registration has not already supplied it.
- Validate file paths and URLs before initializing the remote client, so invalid input fails locally. [Registration and validation diff](https://github.com/Luckycat133/gemini-web-mcp/commit/c2c2f53)

## [0.2.1] - 2026-05-10

Early model and import compatibility.

### Fixed

- Correct the Pro model selector and capacity settings used by the early client.
- Restore the image-module import through a compatibility alias to media registration and add import coverage. [Compatibility diff](https://github.com/Luckycat133/gemini-web-mcp/commit/d6ad449)

## [0.2.0] - 2026-05-05

Modular server and expanded workflows.

### Added

- Add modular chat/session, media, file/URL analysis, Research, and management entrypoints.

### Changed

- Split server registration, client setup, model constants, and tool modules. [Original package source](https://github.com/Luckycat133/gemini-web-mcp/commit/47f9c57d10710d379e395584b104f404653307fb)

## [0.1.0] - 2026-05-05

Initial package.

### Added

- Add the MCP package scaffold, basic authentication, and conversations. [Original package source](https://github.com/Luckycat133/gemini-web-mcp/commit/323d738bdb3ebccd920ec8431fa56af4b32a70b2)
