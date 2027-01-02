"""Read exact evidence from the core's existing cleanup ledger.

Core owns the queue, alias scopes, leases, and all writes. Its convenience
views deliberately choose one conservative row from historical aliases. The
MCP may display that a record exists, but a folded view cannot establish a
unique cleanup authority or independently verified remote absence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import stat
from typing import Any, TypeGuard

from gemini_web_core.infrastructure.account_identity import account_key_scope
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.secure_fs import has_symlink_ancestor

from ..domain import is_valid_remote_chat_id


class CleanupLedgerError(RuntimeError):
    """Local evidence could not be read without ambiguity or aliasing."""


@dataclass(frozen=True, slots=True)
class LedgerFile:
    device: int
    inode: int


def _ledger_file(path: Path, *, allow_missing: bool = False) -> LedgerFile | None:
    # Reject a foreign/hardlinked ledger before the core's regular-file open
    # can change its permissions. Keep the core's system-root symlink policy.
    path = path.absolute()
    if has_symlink_ancestor(path):
        raise CleanupLedgerError("Cleanup ledger path is not independently owned.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if allow_missing:
            return None
        raise CleanupLedgerError("Cleanup ledger disappeared.") from None
    owner = getattr(os, "getuid", None)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (callable(owner) and info.st_uid != owner())):
        raise CleanupLedgerError("Cleanup ledger is not a uniquely owned regular file.")
    return LedgerFile(info.st_dev, info.st_ino)


def check_cleanup_ledger_file(store: CleanupStore, expected: LedgerFile) -> None:
    if _ledger_file(Path(store.path)) != expected:
        raise CleanupLedgerError("Cleanup ledger was replaced.")


def valid_cleanup_id(value: Any) -> TypeGuard[str]:
    return (is_valid_remote_chat_id(value) and len(value) <= 512
            and all(char.isprintable() and not char.isspace() for char in value))


def _token(value: Any) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256
            and all(char.isprintable() and not char.isspace() for char in value))


def _timestamp(value: Any) -> TypeGuard[int | float]:
    return type(value) in (int, float) and 0 <= value <= 253402300799 and math.isfinite(value)


def _attempts(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 2**53 - 1


@dataclass(frozen=True, slots=True)
class CleanupLedgerRow:
    """One exact private row. Never serialize this record itself."""

    chat_id: str
    account_key: str
    state: str
    delete_at: float
    attempts: int
    source: str
    diagnostic_id: str | None
    lease_token: str | None
    lease_until: float | None

    @classmethod
    def read(cls, raw: Mapping[str, Any]) -> CleanupLedgerRow | None:
        state, attempts, delete_at = raw.get("state"), raw.get("attempts"), raw.get("delete_at")
        source, diagnostic = raw.get("source"), raw.get("diagnostic_id")
        token, until = raw.get("lease_token"), raw.get("lease_until")
        if (not isinstance(state, str) or state not in {"pending", "retained", "completed"}
                or not _attempts(attempts) or not _timestamp(delete_at)
                or not isinstance(source, str) or len(source) > 1024
                or any(not char.isprintable() for char in source)
                or (diagnostic is not None and not _token(diagnostic))
                or (token is None) != (until is None)
                or (token is not None and (not _token(token) or not _timestamp(until)))
                or (state in {"retained", "completed"} and token is not None)
                or (state == "completed" and diagnostic is not None)):
            return None
        return cls(raw["chat_id"], raw["account_key"], state, float(delete_at), attempts,
                   source, diagnostic, token, float(until) if until is not None else None)

    @property
    def verified_absence(self) -> bool:
        return self.state == "completed" and self.lease_token is None and self.diagnostic_id is None

    def leased(self, now: float) -> bool:
        return self.lease_token is not None and self.lease_until is not None and self.lease_until > now


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    chat_id: str
    row: CleanupLedgerRow | None
    verification: str

    @property
    def pending_possible(self) -> bool:
        # A corrupt or ambiguous terminal row is still unresolved work, not
        # proof of an empty queue. Do not dispatch that entry.
        return self.row is None or self.row.state == "pending"


@dataclass(frozen=True, slots=True)
class CleanupLedger:
    file: LedgerFile
    entries: tuple[LedgerEntry, ...]
    invalid_count: int

    def exact(self, cid: str) -> LedgerEntry | None:
        return next((entry for entry in self.entries if entry.chat_id == cid), None)


def read_cleanup_ledger(store: CleanupStore, owner: str, *, cid: str | None = None) -> CleanupLedger:
    """Observe the actual core connection and all same-account storage aliases.

    No new schema, migration, claims, recovery or deletion SQL lives here.
    The split core exposes its raw scoped reader; an older core without that
    read helper uses the same core connection and account scope for a single
    metadata-only SELECT. A missing/changed schema is unverified.
    """
    scope = account_key_scope(owner)
    if not scope:
        raise CleanupLedgerError("Cleanup ledger account is unavailable.")
    path = Path(store.path)
    before = _ledger_file(path, allow_missing=True)
    with store._connect() as db:
        during = _ledger_file(path)
        if during is None or (before is not None and before != during):
            raise CleanupLedgerError("Cleanup ledger was replaced.")
        reader = getattr(store, "_scoped_rows", None)
        if callable(reader):
            raw_rows = reader(db, owner, cid)
        else:
            placeholders = ",".join("?" for _ in scope)
            query = f"SELECT * FROM cleanup WHERE account_key IN ({placeholders})"
            parameters: tuple[Any, ...] = scope
            if cid is not None:
                query += " AND chat_id=?"
                parameters += (cid,)
            raw_rows = db.execute(query, parameters).fetchall()
        rows = [dict(row) for row in raw_rows]
        if _ledger_file(path) != during:
            raise CleanupLedgerError("Cleanup ledger was replaced.")
    if _ledger_file(path) != during:
        raise CleanupLedgerError("Cleanup ledger was replaced.")
    grouped: dict[str, list[dict[str, Any]]] = {}
    invalid_count = 0
    for raw in rows:
        if raw.get("account_key") not in scope:
            raise CleanupLedgerError("Cleanup ledger returned an unrelated account.")
        identity = raw.get("chat_id")
        if not valid_cleanup_id(identity):
            invalid_count += 1
            continue
        if cid is not None and identity != cid:
            raise CleanupLedgerError("Cleanup ledger returned an unrelated chat.")
        grouped.setdefault(identity, []).append(raw)

    entries = []
    for identity, group in sorted(grouped.items()):
        if len(group) != 1:
            entries.append(LedgerEntry(identity, None, "ledger_conflict"))
            continue
        row = CleanupLedgerRow.read(group[0])
        entries.append(LedgerEntry(identity, row, "ledger_only" if row is not None else "ledger_unverified"))
    return CleanupLedger(during, tuple(entries), invalid_count)
