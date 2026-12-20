"""Install a verified wheel behind stable user-local MCP commands."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SIBLING_PACKAGES = ("gemini-auto-approver", "gemini-web-core", "gemini-web-gateway")
COMMANDS = ("gemini-web-mcp", "gemini-web-cli", "gemini-web-gateway", "gemini-auto-approve")
LEGACY_COMMANDS = (
    "gemini-mcp-function",
    "gemini-mcp-account",
    "gemini-mcp-server",
    "gemini-mcp-assist",
    "gemini-mcp-skill-server",
    "gemini-mcp-onboarding",
)


def run(*args: str, env: dict[str, str] | None = None, cwd: Path = ROOT) -> str:
    return subprocess.check_output(args, text=True, cwd=cwd, env=env)


def _build_sibling_wheels(uv: str, out_dir: Path, *, offline: bool) -> list[Path]:
    options = ("--offline",) if offline else ()
    built: list[Path] = []
    for name in SIBLING_PACKAGES:
        repo_dir = ROOT.parent / name
        if not (repo_dir / "pyproject.toml").is_file():
            continue
        before = set(out_dir.glob("*.whl"))
        run(uv, "build", *options, "--wheel", "--out-dir", str(out_dir), cwd=repo_dir)
        after = sorted(set(out_dir.glob("*.whl")) - before)
        built.extend(after)
    return built


def install_runtime(
    uv: str,
    wheel: Path,
    releases: Path,
    *,
    offline: bool,
    extra_wheels: list[Path] | None = None,
) -> tuple[Path, str]:
    hasher = hashlib.sha256()
    for artifact in (wheel, *(extra_wheels or ())):
        with artifact.open("rb") as source:
            hasher.update(hashlib.file_digest(source, "sha256").digest())
    digest = hasher.hexdigest()
    runtime = releases / digest[:16]
    verified = runtime / "wheel.sha256"
    if verified.is_file() and verified.read_text().strip() == digest:
        return runtime, digest
    if runtime.exists():
        raise RuntimeError(f"Incomplete runtime exists at {runtime}")

    options = ("--offline",) if offline else ()
    find_links = ("--find-links", str(wheel.parent)) if extra_wheels else ()
    targets = [f"{wheel}[all]", *(str(item) for item in (extra_wheels or ()))]
    try:
        run(uv, "venv", *options, "--python", sys.executable, str(runtime))
        run(uv, "pip", "install", *options, *find_links, "--python", str(runtime / "bin/python"), *targets)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GEMINI_") and key != "PYTHONPATH"}
        env.update(GEMINI_BROWSER_AUTO_LOAD="false", GEMINI_AUTO_REFRESH="false")
        entrypoints = runtime / "bin"
        with tempfile.TemporaryDirectory(prefix="gemini-update-preflight-") as scratch:
            env["GEMINI_COOKIE_PATH"] = str(Path(scratch) / "cookies")
            env["PATH"] = str(entrypoints) + os.pathsep + env.get("PATH", os.defpath)
            result = json.loads(run(str(entrypoints / "python"), "-m", "src.onboarding", "preflight", env=env))
            if result.get("status") != "ok" or result.get("enabled_tools") != 8 or result.get("text_tool") != "ask-gemini":
                raise RuntimeError("The installed gemini-web-mcp server did not pass MCP preflight")
            run(str(entrypoints / "python"), str(ROOT / "scripts/smoke_mcp_protocol.py"), env=env)
        verified.write_text(digest + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(runtime, ignore_errors=True)
        raise
    return runtime, digest


def _active_release_names(releases: Path) -> set[str]:
    """Return release directory names currently referenced by live processes."""
    prefix = f"{releases}/"
    try:
        output = subprocess.check_output(["ps", "-Ao", "command"], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return set()
    active: set[str] = set()
    for line in output.splitlines():
        idx = line.find(prefix)
        if idx == -1:
            continue
        rest = line[idx + len(prefix):]
        name = rest.split("/", 1)[0].split(None, 1)[0]
        if name:
            active.add(name)
    return active


def prune_old_releases(releases: Path, *, current: Path, keep: int = 3) -> list[str]:
    """Remove unused historical release venvs while preserving current, active, and recent releases."""
    protected = {current.name} | _active_release_names(releases)
    candidates = [
        entry
        for entry in releases.iterdir()
        if entry.is_dir() and not entry.is_symlink()
    ]
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    for recent in candidates[: max(1, keep)]:
        protected.add(recent.name)
    removed: list[str] = []
    for entry in candidates:
        if entry.name in protected:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed.append(entry.name)
    return removed


_LAUNCHCTL_PROGRAM_RE = re.compile(r"^\s*program\s*=\s*(.+?)\s*$", re.MULTILINE)
_LAUNCHCTL_ARGUMENTS_RE = re.compile(r"^\s*arguments\s*=\s*\{\n(.*?)^\s*\}", re.MULTILINE | re.DOTALL)


def _parse_launchctl_program(output: str) -> str | None:
    """Extract the loaded `program = ...` path from `launchctl print` output."""
    match = _LAUNCHCTL_PROGRAM_RE.search(output)
    if not match:
        return None
    program = match.group(1).strip()
    return program or None


def _parse_launchctl_arguments(output: str) -> list[str] | None:
    """Extract the loaded `arguments = { ... }` array from `launchctl print` output."""
    match = _LAUNCHCTL_ARGUMENTS_RE.search(output)
    if not match:
        return None
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


def _plist_expected_spec(plist_path: Path) -> tuple[str | None, list[str] | None]:
    """Read expected (program, program_arguments) from a LaunchAgent plist on disk."""
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None, None
    if not isinstance(data, dict):
        return None, None
    raw_args = data.get("ProgramArguments")
    program_args = (
        [item for item in raw_args if isinstance(item, str)]
        if isinstance(raw_args, list) and raw_args and all(isinstance(item, str) for item in raw_args)
        else None
    )
    raw_program = data.get("Program")
    if isinstance(raw_program, str) and raw_program.strip():
        program = raw_program.strip()
    elif program_args and program_args[0].strip():
        program = program_args[0].strip()
    else:
        program = None
    return program, program_args


def _reload_launch_agent(
    uid: int,
    label: str,
    *,
    launch_agents_dir: Path | None = None,
    kickstart_if_in_sync: bool = True,
) -> bool:
    """Reload a loaded LaunchAgent, using bootout+bootstrap when disk plist drifted from launchd."""
    domain = f"gui/{uid}"
    target = f"{domain}/{label}"
    check = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
    if check.returncode != 0:
        return False

    plist_path = (launch_agents_dir or (Path.home() / "Library/LaunchAgents")) / f"{label}.plist"
    loaded_program = _parse_launchctl_program(check.stdout or "")
    loaded_args = _parse_launchctl_arguments(check.stdout or "")
    expected_program, expected_args = _plist_expected_spec(plist_path) if plist_path.is_file() else (None, None)

    program_drifted = bool(expected_program and loaded_program != expected_program)
    args_drifted = bool(expected_args is not None and loaded_args is not None and loaded_args != expected_args)
    if plist_path.is_file() and (program_drifted or args_drifted):
        subprocess.run(["launchctl", "bootout", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        boot = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if boot.returncode != 0:
            time.sleep(0.3)
            boot = subprocess.run(
                ["launchctl", "bootstrap", domain, str(plist_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return boot.returncode == 0

    if not kickstart_if_in_sync:
        return True
    kick = subprocess.run(
        ["launchctl", "kickstart", "-k", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    return kick.returncode == 0


def _restart_gateway_if_loaded() -> bool:
    """Restart loaded macOS user LaunchAgents, re-bootstrapping any whose plist drifted on disk."""
    if sys.platform != "darwin":
        return False
    uid = os.getuid()
    gateway_restarted = False
    for label in ("com.gemini-web-mcp.gateway", "com.gemini-auto-approver.watch"):
        ok = _reload_launch_agent(uid, label, kickstart_if_in_sync=True)
        if label == "com.gemini-web-mcp.gateway":
            gateway_restarted = ok
    # Re-bootstrap one-shot cookie-refresh helper ONLY if its plist drifted (never spuriously kickstart it).
    _reload_launch_agent(uid, "com.gemini-web-mcp.cookie-refresh", kickstart_if_in_sync=False)
    return gateway_restarted


def _touch_mcp_configs() -> list[str]:
    """Touch host MCP config files so watchers (e.g. Antigravity) reload cleanly without manual clicks."""
    touched: list[str] = []
    for candidate in (
        Path.home() / ".gemini/config/mcp_config.json",
        Path.home() / ".gemini/antigravity/mcp_config.json",
    ):
        if candidate.is_file():
            try:
                os.utime(candidate, None)
                touched.append(str(candidate))
            except OSError:
                pass
    return touched


def _refresh_stale_mcp_processes(releases: Path, *, current: Path) -> dict[str, list[Any]]:
    """Clean orphaned MCP processes and trigger clean reload for Antigravity/Codex.

    Only terminates old-release stdio processes whose parent is a known auto-respawn
    host (Antigravity.app, CodexCLI.app, or launchd PID 1) and that do not own
    an active src.operation_worker child.
    """
    out = subprocess.check_output(["ps", "-Ao", "pid,ppid,command"], text=True, stderr=subprocess.DEVNULL)
    procs: dict[int, tuple[int, str]] = {}
    for line in out.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), parts[2])
    worker_parents = {ppid for _pid, (ppid, cmd) in procs.items() if "src.operation_worker" in cmd}
    refreshed: list[int] = []
    skipped_busy: list[int] = []
    prefix = f"{releases}/"
    current_prefix = f"{current}/"
    for pid, (ppid, cmd) in procs.items():
        if prefix not in cmd or current_prefix in cmd or not cmd.rstrip().endswith("/gemini-web-mcp"):
            continue
        parent_cmd = procs.get(ppid, (0, ""))[1]
        is_auto_respawn_host = (
            "Antigravity.app" in parent_cmd
            or "CodexCLI.app" in parent_cmd
            or ppid == 1
        )
        if not is_auto_respawn_host:
            continue
        if pid in worker_parents:
            skipped_busy.append(pid)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            refreshed.append(pid)
        except ProcessLookupError:
            pass
    touched = _touch_mcp_configs() if refreshed else []
    return {"refreshed": refreshed, "skipped_busy": skipped_busy, "touched_configs": touched}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", type=Path, help="Install an already built wheel")
    parser.add_argument("--offline", action="store_true", help="Use uv's local cache")
    parser.add_argument(
        "--refresh-mcp",
        action="store_true",
        help="Send SIGTERM to idle old-release stdio MCP processes under auto-respawning hosts",
    )
    args = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required")

    home = Path.home()
    shared = home / ".local/share/gemini-web-mcp"
    releases = shared / "releases"
    commands = home / ".local/bin"
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    commands.mkdir(parents=True, exist_ok=True)

    with (shared / "install.lock").open("a+") as lock, tempfile.TemporaryDirectory(prefix="gemini-local-wheel-") as temp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = shared / "current"
        if current.exists() and not current.is_symlink():
            raise SystemExit(f"Expected a runtime symlink at {current}")
        for name in COMMANDS:
            link = commands / name
            target = current / "bin" / name
            if os.path.lexists(link) and (not link.is_symlink() or link.readlink() != target):
                raise SystemExit(f"Conflicting local command exists at {link}")

        extra_wheels: list[Path] = []
        if args.wheel is None:
            options = ("--offline",) if args.offline else ()
            shutil.rmtree(ROOT / "build", ignore_errors=True)
            extra_wheels = _build_sibling_wheels(uv, Path(temp), offline=args.offline)
            run(uv, "build", *options, "--wheel", "--out-dir", temp)
            wheels = list(Path(temp).glob("gemini_mcp_server-*.whl"))
            if len(wheels) != 1:
                raise SystemExit("Expected one Gemini MCP wheel")
            wheel = wheels[0]
        else:
            wheel = args.wheel.resolve(strict=True)
        runtime, digest = install_runtime(uv, wheel, releases, offline=args.offline, extra_wheels=extra_wheels)
        with tempfile.TemporaryDirectory(prefix="activate-", dir=shared) as stage:
            pointer = Path(stage) / "current"
            pointer.symlink_to(runtime, target_is_directory=True)
            pointer.replace(current)
        for name in COMMANDS:
            link = commands / name
            if not os.path.lexists(link):
                link.symlink_to(current / "bin" / name)
        for legacy in LEGACY_COMMANDS:
            link = commands / legacy
            if os.path.islink(link):
                resolved = str(link.readlink())
                if "gemini-web-mcp" in resolved:
                    link.unlink()
        gateway_restarted = _restart_gateway_if_loaded()
        refresh_info = (
            _refresh_stale_mcp_processes(releases, current=runtime)
            if args.refresh_mcp
            else {"refreshed": [], "skipped_busy": []}
        )
        pruned = prune_old_releases(releases, current=runtime, keep=3)
        print(
            json.dumps(
                {
                    "status": "ok",
                    "wheel_sha256": digest,
                    "commands": str(commands),
                    "runtime": str(runtime),
                    "gateway_restarted": gateway_restarted,
                    "refreshed_mcp_pids": refresh_info["refreshed"],
                    "skipped_busy_mcp_pids": refresh_info["skipped_busy"],
                    "pruned_releases": len(pruned),
                }
            )
        )


if __name__ == "__main__":
    main()
