"""Local metadata-only persistence for explicitly addressed long operations."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .operation_schema import SCHEMA_VERSION as SCHEMA_VERSION, initialize_schema, read_schema_ready
from .account_identity import current_account_key, omni_video_api_key, omni_video_owner
from ..constants import OMNI_VIDEO_API_BACKEND
from ._operation_store_approvals import _OperationStoreApprovalsMixin
from ._operation_store_recovery import _OperationStoreRecoveryMixin
from ._operation_store_types import (
    OperationRecord as OperationRecord,
    RETENTION_SECONDS as RETENTION_SECONDS,
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    _UNVERIFIED_WEB_MEDIA as _UNVERIFIED_WEB_MEDIA,
    _account_parameters as _account_parameters,
    _record_from_row as _record_from_row,
    default_operation_db_path as default_operation_db_path,
)
from ._operation_store_workers import _OperationStoreWorkersMixin


class OperationStore(
    _OperationStoreApprovalsMixin,
    _OperationStoreWorkersMixin,
    _OperationStoreRecoveryMixin,
):
    """Store identifiers and state only, never prompts, reports or credentials."""

    _initialize_schema = staticmethod(initialize_schema)
    _read_schema_ready = staticmethod(read_schema_ready)

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else default_operation_db_path()
        self.clock = clock

    @contextmanager
    def _connect(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Creation mode is restrictive even when the process umask is permissive.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        connection = sqlite3.connect(self.path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        try:
            if read_only:
                connection.execute("BEGIN")
                if not self._read_schema_ready(connection):
                    # Release the read snapshot before requesting the migration lock.
                    connection.rollback()
                    self._initialize_schema(connection, read_only=True)
            else:
                self._initialize_schema(connection, read_only=False)
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _delete_orphan_metadata(db: sqlite3.Connection, operation_id: str | None = None) -> None:
        """Expire only operation-owned rows in the same transaction as their parent.

        Account/chat approval and schedule guards have independent lifetimes.
        Restrict explicit expiration to its addressed handle; batch admission
        also repairs orphan rows left by older writers.
        """
        for table in ("operation_artifacts", "task_inputs", "task_file_manifests", "operation_image_sources"):
            query = f"DELETE FROM {table} WHERE operation_id NOT IN (SELECT operation_id FROM operations)"
            parameters = () if operation_id is None else (operation_id,)
            if operation_id is not None:
                query += " AND operation_id=?"
            db.execute(query, parameters)

    def create(self, operation_id: str, operation: str, *, retain_chat: bool = False,
               delete_after_seconds: int | None = None, requested_model: str | None = None,
               thinking_level: str | None = None) -> None:
        now = self.clock()
        account = current_account_key()
        with self._connect() as db:
            db.execute(
                f"DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0 AND NOT ({_UNVERIFIED_WEB_MEDIA})",
                (now - RETENTION_SECONDS, OMNI_VIDEO_API_BACKEND),
            )
            self._delete_orphan_metadata(db)
            db.execute(
                """INSERT INTO operations
                (operation_id, operation, state, phase, created_at, updated_at, verification_status,
                 retain_chat, delete_after_seconds, cleanup_state, cleanup_protected, requested_model, thinking_level,
                 account_key, account_binding_pending)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (operation_id, operation, "accepted", "created", now, now, "not_observed",
                 int(retain_chat), delete_after_seconds, "not_scheduled", 1, requested_model, thinking_level,
                 account, int(account is None)),
            )

    def create_or_get(self, operation_id: str, operation: str, *, retain_chat: bool = False,
                      delete_after_seconds: int | None = None, requested_model: str | None = None,
                      thinking_level: str | None = None, media_type: str | None = None,
                      output_dir: str | None = None, filename: str | None = None,
                      request_model: str | None = None, effective_backend: str | None = None,
                      source_operation_id: str | None = None,
                      source_artifact_id: str | None = None) -> tuple[OperationRecord, bool]:
        """Atomically claim a caller handle; never replace an existing claim."""
        now = self.clock()
        account = (omni_video_owner(omni_video_api_key()) if effective_backend == OMNI_VIDEO_API_BACKEND
                   else current_account_key())
        if (source_operation_id is None) != (source_artifact_id is None):
            raise ValueError("image lineage requires both source operation and artifact IDs")
        with self._connect() as db:
            db.execute(
                f"""DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0
                     AND operation_id <> ? AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
                (now - RETENTION_SECONDS, operation_id, OMNI_VIDEO_API_BACKEND),
            )
            self._delete_orphan_metadata(db)
            cursor = db.execute(
                """INSERT OR IGNORE INTO operations
                (operation_id, operation, state, phase, created_at, updated_at, verification_status,
                 retain_chat, delete_after_seconds, cleanup_state, cleanup_protected, requested_model, thinking_level,
                 media_type, output_dir, filename, request_model, effective_backend, account_key, account_binding_pending)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (operation_id, operation, "accepted", "created", now, now, "not_observed",
                 int(retain_chat), delete_after_seconds, "not_scheduled", 1, requested_model, thinking_level,
                 media_type, output_dir, filename, request_model, effective_backend, account, int(account is None)),
            )
            created = cursor.rowcount == 1
            if created and source_operation_id is not None:
                saved = db.execute(
                    """INSERT INTO operation_image_sources
                       SELECT ?, parent.operation_id, image.artifact_id
                       FROM operations AS parent JOIN operation_artifacts AS image USING (operation_id)
                       WHERE parent.operation_id=? AND parent.account_key IN (?,?) AND parent.media_type='image'
                         AND parent.state='completed' AND image.artifact_id=? AND image.kind='image'""",
                    (operation_id, source_operation_id, *_account_parameters(account), source_artifact_id),
                )
                if saved.rowcount != 1:
                    raise PermissionError("source image operation is unavailable")
            row = self._select_operation(db, operation_id)
            assert row is not None
            return _record_from_row(row), created

    @staticmethod
    def _select_operation(db: sqlite3.Connection, operation_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = db.execute(
            """SELECT operations.*, source_operation_id, source_artifact_id
               FROM operations LEFT JOIN operation_image_sources USING (operation_id)
               WHERE operation_id=?""",
            (operation_id,),
        ).fetchone()
        return row

    def get(self, operation_id: str) -> OperationRecord | None:
        with self._connect(read_only=True) as db:
            row = self._select_operation(db, operation_id)
        return _record_from_row(row) if row is not None else None

    def task_input_dispatched(self, operation_id: str, input_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return db.execute("SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=? AND account_key IN (?,?)",
                              (operation_id, input_id, *_account_parameters(current_account_key()))).fetchone() is not None

    def has_task_input(self, operation_id: str) -> bool:
        """Whether this account has consumed any exact card on this operation."""
        account = current_account_key()
        if not account:
            return False
        with self._connect(read_only=True) as db:
            return db.execute("SELECT 1 FROM task_inputs WHERE operation_id=? AND account_key IN (?,?) LIMIT 1",
                              (operation_id, *_account_parameters(account))).fetchone() is not None

    def has_web_task_delete_claim(self, account: str, chat_id: str, title_digest: str) -> bool:
        with self._connect(read_only=True) as db:
            return db.execute("SELECT 1 FROM web_task_delete_claims WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?",
                              (*_account_parameters(account), chat_id, title_digest)).fetchone() is not None
