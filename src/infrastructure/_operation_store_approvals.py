"""Approval, cleanup, and research state methods for OperationStore."""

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


class _OperationStoreApprovalsMixin:
    def claim_web_task_approval(self, account: str, chat_id: str, response_id: str, candidate_id: str,
                                *, title_digest: str | None = None, allow_owned: bool = False) -> bool:
        """Claim the card and any one-use deletion rule without taking cleanup ownership."""
        owner = _op_store_mod().current_account_key()
        if not owner or not account_matches(account, owner):
            return False
        scope = _account_parameters(owner)
        with self._connect() as db:
            if not account_matches(owner, _op_store_mod().current_account_key()):
                return False
            owned = db.execute("""SELECT operation_id FROM operations WHERE account_key IN (?,?) AND upstream_chat_id=?
                                  AND operation='gemini_run_task' LIMIT 1""", (*scope, chat_id)).fetchone()
            if not allow_owned and title_digest is None and owned is not None:
                return False
            if db.execute("""SELECT 1 FROM task_inputs AS input JOIN operations AS op USING (operation_id)
                             WHERE input.account_key IN (?,?) AND op.upstream_chat_id=? AND input.previous_response_id=?
                               AND input.previous_candidate_id=? LIMIT 1""",
                          (*scope, chat_id, response_id, candidate_id)).fetchone():
                return False
            if title_digest is not None:
                if db.execute("SELECT 1 FROM web_task_delete_claims WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?",
                              (*scope, chat_id, title_digest)).fetchone():
                    return False
            if db.execute("""SELECT 1 FROM web_task_approval_claims WHERE account_key IN (?,?) AND chat_id=?
                             AND response_id=? AND candidate_id=?""", (*scope, chat_id, response_id, candidate_id)).fetchone():
                return False
            if db.execute("INSERT OR IGNORE INTO web_task_approval_claims VALUES (?,?,?,?,'claimed')",
                          (owner, chat_id, response_id, candidate_id)).rowcount != 1:
                return False
            if title_digest is not None:
                db.execute("INSERT INTO web_task_delete_claims VALUES (?,?,?)", (owner, chat_id, title_digest))
            if not account_matches(owner, _op_store_mod().current_account_key()):
                raise PermissionError("Approval claim account changed")
            return True

    def release_unmatched_web_task_approval(self, account: str, chat_id: str, response_id: str,
                                            candidate_id: str) -> None:
        """Release a claim only when the browser positively confirmed it did not click."""
        owner = _op_store_mod().current_account_key()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            if not account_matches(owner, _op_store_mod().current_account_key()):
                return
            claims = db.execute("""SELECT account_key,state FROM web_task_approval_claims
                WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
                (*_account_parameters(owner), chat_id, response_id, candidate_id)).fetchall()
            if len(claims) != 1 or claims[0]["state"] != "claimed":
                return
            db.execute("""DELETE FROM web_task_approval_claims WHERE account_key=? AND chat_id=? AND response_id=?
                          AND candidate_id=? AND state='claimed'""",
                       (claims[0]["account_key"], chat_id, response_id, candidate_id))
            if not account_matches(owner, _op_store_mod().current_account_key()):
                raise PermissionError("Approval release account changed")

    def release_unmatched_web_task_delete(self, account: str, chat_id: str, response_id: str, candidate_id: str,
                                          *, title_digest: str) -> None:
        """Return the rule only when the browser reports positively that it did not click."""
        owner = _op_store_mod().current_account_key()
        if not owner or not account_matches(account, owner):
            return
        scope = _account_parameters(owner)
        with self._connect() as db:
            if not account_matches(owner, _op_store_mod().current_account_key()):
                return
            claims = db.execute("""SELECT account_key,state FROM web_task_approval_claims
                WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
                (*scope, chat_id, response_id, candidate_id)).fetchall()
            rules = db.execute("""SELECT account_key FROM web_task_delete_claims
                WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?""",
                (*scope, chat_id, title_digest)).fetchall()
            if (len(claims) != 1 or claims[0]["state"] != "claimed" or len(rules) > 1
                    or (rules and rules[0]["account_key"] != claims[0]["account_key"])):
                return
            stored_owner = claims[0]["account_key"]
            if db.execute("""DELETE FROM web_task_approval_claims WHERE account_key=? AND chat_id=? AND response_id=?
                             AND candidate_id=? AND state='claimed'""", (stored_owner, chat_id, response_id, candidate_id)).rowcount:
                db.execute("DELETE FROM web_task_delete_claims WHERE account_key=? AND chat_id=? AND title_digest=?",
                           (stored_owner, chat_id, title_digest))
            if not account_matches(owner, _op_store_mod().current_account_key()):
                raise PermissionError("Approval release account changed")

    def finish_web_task_approval(self, account: str, chat_id: str, response_id: str, candidate_id: str,
                                 *, continuation_verified: bool) -> None:
        owner = _op_store_mod().current_account_key()
        if not owner or not account_matches(account, owner):
            return
        state = "continuation_observed" if continuation_verified else "dispatch_unverified"
        with self._connect() as db:
            if not account_matches(owner, _op_store_mod().current_account_key()):
                return
            claims = db.execute("""SELECT account_key,state FROM web_task_approval_claims
                WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
                (*_account_parameters(owner), chat_id, response_id, candidate_id)).fetchall()
            if len(claims) != 1 or claims[0]["state"] != "claimed":
                return
            db.execute("""UPDATE web_task_approval_claims SET state=? WHERE account_key=? AND chat_id=?
                          AND response_id=? AND candidate_id=? AND state='claimed'""",
                       (state, claims[0]["account_key"], chat_id, response_id, candidate_id))
            if not account_matches(owner, _op_store_mod().current_account_key()):
                raise PermissionError("Approval finish account changed")

    def begin_task_input(self, operation_id: str, input_id: str, *, response_id: str,
                         candidate_id: str, worker_token: str, expected_worker_token: str | None = None) -> bool:
        """Claim one reply to an observed card; workers also prove current ownership."""
        account = _op_store_mod().current_account_key()
        if not account or not all((input_id, response_id, candidate_id, worker_token)):
            return False
        with self._connect() as db:
            if db.execute("SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=?",
                          (operation_id, input_id)).fetchone():
                return False
            row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if (row is None or not account_matches(row["account_key"], account) or row["operation"] != "gemini_run_task"
                    or not row["cleanup_protected"] or row["upstream_response_id"] != response_id
                    or row["upstream_candidate_id"] != candidate_id or not row["upstream_chat_id"]
                    or (expected_worker_token is not None and row["worker_token"] != expected_worker_token)
                    or row["state"] in {"completed", "failed", "unavailable", "cancelled"}
                    or db.execute("SELECT 1 FROM operation_artifacts WHERE operation_id=?", (operation_id,)).fetchone()):
                return False
            if db.execute("""SELECT 1 FROM web_task_approval_claims WHERE account_key IN (?,?) AND chat_id=?
                             AND response_id=? AND candidate_id=?""",
                          (*_account_parameters(account), row["upstream_chat_id"], response_id, candidate_id)).fetchone():
                return False
            db.execute("INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
                       (operation_id, input_id, row["account_key"], response_id, candidate_id, self.clock()))
            db.execute("""UPDATE operations SET state='queued',phase='task_input_dispatched',
                          upstream_response_id=NULL,upstream_candidate_id=NULL,worker_token=?,worker_pid=NULL,
                          heartbeat_at=?,updated_at=?,verification_status=?,error_code=NULL WHERE operation_id=?""",
                       (worker_token, self.clock(), self.clock(),
                        "automatic_input_dispatched" if expected_worker_token is not None else "explicit_input_dispatched",
                        operation_id))
            return True

    def bind_pending_account(self, operation_id: str, *, worker_token: str, account_key: str) -> bool:
        """Bind only a newly created, unobserved operation held by this worker."""
        if not re.fullmatch(r"[0-9a-f]{64}", account_key):
            raise ValueError("invalid account key")
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET account_key=?, account_binding_pending=0, updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key IS NULL
                     AND account_binding_pending=1 AND upstream_chat_id IS NULL AND phase='created'""",
                (account_key, self.clock(), operation_id, worker_token),
            ).rowcount == 1

    def delete_expired(self, operation_id: str) -> None:
        with self._connect() as db:
            db.execute(
                f"""DELETE FROM operations WHERE operation_id=? AND created_at <= ? AND cleanup_protected=0
                     AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
                (operation_id, self.clock() - RETENTION_SECONDS, OMNI_VIDEO_API_BACKEND),
            )
            self._delete_orphan_metadata(db, operation_id)

    def is_cleanup_protected(self, chat_id: str) -> bool:
        """Protect unresolved Web media and explicitly protected operations from automatic deletion."""
        from .task_schedule_store import TaskScheduleGuardStore

        if TaskScheduleGuardStore(self.path).protects(chat_id):
            return True
        with self._connect() as db:
            return db.execute(
                f"""SELECT 1 FROM operations WHERE upstream_chat_id=?
                     AND (cleanup_protected=1 OR ({_UNVERIFIED_WEB_MEDIA})) LIMIT 1""",
                (chat_id, OMNI_VIDEO_API_BACKEND),
            ).fetchone() is not None

    def has_owned_task_chat(self, account_key: str, chat_id: str) -> bool:
        """Distinguish a known Task from Notebook-backed Chat in cleanup."""
        with self._connect() as db:
            return db.execute(
                """SELECT 1 FROM operations WHERE account_key IN (?,?) AND upstream_chat_id=?
                   AND operation='gemini_run_task' LIMIT 1""",
                (*_account_parameters(account_key), chat_id),
            ).fetchone() is not None

    def attach_late_chat(self, operation_id: str, chat_id: str) -> bool:
        """Atomically attach a late ID without changing status or reopening cleanup."""
        if not chat_id:
            raise ValueError("chat ID must not be empty")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET upstream_chat_id=COALESCE(upstream_chat_id, ?)
                   WHERE operation_id=? AND cleanup_protected=1
                     AND cleanup_state NOT IN ('completed', 'already_completed')
                     AND (upstream_chat_id IS NULL OR upstream_chat_id=?)""",
                (chat_id, operation_id, chat_id),
            )
            if cursor.rowcount:
                return True
            row = db.execute(
                "SELECT upstream_chat_id FROM operations WHERE operation_id=?", (operation_id,),
            ).fetchone()
            if row is None:
                raise LookupError("operation not found")
            if row["upstream_chat_id"] is not None and row["upstream_chat_id"] != chat_id:
                raise ValueError("late chat ID conflicts with the saved operation")
            return False

    def attach_research_observation(
        self, operation_id: str, chat_id: str, *, account_key: str,
        response_id: str | None = None, candidate_id: str | None = None,
    ) -> bool:
        """Bind an early/late research identity without reopening or replacing work.

        Observation belongs to the recorded account even after its worker loses
        the lease or the caller switches accounts. This only stores metadata;
        the caller must verify the current account before scheduling cleanup.
        """
        if (not all(isinstance(value, str) and value.strip() for value in (operation_id, chat_id, account_key))
                or any(value is not None and (not isinstance(value, str) or not value.strip())
                       for value in (response_id, candidate_id))):
            return False
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET upstream_chat_id=COALESCE(upstream_chat_id,?),
                   upstream_response_id=COALESCE(upstream_response_id,?),
                   upstream_candidate_id=COALESCE(upstream_candidate_id,?),
                   state=CASE WHEN phase IN ('created','chat_observed') THEN 'partial' ELSE state END,
                   verification_status=CASE WHEN phase IN ('created','chat_observed')
                     THEN 'start_outcome_unverified' ELSE verification_status END,
                   phase=CASE WHEN phase IN ('created','chat_observed')
                     THEN 'plan_outcome_unverified' ELSE phase END, updated_at=?
                   WHERE operation_id=? AND account_key IN (?,?) AND media_type IS NULL AND cleanup_protected=1
                     AND cleanup_state NOT IN ('completed','already_completed')
                     AND (upstream_chat_id IS NULL OR upstream_chat_id=?)
                     AND (? IS NULL OR upstream_response_id IS NULL OR upstream_response_id=?)
                     AND (? IS NULL OR upstream_candidate_id IS NULL OR upstream_candidate_id=?)""",
                (chat_id, response_id, candidate_id, self.clock(), operation_id, *_account_parameters(account_key), chat_id,
                 response_id, response_id, candidate_id, candidate_id),
            ).rowcount == 1

    def bind_research_turn(self, operation_id: str, *, account_key: str, chat_id: str,
                           response_id: str, candidate_id: str) -> bool:
        """Bind an observed plan turn once, without replacing a different identity."""
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET upstream_response_id=?, upstream_candidate_id=?, updated_at=?
                   WHERE operation_id=? AND account_key IN (?,?) AND upstream_chat_id=? AND cleanup_protected=1
                     AND phase IN ('created','chat_observed','plan_created','plan_outcome_unverified')
                     AND (upstream_response_id IS NULL OR upstream_response_id=?)
                     AND (upstream_candidate_id IS NULL OR upstream_candidate_id=?)""",
                (response_id, candidate_id, self.clock(), operation_id, *_account_parameters(account_key), chat_id,
                 response_id, candidate_id),
            ).rowcount == 1

    def reject_research_turn(self, operation_id: str, *, account_key: str, chat_id: str,
                             response_id: str, candidate_id: str) -> bool:
        """Commit definite rejection only while confirmation remains unclaimed."""
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET state='failed',phase='plan_rejected',cleanup_protected=0,
                   error_code='UPSTREAM_REJECTED',verification_status='research_rejection_observed',updated_at=?
                   WHERE operation_id=? AND account_key IN (?,?) AND upstream_chat_id=? AND upstream_response_id=?
                     AND upstream_candidate_id=? AND phase='plan_outcome_unverified' AND cleanup_protected=1""",
                (self.clock(), operation_id, *_account_parameters(account_key), chat_id, response_id, candidate_id),
            ).rowcount == 1

    def claim_research_confirmation(self, operation_id: str, *, expected_phase: str) -> bool:
        """Claim exactly one confirmation before any upstream confirmation request."""
        if expected_phase not in {"plan_created", "plan_outcome_unverified"}:
            raise ValueError("invalid confirmation claim phase")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET phase='confirmation_requested', updated_at=?
                   WHERE operation_id=? AND phase=? AND cleanup_protected=1
                     AND upstream_chat_id IS NOT NULL
                     AND cleanup_state NOT IN ('completed', 'already_completed')""",
                (self.clock(), operation_id, expected_phase),
            )
            return bool(cursor.rowcount)

    def release_cleanup(self, operation_id: str) -> None:
        """Release only after a report was obtained or a definite pre-start failure."""
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE operations SET cleanup_protected=0, updated_at=? WHERE operation_id=?",
                (self.clock(), operation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("operation not found")

    def update_cleanup(self, operation_id: str, state: str) -> None:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE operations SET cleanup_state=?, updated_at=? WHERE operation_id=?",
                (state, self.clock(), operation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("operation not found")

    def reconcile_media_cleanup(self, expected: OperationRecord) -> bool:
        """Apply verified cleanup to one unchanged Web media snapshot."""
        with self._connect() as db:
            row = db.execute(
                """SELECT state, phase, verification_status, error_code, cleanup_state, worker_pid, heartbeat_at,
                          EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                              AS has_local_artifact
                   FROM operations WHERE operation_id=? AND account_key=? AND upstream_chat_id=?
                     AND media_type=? AND effective_backend IS NOT ? AND retain_chat=0 AND cleanup_protected=0
                     AND worker_token IS ? AND updated_at=?""",
                (expected.operation_id, expected.account_key, expected.upstream_chat_id, expected.media_type,
                 OMNI_VIDEO_API_BACKEND, expected.worker_token, expected.updated_at),
            ).fetchone()
            if row is None or not account_matches(expected.account_key, _op_store_mod().current_account_key()):
                return False
            state, phase = row["state"], row["phase"]
            verification, error = row["verification_status"], row["error_code"]
            if state not in {"completed", "failed", "unavailable", "cancelled"}:
                if phase == "media_rejected" and error in {
                    "UPSTREAM_LIMIT_EXCEEDED", "ARTIFACT_NOT_RETURNED", "UPSTREAM_REJECTED",
                }:
                    state = "failed"
                elif not row["has_local_artifact"]:
                    state, phase = "unavailable", "remote_media_already_cleaned"
                    verification, error = phase, "CAPABILITY_UNAVAILABLE"
            if (expected.worker_token is None and row["worker_pid"] is None and row["heartbeat_at"] is None
                    and row["cleanup_state"] == "completed" and state == row["state"]):
                return True
            return db.execute(
                """UPDATE operations SET cleanup_state='completed',worker_token=NULL,worker_pid=NULL,
                          heartbeat_at=NULL,updated_at=?,state=?,phase=?,verification_status=?,error_code=?
                   WHERE operation_id=?""",
                (self.clock(), state, phase, verification, error, expected.operation_id),
            ).rowcount == 1

    def update(
        self, operation_id: str, *, state: str, phase: str,
        upstream_chat_id: str | None = None, upstream_operation_id: str | None = None,
        verification_status: str = "not_observed",
    ) -> None:
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET state=?, phase=?, updated_at=?,
                upstream_chat_id=COALESCE(?, upstream_chat_id),
                upstream_operation_id=COALESCE(?, upstream_operation_id),
                verification_status=? WHERE operation_id=? AND (state != 'completed' OR ? = 'completed')""",
                (state, phase, self.clock(), upstream_chat_id, upstream_operation_id,
                 verification_status, operation_id, state),
            )
            if cursor.rowcount != 1:
                if db.execute("SELECT 1 FROM operations WHERE operation_id=?", (operation_id,)).fetchone() is None:
                    raise LookupError("operation not found")

__all__ = ['_OperationStoreApprovalsMixin']
