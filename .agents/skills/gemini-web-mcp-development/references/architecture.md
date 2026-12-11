# Two Business Surfaces and Shared Services

The installed `gemini-web-mcp` command exposes eight function tools: `ask-gemini`,
`generate-image`, `generate-video`, `generate-music`, `run-research`, `run-task`,
`get-operation` and `check-quota`. The independent account MCP starts with
`python -I -m src.surfaces.account` and exposes six `gemini_` tools for explicit
history, chat organization/deletion, Notebooks and read-only Task metadata.
`gemini-web-cli` is the account management CLI, not a stdio MCP command.
These are the entrypoints in the current `pyproject.toml` and client examples.

`ask-gemini` with `notebook_ids` starts background ordinary Chat
(`execution_mode="chat"`); `run-task` explicitly starts Task
(`execution_mode="task"`). Both preserve their original operation handle.
Account `gemini_notebooks` defaults to source-picker metadata;
`source="gemini"` selects the project view for chat listing and moves.
Do not guess a conversion between their IDs. Default `gemini_tasks` is read-only.
External app mutations require independent verification.

`python -I -m src.server` selects the function surface when `GEMINI_TOOLS` is
absent. Explicit `function-full` and `account-full` retain their previous
17-tool contracts, including `gemini_ask`, `gemini_run_task` and
`gemini_create_media` on function-full. Assist (`python -I -m src.surfaces.assist`)
and compact (`python -I -m src.skill_server`) remain compatibility modules.
Cookie, Doctor and local Prompts are outside both business MCP catalogs.

Adapters own schemas, annotations and rendering. Shared `src/services/` owns workflows; `src/domain/` owns results and artifacts; `src/infrastructure/` owns evidenced RPC contracts and operation metadata. Neither server imports business behavior from another adapter. Preserve exact model selection, operation identity and cleanup guard across restarts and clients.

Function media, Task and Notebook-backed Chat starts always return a background handle; Deep Research defaults to background. Poll the same handle. No cancellation is promised. Artifact success requires local verification; report completion requires a ready nonempty document. Task and Notebook Chat workers verify the exact completed reply, save the full local answer Artifact and verify its identity before owned-chat cleanup. Task also atomically records its full recognized native file inventory; every attachment must verify before cleanup. Changed shapes, download failures and missing files preserve protection or partial results. Result retrieval can use verified local files after restart without regenerating. `audio_overview` is a script and `custom_app` an application specification, not audio generation or deployment.

Ordinary sessions remain process-local. An uncertain turn blocks new prompts; exact-turn `recover_only` reads do not replay generation or accept the SDK's latest-reply fallback. Active and in-flight sessions remain protected against stale cleanup timers. Native App setup cards require attention rather than a fabricated input choice. Before dispatch, client authentication requires fresh user-status evidence; extracting a Cookie or returning from SDK init is insufficient.

`gemini_cleanup` is limited to MCP-owned ledger entries. Do not select or delete by title. Notebook objects and sources are not temporary owned chats. Account reads and mutations require explicit user intent and mutation verification. Unresolved background operations retain cleanup protection. A legacy report response without a saved local Artifact may no longer be recoverable after remote cleanup.

The operation store keeps IDs, states and verified local artifact locators, not Cookies, prompts, reports or raw responses. Preserve seven-day retention and restart and cross-client resume without duplicate generation. Do not expose a global unbounded operation list.
