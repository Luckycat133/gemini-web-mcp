"""Explicit auth-free verification environment for the installed MCP entrypoint.

This is not a runtime/approval mode. Only the unified server's blank-input
contract may execute in the marked verification server; normal startup and
all account workflows retain their existing lifecycle.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

VERIFICATION_ENV = "GEMINI_MCP_OFFLINE_VERIFICATION"
VERIFICATION_SERVER_NAME = "gemini-web-mcp-offline-verification"


def verification_requested() -> bool:
    value = os.environ.get(VERIFICATION_ENV, "")
    if value not in {"", "1"}:
        raise ValueError("Invalid offline verification marker; refusing server startup.")
    return value == "1"


def reject_unsupported_verification() -> None:
    if verification_requested():
        raise ValueError("Offline verification is supported only by the unified function entrypoint.")


def offline_environment(
    *, profile: str | None, state_directory: Path | None, verification_only: bool = True,
    inherited: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Start from an allowlist, and bind every mutable state path to the caller's scratch."""
    source = os.environ if inherited is None else inherited
    environment = {
        key: value for key, value in source.items()
        if (key.upper() in {"PATH", "LANG", "TZ", "TERM", "SYSTEMROOT", "WINDIR"} or key.startswith("LC_"))
        and not value.startswith("()")
    }
    environment.update({
        "GEMINI_AUTO_REFRESH": "false",
        "GEMINI_BROWSER_AUTO_LOAD": "false",
        "GEMINI_TASK_AUTO_APPROVE": "false",
        "GEMINI_TASK_WEB_APPROVALS": "false",
        "GEMINI_MCP_WEB_APPROVAL_WATCHER": "false",
        "GEMINI_WEB_CLI_NO_CONFIG": "1",
        "GEMINI_DISABLE_BOOTSTRAP_CACHE": "true",
        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
    })
    if profile is not None:
        environment["GEMINI_TOOLS"] = profile
    if verification_only:
        environment[VERIFICATION_ENV] = "1"
    if state_directory is not None:
        root = state_directory.resolve(strict=True)
        home = root / "home"
        for directory in (home, root / "tmp"):
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("Verification scratch directory is not an ordinary directory.")
        environment.update({
            "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home / "appdata"),
            "LOCALAPPDATA": str(home / "localappdata"), "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"), "XDG_STATE_HOME": str(home / "state"),
            "XDG_DATA_HOME": str(home / "data"), "XDG_RUNTIME_DIR": str(home / "runtime"),
            "TMPDIR": str(root / "tmp"), "TEMP": str(root / "tmp"), "TMP": str(root / "tmp"),
            "GEMINI_CONFIG_DIR": str(home / "gemini"),
            "GEMINI_COOKIE_PATH": str(home / "cookies"), "GEMINI_SHARED_COOKIE_CACHE_DIR": str(home / "shared"),
            "GEMINI_OPERATION_DB_PATH": str(root / "operations.sqlite3"),
            "GEMINI_CLEANUP_DB_PATH": str(root / "cleanup.sqlite3"),
        })
        if os.name == "nt":
            environment["HOMEDRIVE"] = home.drive
            environment["HOMEPATH"] = str(home).removeprefix(home.drive)
    return environment
