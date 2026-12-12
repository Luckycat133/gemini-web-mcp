#!/usr/bin/env python3
"""Build a fixed, permission-owning macOS Cookie refresh app and optionally start it."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time

LABEL = "com.gemini-web-mcp.cookie-refresh"
APP_NAME = "Gemini Cookie Refresh.app"
BINARY = "GeminiCookieRefresh"


def build_app(destination: Path, *, replace: bool = False) -> None:
    source = Path(__file__).parent / "macos_cookie_refresh" / "main.swift"
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    info_path = destination / "Contents/Info.plist"
    if info_path.is_file():
        existing = plistlib.loads(info_path.read_bytes())
        if existing.get("RefreshSourceSHA256") == source_digest:
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(destination)], check=True)
            return  # Preserve this installation's signing identity and grants.
        if not replace:
            raise SystemExit("Helper source changed. Use --replace after stopping the helper; recheck its macOS permission grant.")
        if existing.get("CFBundleIdentifier") != LABEL:
            raise SystemExit("Refusing to replace an unrelated application.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".cookie-refresh-build-", dir=destination.parent) as temporary:
        app = Path(temporary) / APP_NAME
        binary = app / "Contents/MacOS" / BINARY
        binary.parent.mkdir(parents=True)
        subprocess.run(["/usr/bin/xcrun", "swiftc", "-O", "-framework", "AppKit", str(source), "-o", str(binary)], check=True)
        info = {
            "CFBundleExecutable": BINARY, "CFBundleIdentifier": LABEL, "CFBundleName": "Gemini Cookie Refresh",
            "CFBundlePackageType": "APPL", "CFBundleVersion": "1", "CFBundleShortVersionString": "0.1.0",
            "LSMinimumSystemVersion": "13.0", "LSUIElement": True, "NSPrincipalClass": "NSApplication",
            "RefreshSourceSHA256": source_digest,
        }
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", LABEL, str(app)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(app)], check=True)
        if destination.exists():
            previous = Path(temporary) / "previous.app"
            destination.rename(previous)
            try:
                shutil.move(str(app), str(destination))
            except BaseException:
                previous.rename(destination)
                raise
        else:
            shutil.move(str(app), str(destination))


def start_service(app: Path) -> None:
    agent = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    payload = {
        "Label": LABEL,
        "ProgramArguments": ["/usr/bin/open", "-g", "-W", str(app), "--args", "--once"],
        "RunAtLoad": False, "KeepAlive": False,
        "LimitLoadToSessionType": "Aqua", "ProcessType": "Background",
        "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null",
    }
    encoded = plistlib.dumps(payload)
    target = f"gui/{os.getuid()}/{LABEL}"
    if agent.exists() and agent.read_bytes() != encoded:
        previous = plistlib.loads(agent.read_bytes())
        if previous.get("Label") != LABEL or previous.get("ProgramArguments") != ["/usr/bin/open", "-g", "-W", str(app)]:
            raise SystemExit(f"An existing service has different settings: {agent}")
        # Migrate only this known legacy timer. Changing open's arguments does
        # not stop an already-running App's internal five-minute Timer.
        receipt = Path.home() / ".local/state/gemini-web-mcp/cookie-refresh/status.json"
        try:
            pid = int(json.loads(receipt.read_text())["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            pid = 0
        executable = str(app / "Contents/MacOS" / BINARY)
        command = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
        owned = pid > 1 and (command.stdout.strip() == executable or command.stdout.strip().startswith(executable + " "))
        subprocess.run(["/bin/launchctl", "bootout", target], capture_output=True)
        if owned:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(40):
                remaining = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
                if remaining.returncode != 0 or remaining.stdout.strip().startswith("Z"):
                    break
                time.sleep(0.05)
            else:
                raise SystemExit("The legacy helper did not exit; refusing to start a second worker.")
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_bytes(encoded)
    agent.chmod(0o600)
    existing = subprocess.run(["/bin/launchctl", "print", target], capture_output=True)
    if existing.returncode != 0:
        subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(agent)], check=True)
    print(f"Installed on-demand service (no timer): {agent}")
    print(f"Permission target: {app}")
    print(f"Receipt: {Path.home()}/.local/state/gemini-web-mcp/cookie-refresh/status.json")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path, default=Path.home() / "Applications" / APP_NAME)
    parser.add_argument("--start", action="store_true", help="Install and start the login-session LaunchAgent.")
    parser.add_argument("--replace", action="store_true", help="Replace this helper after stopping it; recheck its macOS permission grant.")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This helper requires macOS.")
    app = args.app.expanduser().resolve()
    if args.replace:
        running = subprocess.run(["/usr/bin/pgrep", "-x", BINARY], capture_output=True)
        if running.returncode == 0:
            parser.error("Stop the cookie-refresh LaunchAgent and application before --replace.")
    build_app(app, replace=args.replace)
    print(f"Verified app: {app}")
    if args.start:
        start_service(app)


if __name__ == "__main__":
    main()
