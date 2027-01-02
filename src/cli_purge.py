"""Safe TOCTOU-guarded local state purge for gemini-web-cli."""

from __future__ import annotations

import math
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
from typing import Any

from .cli_contract import CliUsageError, require_interactive_tty

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    _fcntl = None  # type: ignore[assignment]

_TERMINAL_OPERATION_STATES = ("completed", "failed", "cancelled", "timed_out", "unavailable")


def resolve_state_dir(state_dir: str | None = None) -> Path:
    """Resolve the gemini-web-mcp state directory respecting XDG_STATE_HOME."""
    if state_dir is not None:
        cleaned = state_dir.strip()
        if not cleaned:
            raise CliUsageError("--state-dir must not be empty.", error_kind="misuse", exit_code=2)
        return Path(cleaned).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return base / "gemini-web-mcp"


def _is_lock_actively_held(path: Path) -> bool:
    if _fcntl is None:
        return False
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _purge_directory_files(
    directory: Path,
    *,
    cutoff_epoch: float,
    dry_run: bool,
    check_lock: bool = False,
) -> dict[str, int]:
    """Scan and safely unlink stale regular files with (inode, mtime_ns, size) TOCTOU verification."""
    stats = {"deleted_files": 0, "freed_bytes": 0, "skipped_changed": 0, "preserved": 0}
    try:
        dir_st = os.lstat(directory)
    except OSError:
        return stats
    if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
        stats["preserved"] += 1
        return stats
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return stats

    for entry in entries:
        try:
            st1 = os.lstat(entry)
        except OSError:
            continue
        if stat.S_ISLNK(st1.st_mode) or not stat.S_ISREG(st1.st_mode):
            stats["preserved"] += 1
            continue
        if st1.st_mtime >= cutoff_epoch:
            stats["preserved"] += 1
            continue
        if check_lock and _is_lock_actively_held(entry):
            stats["preserved"] += 1
            continue

        fingerprint = (st1.st_ino, st1.st_mtime_ns, st1.st_size)
        if dry_run:
            stats["deleted_files"] += 1
            stats["freed_bytes"] += st1.st_size
            continue

        try:
            st2 = os.lstat(entry)
        except FileNotFoundError:
            stats["skipped_changed"] += 1
            continue
        except OSError:
            stats["skipped_changed"] += 1
            continue
        if stat.S_ISLNK(st2.st_mode) or (st2.st_ino, st2.st_mtime_ns, st2.st_size) != fingerprint:
            stats["skipped_changed"] += 1
            continue
        if check_lock and _is_lock_actively_held(entry):
            stats["skipped_changed"] += 1
            continue
        try:
            entry.unlink()
            stats["deleted_files"] += 1
            stats["freed_bytes"] += st1.st_size
        except OSError:
            stats["skipped_changed"] += 1
    return stats


def _purge_operations_db(db_path: Path, *, cutoff_epoch: float, dry_run: bool) -> tuple[int, int]:
    """Prune expired, unprotected terminal rows in operations.sqlite3; return (deleted, preserved)."""
    if not db_path.is_file() or db_path.is_symlink():
        return 0, 0
    placeholders = ",".join("?" for _ in _TERMINAL_OPERATION_STATES)
    where_clause = (
        f"state IN ({placeholders}) AND cleanup_protected = 0 "
        "AND COALESCE(updated_at, created_at, 0) < ?"
    )
    params = (*_TERMINAL_OPERATION_STATES, cutoff_epoch)
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error:
        return 0, 0
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "operations" not in tables:
            return 0, 0
        total = int(conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0])
        eligible = int(conn.execute(f"SELECT COUNT(*) FROM operations WHERE {where_clause}", params).fetchone()[0])
        if not dry_run and eligible > 0:
            with conn:
                conn.execute(f"DELETE FROM operations WHERE {where_clause}", params)
        return eligible, max(0, total - eligible)
    except sqlite3.Error:
        return 0, 0
    finally:
        conn.close()


def _purge_cleanup_db(db_path: Path, *, keep_completed: int, dry_run: bool) -> tuple[int, int]:
    """Prune oldest completed rows beyond keep_completed in cleanup.sqlite3; never touch pending/retained."""
    if not db_path.is_file() or db_path.is_symlink():
        return 0, 0
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error:
        return 0, 0
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "cleanup" not in tables:
            return 0, 0
        total = int(conn.execute("SELECT COUNT(*) FROM cleanup").fetchone()[0])
        completed = int(conn.execute("SELECT COUNT(*) FROM cleanup WHERE state = 'completed'").fetchone()[0])
        excess = max(0, completed - keep_completed)
        if not dry_run and excess > 0:
            with conn:
                conn.execute(
                    """DELETE FROM cleanup WHERE rowid IN (
                           SELECT rowid FROM cleanup
                           WHERE state = 'completed'
                           ORDER BY COALESCE(delete_at, 0) ASC, rowid ASC
                           LIMIT ?
                       )""",
                    (excess,),
                )
        return excess, max(0, total - excess)
    except sqlite3.Error:
        return 0, 0
    finally:
        conn.close()


