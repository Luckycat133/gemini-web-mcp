"""Use only exact, unambiguous Web cleanup evidence to stop media recovery."""

import sqlite3

from gemini_web_core.infrastructure.account_identity import (
    operation_account_matches, uses_omni_video_api,
)
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.operation_store import OperationRecord, OperationStore

from .cleanup_ledger import CleanupLedgerError, CleanupLedgerRow, LedgerFile, read_cleanup_ledger, valid_cleanup_id


def _owned_cleanup_evidence(record: OperationRecord) -> tuple[LedgerFile, CleanupLedgerRow] | None:
    account, cid = record.account_key, record.upstream_chat_id
    if (not account or not cid or not valid_cleanup_id(cid) or record.retain_chat or record.cleanup_protected
            or uses_omni_video_api(record) or not operation_account_matches(record)):
        return None
    try:
        store = CleanupStore()
        # Preserve the core observer's failure boundary, and independently
        # inspect all aliases: the preferred row alone is not absence.
        snapshot = read_cleanup_ledger(store, account, cid=cid)
        observed = store.get(account, cid)
        entry = snapshot.exact(cid)
        row = entry.row if entry is not None else None
        if (row is None or not row.verified_absence or not observed
                or CleanupLedgerRow.read(observed) != row):
            return None
        # Identity, scope, and exact metadata must remain consistent through
        # both reads. This does not claim a fresh remote read or cross-DB lock.
        latest = read_cleanup_ledger(store, account, cid=cid)
        if latest != snapshot or not operation_account_matches(record):
            return None
        return snapshot.file, row
    except (OSError, sqlite3.Error, CleanupLedgerError, TypeError, ValueError, KeyError):
        return None


def has_verified_owned_cleanup(record: OperationRecord) -> bool:
    """Read exact cleanup evidence for the currently bound, unprotected Web chat."""
    return _owned_cleanup_evidence(record) is not None


def reconcile_owned_media_cleanup(store: OperationStore, record: OperationRecord) -> bool:
    """Stop this recovery attempt if its original chat has verified cleanup evidence."""
    if not isinstance(record, OperationRecord) or not record.media_type:
        return False
    evidence = _owned_cleanup_evidence(record)
    if evidence is None or _owned_cleanup_evidence(record) != evidence:
        return False
    try:
        store.reconcile_media_cleanup(record)
    except (OSError, sqlite3.Error):
        # A local write failure cannot make the already verified remote chat
        # available again. Leave metadata unchanged and stop this read attempt.
        return operation_account_matches(record)
    # A stale snapshot cannot update a new lease. The next attempt can read the
    # fresh snapshot; this attempt still has no reason to read the deleted chat.
    return operation_account_matches(record)
