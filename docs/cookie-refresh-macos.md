# macOS background Cookie synchronization

`gemini-web-cli refresh-cookies` reads a logged-in browser, verifies the exact Cookie jar against the bound Gemini account, and atomically publishes the shared private cache. A Terminal success does not prove a background process has permission to read Chrome.

The optional native helper provides a fixed permission target instead of granting access to every release's Python entrypoint. It runs the existing CLI every five minutes, retries failures after one minute, and never executes generation requests. It preserves the previous verified cache on failed refresh. **It synchronizes Cookies Chrome has renewed; it does not drive browser-side rotation or guarantee session renewal while Chrome is inactive or signed out.**

## Install and authorize

From this repository on macOS with Xcode Command Line Tools:

```sh
.venv/bin/python scripts/install_cookie_refresh_macos.py --start
```

This builds and ad-hoc signs `~/Applications/Gemini Cookie Refresh.app`, then installs `~/Library/LaunchAgents/com.gemini-web-mcp.cookie-refresh.plist`. LaunchServices starts the App as the owner of its CLI child. The production build fixes the CLI path at `~/.local/bin/gemini-web-cli`; arbitrary executable overrides exist only in a separately compiled test build.

The user must add **Gemini Cookie Refresh.app** in System Settings → Privacy & Security → Full Disk Access, then enable it. If Keychain prompts during refresh, confirm the requesting refresh process is accessing **Chrome Safe Storage**, account **Chrome**, before allowing it. These permissions cannot be silently granted by the installer. The helper uses Chrome's `Default` profile unless `GEMINI_BROWSER_COOKIE_PROFILE` is explicitly provided to the application environment. It does not switch accounts.

An unchanged helper is reused with its existing signature. If its source changes, stop it first, rebuild with `--replace --start`, and recheck the system permission grant; an ad-hoc rebuild may invalidate the old grant. The helper and its LaunchAgent are separate from the API gateway, so a gateway update does not rebuild the permission-owning App.

## Verify actual background recovery

```sh
cat ~/.local/state/gemini-web-mcp/cookie-refresh/status.json
launchctl print gui/$(id -u)/com.gemini-web-mcp.cookie-refresh
curl -fsS http://127.0.0.1:18090/health
```

The receipt contains only `ok`, `verified`, a stable error code on failure, UTC timestamps, mode and PID. It is mode `0600`, in a `0700` directory. Require a fresh `checked_at`, `mode: service`, a live matching process, and `ok: true`, `verified: true`. An old receipt is not current success. The helper waits at most 90 seconds for a probe, then terminates its own CLI, with a short grace before forcing that process to exit. Single-instance locking prevents overlapping workers.

After success, make one real request through the original API/client and verify its result. A newer same-account cache bypasses the gateway's authentication backoff without requiring a restart. Resume the original task only after checking its latest state; an unknown accepted generation must not be resubmitted. Unit tests or a Terminal-only refresh cannot establish permission recovery or long-term browser renewal. Observe at least one genuine browser credential change before claiming ongoing synchronization works across rotation.

`BROWSER_COOKIE_ACCESS_DENIED` means the actual helper context is still denied. `BROWSER_COOKIE_ACCOUNT_MISMATCH` requires resolving the account selection without replacing another account's cache. `REFRESH_FAILED` can include rejected/expired browser credentials: restore the logged-in Chrome session through an authorized browser path, then let the helper verify it. Raw Cookies are never requested or stored in status receipts, arguments or logs.

## Stop or replace

```sh
launchctl bootout gui/$(id -u)/com.gemini-web-mcp.cookie-refresh
```

Check the PID in the receipt and its full executable path, then terminate that exact helper process if it remains alive. Do not kill unrelated Python, Chrome or Gemini processes. The installer refuses `--replace` while the helper is running. To prevent future login starts, move only this installed LaunchAgent out of `~/Library/LaunchAgents`; preserve the shared verified Cookie cache. Removing the helper does not revoke macOS privacy grants; the user can remove its entry in System Settings.