def run_purge(
    *,
    dry_run: bool = False,
    yes: bool = False,
    json_mode: bool = False,
    max_age_hours: float = 24.0,
    keep_completed: int = 1000,
    state_dir: str | None = None,
    stdin: Any = None,
    stderr: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect or purge stale local api-media, lock files, and expired SQLite rows safely."""
    if not isinstance(max_age_hours, (int, float)) or isinstance(max_age_hours, bool) or not math.isfinite(max_age_hours) or max_age_hours < 0:
        raise CliUsageError("max_age_hours must be a finite non-negative number.", error_kind="misuse", exit_code=2)
    if not isinstance(keep_completed, int) or isinstance(keep_completed, bool) or keep_completed < 0:
        raise CliUsageError("keep_completed must be an integer >= 0.", error_kind="misuse", exit_code=2)

    in_stream = sys.stdin if stdin is None else stdin
    err_stream = sys.stderr if stderr is None else stderr

    if not dry_run and not yes:
        if json_mode:
            raise CliUsageError(
                "Refusing purge with --json unless --yes or --dry-run is explicitly provided.",
                error_kind="misuse",
                exit_code=2,
                code="CONFIRMATION_REQUIRED",
            )
        require_interactive_tty(
            in_stream,
            action="Interactive purge confirmation",
            hint="Pass --yes to confirm or --dry-run to preview.",
        )
        err_stream.write("Confirm purge of stale local Gemini Web state? [y/N]: ")
        err_stream.flush()
        answer = (in_stream.readline() or "").strip().lower()
        if answer not in {"y", "yes"}:
            return {
                "ok": True,
                "command": "purge",
                "tool": None,
                "data": {
                    "aborted": True,
                    "dry_run": False,
                    "freed_bytes": 0,
                    "deleted_files": 0,
                    "deleted_rows": {"operations": 0, "cleanup": 0},
                    "skipped_changed": 0,
                    "preserved": {"api_media": 0, "locks": 0, "operations": 0, "cleanup": 0},
                },
                "text": None,
                "error": None,
            }

    resolved_dir = resolve_state_dir(state_dir)
    try:
        root_st = os.lstat(resolved_dir)
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise CliUsageError(
                f"Refusing to purge non-directory or symlink state_dir: {resolved_dir}",
                error_kind="misuse",
                exit_code=2,
                code="SYMLINK_STATE_DIR",
            )
    except FileNotFoundError:
        pass
    current_time = time.time() if now is None else now
    cutoff_epoch = current_time - (float(max_age_hours) * 3600.0)

    media_stats = _purge_directory_files(resolved_dir / "api-media", cutoff_epoch=cutoff_epoch, dry_run=dry_run)
    lock_stats = _purge_directory_files(
        resolved_dir / "locks", cutoff_epoch=cutoff_epoch, dry_run=dry_run, check_lock=True
    )
    ops_deleted, ops_preserved = _purge_operations_db(
        resolved_dir / "operations.sqlite3", cutoff_epoch=cutoff_epoch, dry_run=dry_run
    )
    cleanup_deleted, cleanup_preserved = _purge_cleanup_db(
        resolved_dir / "cleanup.sqlite3", keep_completed=keep_completed, dry_run=dry_run
    )

    return {
        "ok": True,
        "command": "purge",
        "tool": None,
        "data": {
            "state_dir": str(resolved_dir),
            "dry_run": dry_run,
            "aborted": False,
            "max_age_hours": float(max_age_hours),
            "keep_completed": keep_completed,
            "freed_bytes": media_stats["freed_bytes"] + lock_stats["freed_bytes"],
            "deleted_files": media_stats["deleted_files"] + lock_stats["deleted_files"],
            "deleted_rows": {"operations": ops_deleted, "cleanup": cleanup_deleted},
            "skipped_changed": media_stats["skipped_changed"] + lock_stats["skipped_changed"],
            "preserved": {
                "api_media": media_stats["preserved"],
                "locks": lock_stats["preserved"],
                "operations": ops_preserved,
                "cleanup": cleanup_preserved,
            },
        },
        "text": None,
        "error": None,
    }
