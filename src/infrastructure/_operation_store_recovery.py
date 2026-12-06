"""Task commit, recovery queries, and worker completion for OperationStore."""

from __future__ import annotations

import os
import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .operation_schema import SCHEMA_VERSION as SCHEMA_VERSION, initialize_schema, read_schema_ready
from .account_identity import account_key_scope, account_matches, current_account_key, omni_video_api_key, omni_video_owner
from ..constants import NATIVE_MEDIA_BROWSER_BACKEND, OMNI_VIDEO_API_BACKEND
from ..domain.artifacts import Artifact
from ._operation_store_types import *


def _op_store_mod():
    from . import operation_store
    return operation_store


class _OperationStoreRecoveryMixin:
    def task_files_committed(self, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            row = db.execute('''SELECT m.file_count FROM task_file_manifests m JOIN operations o USING(operation_id)
                WHERE m.operation_id=? AND m.account_key IN (?,?) AND m.account_key=o.account_key
                  AND m.response_id=o.upstream_response_id AND m.candidate_id=o.upstream_candidate_id''',
                             (operation_id, *_account_parameters(_op_store_mod().current_account_key()))).fetchone()
            if row is None:
                return False
            count = db.execute("SELECT count(*) FROM operation_artifacts WHERE operation_id=? AND kind='file'",
                               (operation_id,)).fetchone()[0]
            return bool(count == row['file_count'])

    def checkpoint_task_result_state(self, operation_id: str, *, terminal_state: str) -> bool:
        """Persist verified answer state independently from the later cleanup decision."""
        if terminal_state not in {'completed', 'failed'}:
            raise ValueError('Unsupported Task result state')
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET state=?,phase=?,verification_status='task_artifact_verified',
                   artifact_state='local',error_code=?,updated_at=? WHERE operation_id=? AND account_key IN (?,?)
                   AND operation IN ('gemini_run_task','gemini_notebook_chat')
                   AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report')
                   AND (operation='gemini_notebook_chat' OR EXISTS (
                        SELECT 1 FROM task_file_manifests m WHERE m.operation_id=operations.operation_id
                          AND m.account_key=operations.account_key AND m.response_id=operations.upstream_response_id
                          AND m.candidate_id=operations.upstream_candidate_id
                          AND m.file_count=(SELECT count(*) FROM operation_artifacts a
                                            WHERE a.operation_id=operations.operation_id AND a.kind='file')))""",
                (terminal_state, 'task_failure_saved' if terminal_state == 'failed' else 'task_result_saved',
                 'UPSTREAM_REJECTED' if terminal_state == 'failed' else None, self.clock(), operation_id,
                 *_account_parameters(_op_store_mod().current_account_key()), operation_id),
            ).rowcount == 1

    def release_task_result_cleanup(self, operation_id: str, *, terminal_state: str = "completed") -> bool:
        """Publish verified terminal Task output without turning failure into success."""
        if terminal_state not in {"completed", "failed"}:
            raise ValueError("Task result must have an observed terminal state")
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET state=?,phase=?,
                   verification_status='task_artifact_verified',cleanup_protected=0,updated_at=?,error_code=?
                   WHERE operation_id=? AND operation IN ('gemini_run_task','gemini_notebook_chat') AND account_key IN (?,?)
                   AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report')
                   AND (operation='gemini_notebook_chat' OR EXISTS (
                        SELECT 1 FROM task_file_manifests m WHERE m.operation_id=operations.operation_id
                          AND m.account_key=operations.account_key AND m.response_id=operations.upstream_response_id
                          AND m.candidate_id=operations.upstream_candidate_id
                          AND m.file_count=(SELECT count(*) FROM operation_artifacts a
                                            WHERE a.operation_id=operations.operation_id AND a.kind='file')))""",
                (terminal_state, "task_failure_saved" if terminal_state == "failed" else "task_answer_saved",
                 self.clock(), "UPSTREAM_REJECTED" if terminal_state == "failed" else None,
                 operation_id, *_account_parameters(_op_store_mod().current_account_key()), operation_id),
            ).rowcount == 1

    def release_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET cleanup_protected=0,updated_at=?
                   WHERE operation_id=? AND worker_token=? AND state='completed'
                     AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
                (self.clock(), operation_id, worker_token, operation_id),
            ).rowcount == 1

    def release_completed_media_cleanup(self, operation_id: str) -> bool:
        """Allow an explicit verified result read to recover an interrupted finalization."""
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
                   AND media_type IS NOT NULL AND state='completed'
                   AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
                (self.clock(), operation_id, operation_id),
            ).rowcount == 1

    def release_failed_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        """Release only after the worker recorded an explicitly observed rejection."""
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
                   AND worker_token=? AND media_type IS NOT NULL AND phase='media_rejected'
                   AND error_code IN ('UPSTREAM_LIMIT_EXCEEDED','ARTIFACT_NOT_RETURNED','UPSTREAM_REJECTED')""",
                (self.clock(), operation_id, worker_token),
            ).rowcount == 1

    def cleanup_repair_candidates(self, account_key: str) -> tuple[OperationRecord, ...]:
        """Find observed conversations belonging to this account for queue reconciliation."""
        if not account_key:
            return ()
        with self._connect() as db:
            return tuple(_record_from_row(row) for row in db.execute(
                """SELECT * FROM operations WHERE upstream_chat_id IS NOT NULL
                   AND ((effective_backend=? AND account_key=?) OR (effective_backend IS NOT ? AND account_key IN (?,?)))
                   AND cleanup_state NOT IN ('completed','already_completed')""",
                (OMNI_VIDEO_API_BACKEND, account_key, OMNI_VIDEO_API_BACKEND, *_account_parameters(account_key)),
            ))

    def has_active_worker(self, *, now: float | None = None) -> bool:
        """Return True when any operation currently holds a live worker heartbeat."""
        cutoff = (self.clock() if now is None else now) - 60
        with self._connect(read_only=True) as db:
            row = db.execute(
                """SELECT 1 FROM operations
                   WHERE worker_token IS NOT NULL AND heartbeat_at IS NOT NULL AND heartbeat_at >= ?
                   LIMIT 1""",
                (cutoff,),
            ).fetchone()
        return row is not None

    def recoverable_media(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        self.reap_stale_workers()
        api_owner = omni_video_owner(omni_video_api_key())
        web_owner = _op_store_mod().current_account_key()
        with self._connect() as db:
            return tuple(_record_from_row(row) for row in db.execute(
                """SELECT * FROM operations WHERE media_type IS NOT NULL
                   AND ((effective_backend=? AND account_key=?) OR (effective_backend IS NOT ? AND account_key IN (?,?)))
                   AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
                   AND updated_at <= ?
                   AND ((state NOT IN ('completed','failed','unavailable','cancelled') AND upstream_chat_id IS NOT NULL
                         AND phase != 'media_readback_paused'
                         AND (cleanup_state NOT IN ('completed','already_completed') OR cleanup_protected=1 OR retain_chat=1)
                         AND ((upstream_response_id IS NOT NULL AND upstream_candidate_id IS NOT NULL)
                              OR (phase='native_media_submitted' AND media_type IN ('music','video')
                                  AND upstream_response_id IS NULL AND upstream_candidate_id IS NULL)))
                     OR (effective_backend=? AND upstream_operation_id IS NOT NULL
                         AND (state NOT IN ('completed','failed','unavailable','cancelled')
                              OR (state='failed' AND phase='omni_rejected' AND (retain_chat=0 OR cleanup_protected=1)
                                  AND cleanup_state NOT IN ('completed','already_completed'))))
                     OR (state='completed' AND (retain_chat=0 OR (effective_backend=? AND cleanup_protected=1))
                         AND cleanup_state NOT IN ('completed','already_completed')))
                   ORDER BY updated_at LIMIT ?""",
                (OMNI_VIDEO_API_BACKEND, api_owner, OMNI_VIDEO_API_BACKEND, *_account_parameters(web_owner),
                 self.clock() - 60, self.clock() - 60, OMNI_VIDEO_API_BACKEND, OMNI_VIDEO_API_BACKEND, limit),
            ))

    def recoverable_web_workflows(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        """Resume exact reply observation or result cleanup; prompts are never replayed."""
        scope = _account_parameters(_op_store_mod().current_account_key())
        with self._connect() as db:
            return tuple(_record_from_row(row) for row in db.execute(
                """SELECT * FROM operations WHERE operation IN ('gemini_run_task','gemini_notebook_chat')
                   AND account_key IN (?,?)
                   AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
                   AND updated_at <= ? AND upstream_chat_id IS NOT NULL
                   AND upstream_response_id IS NOT NULL
                   AND state NOT IN ('unavailable','cancelled')
                   AND (state != 'failed' OR phase IN ('task_failed','task_failure_saved'))
                   AND NOT EXISTS (SELECT 1 FROM task_schedule_guards AS g
                                   WHERE g.account_key IN (?,?) AND g.chat_id=operations.upstream_chat_id)
                   AND (cleanup_protected=1 OR (retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')))
                   ORDER BY updated_at LIMIT ?""", (*scope, self.clock() - 60, self.clock() - 60, *scope, limit),
            ))

    def recoverable_research(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        """Original owned CIDs eligible for read-only report observation, never submission."""
        account = _op_store_mod().current_account_key()
        if not account:
            return ()
        with self._connect() as db:
            return tuple(_record_from_row(row) for row in db.execute(
                """SELECT * FROM operations WHERE operation IN ('gemini_research','gemini_deep_research')
                   AND account_key IN (?,?) AND upstream_chat_id IS NOT NULL
                   AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
                   AND updated_at <= ? AND state NOT IN ('failed','unavailable','cancelled')
                   AND cleanup_state NOT IN ('completed','already_completed')
                   AND (cleanup_protected=1 OR (state='completed' AND retain_chat=0
                        AND verification_status='research_artifact_verified'))
                   AND NOT (state='completed' AND retain_chat=1 AND verification_status='research_artifact_verified')
                   ORDER BY updated_at LIMIT ?""", (*_account_parameters(account), self.clock() - 60, self.clock() - 60, limit),
            ))

    def disposable_task_records(self, chat_id: str) -> tuple[OperationRecord, ...]:
        """Only MCP-owned Tasks whose verified answer already permits cleanup."""
        with self._connect() as db:
            return tuple(_record_from_row(row) for row in db.execute(
                """SELECT * FROM operations WHERE upstream_chat_id=? AND account_key IN (?,?)
                   AND operation='gemini_run_task' AND retain_chat=0 AND cleanup_protected=0
                   AND verification_status='task_artifact_verified'
                   AND cleanup_state NOT IN ('completed','already_completed')""",
                (chat_id, *_account_parameters(_op_store_mod().current_account_key()))))

    def observe_task_deletion(self, chat_id: str) -> int:
        """Reconcile exact verified Task absence without removing saved answer files."""
        owner = _op_store_mod().current_account_key()
        if not owner:
            raise ValueError('Task deletion reconciliation requires an account.')
        scope = _account_parameters(owner)
        with self._connect() as db:
            db.execute('DELETE FROM task_schedule_guards WHERE account_key IN (?,?) AND chat_id=?', (*scope, chat_id))
            return db.execute(
                """UPDATE operations SET cleanup_state='completed',cleanup_protected=0,worker_token=NULL,
                   worker_pid=NULL,heartbeat_at=NULL,updated_at=?,
                   state=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                              THEN state ELSE 'unavailable' END,
                   phase=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                              THEN phase ELSE 'task_deleted' END,
                   error_code=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                              THEN error_code ELSE 'CAPABILITY_UNAVAILABLE' END
                   WHERE operation='gemini_run_task' AND account_key IN (?,?) AND upstream_chat_id=?""",
                (self.clock(), *scope, chat_id),
            ).rowcount

    def finish_worker(self, operation_id: str, *, worker_token: str, state: str, phase: str,
                      verification_status: str, error_code: str | None = None) -> bool:
        if state not in {"accepted", "queued", "running", "partial", "timed_out", "completed", "failed", "unavailable"}:
            raise ValueError("unsupported worker state")
        if error_code is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error_code):
            raise ValueError("error code must be a stable identifier")
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET state=?,phase=?,verification_status=?,error_code=?,updated_at=?
                   WHERE operation_id=? AND worker_token=?
                     AND (state NOT IN ('completed','failed','unavailable','cancelled') OR state=?)
                     AND verification_status != 'task_artifact_verified'""",
                (state, phase, verification_status, error_code, self.clock(), operation_id, worker_token, state),
            ).rowcount == 1

__all__ = ['_OperationStoreRecoveryMixin']
