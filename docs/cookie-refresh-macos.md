# macOS on-demand Cookie recovery

`gemini-web-cli refresh-cookies` reads a logged-in browser, verifies the exact Cookie jar against the bound Gemini account, and atomically publishes the shared private cache. A Terminal success does not prove a background process has permission to read Chrome.

The optional native helper provides a fixed permission target. The API wakes it **only during authentication recovery** and runs it once. There is no periodic Cookie validation or automatic login refresh. Network errors, generation 502s and quota failures do not require Cookie refresh. Background metadata scans cannot wake the helper. Concurrent requests join through a separate cross-process request lock.

This synchronizes credentials Chrome has renewed; it does not drive browser-side rotation or guarantee session renewal while Chrome is inactive or signed out. It never generates a Chat or Task.

## Install and authorize

From this repository on macOS with Xcode Command Line Tools:

```sh
.venv/bin/python scripts/install_cookie_refresh_macos.py --start
```

The installer reuses `~/Applications/Gemini Cookie Refresh.app` when its source is unchanged, preserving its signature and existing privacy grant. It installs `~/Library/LaunchAgents/com.gemini-web-mcp.cookie-refresh.plist` with `open -g -W <app> --args --once`, `KeepAlive=false`, `RunAtLoad=false`, and no schedule. The job remains loaded and idle until a known authentication error requests it. LaunchServices starts the App as the owner of its CLI child.

Migration from the known older five-minute service stops that exact job and verifies the receipt PID's executable path before terminating the old helper. Merely changing the plist would leave the App's old timer running. Migration does not rebuild the App or request new permissions. Do not launch the legacy App directly without `--once`, which would use its old internal timer; use the configured job.

For a new installation, add **Gemini Cookie Refresh.app** in System Settings → Privacy & Security → Full Disk Access. If Keychain prompts, confirm the requesting refresh process is accessing **Chrome Safe Storage**, account **Chrome**, before allowing it. These grants require user action. The helper uses Chrome's `Default` profile unless its environment explicitly selects another profile. It does not switch accounts.

If the helper source changes, stop it first, rebuild with `--replace --start`, and recheck its permission grant. An ad-hoc rebuild may invalidate the old grant. Gateway updates do not rebuild an unchanged App.

## Verify actual recovery

```sh
launchctl print gui/$(id -u)/com.gemini-web-mcp.cookie-refresh
cat ~/.local/state/gemini-web-mcp/cookie-refresh/status.json
curl -fsS http://127.0.0.1:18090/health
```

An idle job and no live helper PID are expected. During authentication recovery, the caller starts the existing job without `kickstart -k`, then waits up to 95 seconds for a new verified same-account snapshot. A cancelled caller ends observation without killing the helper. Failed refreshes preserve the previous cache and active sessions. The CLI does not call the wake-up path, preventing recursive launches.

The private `0600` receipt contains only `ok`, `verified`, a stable error code on failure, UTC timestamps, mode and PID. A completed run has `mode: once`, `ok: true`, `verified: true`, and no `next_attempt_at`; its PID normally exits. An old successful receipt or a successful `launchctl` exit alone does not establish current recovery. Publication must produce a new cache signature belonging to the original account. New verified credentials bypass the gateway's authentication backoff without requiring a restart.

After recovery, verify a real request through the original client and inspect the latest task state before continuing. An accepted turn with unknown outcome is not automatically resubmitted. Confirmed terminal native Chat generic failures with no tools, images or downstream output may retry three times after 2/5/10 seconds, retaining model, native protocol and full context. Persistent upstream failures are returned unchanged; refreshing Cookies cannot fix a model that also fails on the native webpage.

For helper permission failures, use the new one-shot receipt rather than a denied ordinary Python reader to identify the actual failing context. Resolve an account mismatch without replacing another account's cache. Raw Cookies never belong in status receipts, command arguments, logs or chat.

## Stop

```sh
launchctl bootout gui/$(id -u)/com.gemini-web-mcp.cookie-refresh
```

If a helper remains alive, verify its exact executable path and receipt PID before terminating it. Do not kill unrelated Python, Chrome or Gemini processes. To prevent loading at login, move only this installed LaunchAgent out of `~/Library/LaunchAgents`; preserve the shared verified Cookie cache. Remove its privacy grant separately in System Settings if desired.

Detached Web workers retain an explicit locator for the parent verified browser snapshot while keeping their SDK cookie caches private. Authentication recovery still checks the original account. Clearing a worker SDK cache does not delete the shared verified snapshot.
