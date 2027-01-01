"""Account-bound, metadata-only claims for one-shot browser input."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any

from gemini_web_core.infrastructure.account_identity import account_key_scope, account_matches, canonical_account_key, current_account_key
from gemini_web_core.infrastructure.operation_store import default_operation_db_path

_ACTION_ID = re.compile(r'[A-Za-z0-9_-]{20,128}\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')
_ARTIFACT_ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_ACTIONS = frozenset({'click', 'scroll', 'key', 'type'})
_STATES = frozenset({'claimed', 'dispatched', 'verified', 'outcome_unverified'})


def _account(account_key: str) -> None:
    if not isinstance(account_key, str) or not account_matches(account_key, current_account_key()):
        raise ValueError('Account identity could not be verified')


def _find_action(db: sqlite3.Connection, account_key: str, action_id: str) -> sqlite3.Row | None:
    scope = account_key_scope(account_key)
    placeholders = ','.join('?' for _ in scope)
    rows = db.execute(f'SELECT * FROM browser_actions WHERE account_key IN ({placeholders}) AND action_id=?',
                      (*scope, action_id)).fetchall()
    if len(rows) > 1:
        raise ValueError('Action ID has conflicting account scopes')
    return rows[0] if rows else None


def _action_id(value: str) -> None:
    if not isinstance(value, str) or not _ACTION_ID.fullmatch(value):
        raise ValueError('Invalid action ID')


def _identity(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


class BrowserActionStore:
    """Retain action identity and outcome only, never interaction parameters."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_operation_db_path()

    @staticmethod
    def _file_identity(info: os.stat_result) -> tuple[int, int]:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Browser action ledger is not an unaliased regular file")
        return info.st_dev, info.st_ino

    def _check_file(self, identity: tuple[int, int]) -> None:
        if self._file_identity(self.path.lstat()) != identity:
            raise ValueError("Browser action ledger identity changed")

    def _connect(self, account_key: str) -> tuple[sqlite3.Connection, tuple[int, int]]:
        _account(account_key)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A configured ledger alias must not be opened or chmod'ed as though
        # it were the current private database.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0), 0o600)
        db: sqlite3.Connection | None = None
        try:
            identity = self._file_identity(os.fstat(fd))
            self._check_file(identity)
            os.fchmod(fd, 0o600)
            self._check_file(identity)
            # Keep the original inode open until SQLite has independently
            # opened the same locator; do not permit an inode-reuse race.
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            self._check_file(identity)
            db.execute('BEGIN IMMEDIATE')
            self._check_file(identity)
            _account(account_key)
            db.execute('''CREATE TABLE IF NOT EXISTS browser_actions (
                account_key TEXT NOT NULL, action_id TEXT NOT NULL,
                chat_id TEXT NOT NULL, response_id TEXT NOT NULL, action TEXT NOT NULL,
                expected_frame_sha256 TEXT NOT NULL, state TEXT NOT NULL,
                artifact_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                candidate_id TEXT, PRIMARY KEY (account_key, action_id))''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(browser_actions)')}
            if 'candidate_id' not in columns:
                db.execute('ALTER TABLE browser_actions ADD COLUMN candidate_id TEXT')
            return db, identity
        except BaseException:
            if db is not None:
                db.close()
            raise
        finally:
            os.close(fd)

    def _commit(self, db: sqlite3.Connection, identity: tuple[int, int], account_key: str) -> None:
        _account(account_key)
        self._check_file(identity)
        db.commit()
        # A replaced database must not return a dispatch authorization.
        self._check_file(identity)
        _account(account_key)

    def claim(self, *, account_key: str, chat_id: str, response_id: str, action_id: str,
              action: str, expected_frame_sha256: str, candidate_id: str | None = None) -> dict[str, Any]:
        _account(account_key)
        _action_id(action_id)
        if not _identity(chat_id) or not _identity(response_id):
            raise ValueError('Invalid response identity')
        if candidate_id is not None and (not _identity(candidate_id) or not candidate_id.startswith('rc_')):
            raise ValueError('Invalid candidate identity')
        if not isinstance(action, str) or action not in _ACTIONS or not isinstance(expected_frame_sha256, str) or not _HASH.fullmatch(expected_frame_sha256):
            raise ValueError('Invalid action metadata')
        db, identity = self._connect(account_key)
        try:
            _account(account_key)
            row = _find_action(db, account_key, action_id)
            if row is not None:
                if (row['chat_id'], row['response_id'], row['action'], row['expected_frame_sha256'], row['candidate_id']) != (
                    chat_id, response_id, action, expected_frame_sha256, candidate_id
                ):
                    raise ValueError('Action ID already belongs to different metadata')
                _account(account_key)
                self._commit(db, identity, account_key)
                return {**dict(row), 'new': False}
            _account(account_key)
            owner = canonical_account_key(account_key) or account_key
            now = time.time()
            db.execute('INSERT INTO browser_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (owner, action_id, chat_id, response_id, action, expected_frame_sha256,
                        'claimed', None, now, now, candidate_id))
            _account(account_key)
            row = db.execute('SELECT * FROM browser_actions WHERE account_key=? AND action_id=?',
                             (owner, action_id)).fetchone()
            _account(account_key)
            self._commit(db, identity, account_key)
            assert row is not None
            return {**dict(row), 'new': True}
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def finish(self, account_key: str, action_id: str, *, state: str, artifact_id: str | None = None) -> bool:
        _account(account_key)
        _action_id(action_id)
        if not isinstance(state, str) or state not in _STATES or state == 'claimed':
            raise ValueError('Invalid action state')
        if artifact_id is not None and (not isinstance(artifact_id, str) or not _ARTIFACT_ID.fullmatch(artifact_id)):
            raise ValueError('Invalid artifact ID')
        if artifact_id is not None and state != 'verified':
            raise ValueError('Artifact requires verified outcome')
        db, identity = self._connect(account_key)
        try:
            _account(account_key)
            row = _find_action(db, account_key, action_id)
            _account(account_key)
            if row is None:
                self._commit(db, identity, account_key)
                return False
            current = row['state']
            allowed = {'claimed': {'dispatched', 'outcome_unverified'},
                       'dispatched': {'verified', 'outcome_unverified'},
                       'outcome_unverified': {'verified'}, 'verified': set()}
            if state == 'verified' and artifact_id is None:
                self._commit(db, identity, account_key)
                return False
            if current == state:
                if artifact_id is not None and artifact_id != row['artifact_id']:
                    self._commit(db, identity, account_key)
                    return False
                self._commit(db, identity, account_key)
                return True
            if state not in allowed.get(current, set()):
                self._commit(db, identity, account_key)
                return False
            _account(account_key)
            db.execute('UPDATE browser_actions SET state=?, artifact_id=?, updated_at=? WHERE account_key=? AND action_id=?',
                       (state, artifact_id, time.time(), row['account_key'], action_id))
            _account(account_key)
            self._commit(db, identity, account_key)
            return True
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def read(self, account_key: str, action_id: str) -> dict[str, Any] | None:
        _account(account_key)
        _action_id(action_id)
        db, identity = self._connect(account_key)
        try:
            _account(account_key)
            row = _find_action(db, account_key, action_id)
            _account(account_key)
            self._commit(db, identity, account_key)
            return dict(row) if row is not None else None
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
