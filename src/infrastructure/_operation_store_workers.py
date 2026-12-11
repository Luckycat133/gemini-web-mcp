"""Worker lease, media checkpoint, and artifact persistence for OperationStore."""

from __future__ import annotations

import os
import hashlib
import re
from pathlib import Path

from .operation_schema import SCHEMA_VERSION as SCHEMA_VERSION
from .account_identity import account_matches, omni_video_api_key, omni_video_owner
from ..constants import NATIVE_MEDIA_BROWSER_BACKEND, OMNI_VIDEO_API_BACKEND
from ..domain.artifacts import Artifact
from ._operation_store_types import (
    OperationRecord as OperationRecord,
    RETENTION_SECONDS as RETENTION_SECONDS,
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    _UNVERIFIED_WEB_MEDIA as _UNVERIFIED_WEB_MEDIA,
    _account_parameters as _account_parameters,
    _record_from_row as _record_from_row,
    default_operation_db_path as default_operation_db_path,
)


def _op_store_mod():
    from . import operation_store
    return operation_store


class _OperationStoreWorkersMixin:
    def configure_media(self, operation_id: str, media_type: str, output_dir: str, filename: str,
                        request_model: str | None, effective_backend: str | None,
                        *, worker_token: str | None = None) -> bool:
        """Persist only modality, model metadata and the requested Artifact destination."""
        if media_type not in {"image", "video", "music"}:
            raise ValueError("unsupported media type")
        if not filename or Path(filename).name != filename or filename in {".", ".."}:
            raise ValueError("invalid artifact filename")
        destination = str(Path(output_dir).expanduser().resolve())
        values = (media_type, destination, filename, request_model, effective_backend)
        with self._connect() as db:
            row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                raise LookupError("operation not found")
            if worker_token is not None and row["worker_token"] != worker_token:
                return False
            if row["media_type"] is not None:
                saved = tuple(row[key] for key in ("media_type", "output_dir", "filename", "request_model", "effective_backend"))
                if saved != values:
                    raise ValueError("media operation configuration cannot be replaced")
                return True
            db.execute(
                """UPDATE operations SET media_type=?, output_dir=?, filename=?, request_model=?,
                   effective_backend=?, updated_at=? WHERE operation_id=?""",
                (*values, self.clock(), operation_id),
            )
            return True

    def claim_worker(self, operation_id: str, worker_token: str, *, stale_after_seconds: float = 60) -> bool:
        """Claim a worker lease without changing the saved upstream workflow phase."""
        now = self.clock()
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET worker_token=?, worker_pid=NULL, heartbeat_at=?, updated_at=?
                   WHERE operation_id=? AND (state NOT IN ('completed','failed','unavailable','cancelled')
                     OR (state='completed' AND media_type IS NOT NULL
                         AND (retain_chat=0 OR (effective_backend=? AND cleanup_protected=1))
                         AND cleanup_state NOT IN ('completed','already_completed')
                         AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?))
                     OR (state='failed' AND effective_backend=? AND phase='omni_rejected'
                         AND (retain_chat=0 OR cleanup_protected=1) AND upstream_operation_id IS NOT NULL
                         AND cleanup_state NOT IN ('completed','already_completed'))
                     OR (state='completed' AND operation IN ('gemini_research','gemini_deep_research')
                         AND retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')
                         AND (cleanup_protected=1 OR verification_status='research_artifact_verified'))
                     OR (state IN ('completed','failed') AND operation IN ('gemini_run_task','gemini_notebook_chat')
                         AND (state != 'failed' OR phase IN ('task_failed','task_failure_saved'))
                         AND (cleanup_protected=1 OR (retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')))))
                     AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)""",
                (worker_token, now, now, operation_id, OMNI_VIDEO_API_BACKEND, operation_id, OMNI_VIDEO_API_BACKEND,
                 now - stale_after_seconds),
            )
            return cursor.rowcount == 1

    def bind_worker(self, operation_id: str, worker_token: str, pid: int) -> bool:
        with self._connect() as db:
            return db.execute(
                "UPDATE operations SET worker_pid=? WHERE operation_id=? AND worker_token=?",
                (pid, operation_id, worker_token),
            ).rowcount == 1

    def heartbeat_worker(self, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return db.execute(
                "UPDATE operations SET heartbeat_at=? WHERE operation_id=? AND worker_token=?",
                (self.clock(), operation_id, worker_token),
            ).rowcount == 1

    def is_worker_owner(self, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM operations WHERE operation_id=? AND worker_token=?",
                (operation_id, worker_token),
            ).fetchone() is not None

    def retire_worker(self, operation_id: str, worker_token: str) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
                   WHERE operation_id=? AND worker_token=?""", (operation_id, worker_token),
            )

    def reap_stale_workers(self, *, stale_after_seconds: float = 60.0) -> int:
        """Clear expired worker leases on non-terminal rows so dead operations can be reclaimed.

        Only heartbeats older than ``stale_after_seconds`` (or missing heartbeats on
        leased rows) are reaped; actively heartbeating workers are left untouched, so
        cross-host and mock PIDs behave deterministically.
        """
        cutoff = self.clock() - stale_after_seconds
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
                   WHERE state IN ('queued', 'running', 'partial')
                     AND worker_token IS NOT NULL
                     AND (heartbeat_at IS NULL OR heartbeat_at < ?)""",
                (cutoff,),
            )
            return cursor.rowcount

    def begin_omni_video(self, operation_id: str, *, worker_token: str) -> bool:
        """Durably claim the one paid submission before sending it."""
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET state='running',phase='omni_dispatching',updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND phase='created' AND upstream_operation_id IS NULL""",
                (self.clock(), operation_id, worker_token, omni_video_owner(omni_video_api_key()),
                 OMNI_VIDEO_API_BACKEND),
            ).rowcount == 1

    def checkpoint_omni_interaction(self, operation_id: str, interaction_id: str, *, worker_token: str) -> bool:
        """Save the first accepted interaction, so recovery can only read it."""
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET upstream_operation_id=?,state='queued',phase='omni_observing',
                   verification_status='upstream_identity_observed',updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND phase='omni_dispatching' AND upstream_operation_id IS NULL""",
                (interaction_id, self.clock(), operation_id, worker_token,
                 omni_video_owner(omni_video_api_key()), OMNI_VIDEO_API_BACKEND),
            ).rowcount == 1

    def finish_omni_cleanup(self, operation_id: str, state: str, *, worker_token: str) -> bool:
        """Record an explicit retention decision or verified interaction absence."""
        if state not in {"pending", "completed", "retained"}:
            raise ValueError("unsupported Omni cleanup state")
        with self._connect() as db:
            return db.execute(
                """UPDATE operations SET cleanup_state=?,cleanup_protected=?,updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND (state='completed' OR (state='failed' AND phase='omni_rejected'))""",
                (state, int(state == "pending"), self.clock(), operation_id, worker_token,
                 omni_video_owner(omni_video_api_key()), OMNI_VIDEO_API_BACKEND),
            ).rowcount == 1

    def checkpoint_media(self, operation_id: str, *, worker_token: str, chat_id: str,
                         response_id: str | None = None, candidate_id: str | None = None,
                         selected_model: str | None = None, native_submission: bool = False) -> bool:
        """Protect one turn and save its dispatched selector when observed.

        ``selected_model`` comes from client selection metadata, independently
        of the caller's ``requested_model``. Missing metadata on later identity
        frames keeps the saved selector intact, including for Task workflows.
        """
        if not chat_id:
            raise ValueError("chat ID must not be blank")
        with self._connect() as db:
            row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or row["worker_token"] != worker_token or not row["cleanup_protected"]:
                return False
            for field, value in (("upstream_chat_id", chat_id), ("upstream_response_id", response_id),
                                 ("upstream_candidate_id", candidate_id)):
                if value and row[field] and row[field] != value:
                    raise ValueError("media response identity conflicts with saved operation")
            native_submitted = native_submission or row["phase"] == "native_media_submitted"
            phase = "native_media_submitted" if native_submitted and not (response_id or row["upstream_response_id"]) else "generation_observed"
            db.execute(
                """UPDATE operations SET upstream_chat_id=?,
                   upstream_response_id=COALESCE(upstream_response_id, ?),
                   upstream_candidate_id=COALESCE(upstream_candidate_id, ?),
                   request_model=COALESCE(?, request_model),
                   effective_backend=CASE WHEN ? THEN ? ELSE effective_backend END,
                   state='running', phase=?, verification_status='upstream_identity_observed',
                   updated_at=? WHERE operation_id=? AND worker_token=?""",
                (chat_id, response_id, candidate_id, selected_model, native_submission, NATIVE_MEDIA_BROWSER_BACKEND,
                 phase, self.clock(), operation_id, worker_token),
            )
            return True

    def save_media_artifacts(self, operation_id: str, artifacts: tuple, *, worker_token: str,
                             artifact_state: str, verification_status: str = "local_artifacts_verified") -> bool:
        """Atomically checkpoint completed local files, excluding URLs and response text."""
        record = self.get(operation_id)
        if record is None or not record.output_dir:
            raise ValueError("missing media destination")
        destination = Path(record.output_dir).resolve()
        rows = []
        for artifact in artifacts:
            if not artifact.local_path:
                continue
            path = Path(artifact.local_path).resolve()
            if not path.is_relative_to(destination) or not path.is_file() or path.stat().st_size <= 0:
                raise ValueError("artifact is not a nonempty file in the requested destination")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            kind = getattr(artifact.kind, "value", artifact.kind)
            rows.append((operation_id, artifact.id, kind, artifact.mime_type, str(path), path.stat().st_size, digest))
        if not rows:
            raise ValueError("completed media requires a saved local artifact")
        with self._connect() as db:
            if db.execute("SELECT 1 FROM operations WHERE operation_id=? AND worker_token=?",
                          (operation_id, worker_token)).fetchone() is None:
                return False
            db.execute("DELETE FROM operation_artifacts WHERE operation_id=?", (operation_id,))
            db.executemany("INSERT INTO operation_artifacts VALUES (?,?,?,?,?,?,?)", rows)
            db.execute(
                """UPDATE operations SET state='completed',phase='artifacts_saved',artifact_state=?,error_code=NULL,
                   verification_status=?,updated_at=? WHERE operation_id=?""",
                (artifact_state, verification_status, self.clock(), operation_id),
            )
            return True

    def get_media_artifacts(self, operation_id: str) -> tuple[dict, ...]:
        with self._connect(read_only=True) as db:
            return tuple(dict(row) for row in db.execute(
                "SELECT artifact_id,kind,mime_type,local_path,size_bytes,sha256 FROM operation_artifacts WHERE operation_id=?",
                (operation_id,),
            ))

    def save_research_result_artifact(self, expected: OperationRecord, artifact: Artifact) -> None:
        """Checkpoint one full Research report without storing its body or URLs."""
        import stat

        if (expected.operation not in {"gemini_research", "gemini_deep_research"}
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", expected.operation_id)
                or not expected.upstream_chat_id or not expected.account_key
                or not account_matches(expected.account_key, _op_store_mod().current_account_key())):
            raise ValueError("Research report ownership could not be verified")
        root = self.path.resolve().parent / "artifacts"
        directory = root / expected.operation_id
        destination = directory / "research-report.md"
        if (root.is_symlink() or directory.is_symlink() or destination.is_symlink()
                or artifact.local_path != str(destination) or artifact.kind.value != "report"
                or artifact.mime_type != "text/markdown"):
            raise ValueError("Invalid research report location")
        fd = os.open(destination, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            content = stream.read(50_000_001)
        if (not stat.S_ISREG(info.st_mode) or not content or len(content) > 50_000_000
                or len(content) != artifact.size_bytes or not content.decode("utf-8").strip()):
            raise ValueError("Research report bytes were not saved")
        digest = hashlib.sha256(content).hexdigest()
        identity_material = "\0".join((str(destination), expected.account_key, expected.upstream_chat_id,
                                      expected.upstream_response_id or "", expected.upstream_candidate_id or ""))
        identity = "artifact_" + hashlib.sha256(identity_material.encode()).hexdigest()[:24]
        if digest != artifact.verification.details.get("sha256") or artifact.id != identity:
            raise ValueError("Research report digest changed")
        with self._connect() as db:
            row = db.execute("SELECT * FROM operations WHERE operation_id=?", (expected.operation_id,)).fetchone()
            identity_fields = ("operation", "account_key", "upstream_chat_id", "upstream_response_id", "upstream_candidate_id")
            if (row is None or not account_matches(expected.account_key, _op_store_mod().current_account_key())
                    or any(row[key] != getattr(expected, key) for key in identity_fields)
                    or row["state"] in {"failed", "unavailable", "cancelled"}):
                raise ValueError("Research report identity changed")
            previous = db.execute("SELECT artifact_id,sha256 FROM operation_artifacts WHERE operation_id=?",
                                  (expected.operation_id,)).fetchall()
            if previous and (len(previous) != 1 or previous[0]["artifact_id"] != artifact.id
                             or previous[0]["sha256"] != digest):
                raise ValueError("The original report cannot be replaced")
            db.execute("INSERT OR REPLACE INTO operation_artifacts VALUES (?,?,?,?,?,?,?)",
                       (expected.operation_id, artifact.id, "report", "text/markdown", str(destination), len(content), digest))
            db.execute("""UPDATE operations SET state='completed',phase='research_report_saved',
                verification_status='research_artifact_verified',artifact_state='local',error_code=NULL,updated_at=?
                WHERE operation_id=?""", (self.clock(), expected.operation_id))

    def save_task_result_artifact(self, operation_id: str, artifact: Artifact) -> None:
        """Save a verified Task output locator and digest; never its text."""
        if not re.fullmatch(r"op_[A-Za-z0-9_-]{1,128}", operation_id):
            raise ValueError("invalid Task handle")
        destination = (self.path.resolve().parent / "artifacts" / operation_id / "task-result.md").resolve()
        if not artifact.local_path or Path(artifact.local_path).resolve() != destination:
            raise ValueError("Task result is outside its operation directory")
        content = destination.read_bytes()
        if not content or len(content) != artifact.size_bytes:
            raise ValueError("Task result was not saved")
        digest = hashlib.sha256(content).hexdigest()
        with self._connect() as db:
            record = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if (record is None or record["operation"] not in {"gemini_run_task", "gemini_notebook_chat"}
                    or not account_matches(record["account_key"], _op_store_mod().current_account_key()) or not record["cleanup_protected"]):
                raise ValueError("Task result ownership could not be verified")
            previous = db.execute("SELECT sha256 FROM operation_artifacts WHERE operation_id=? AND kind='report'", (operation_id,)).fetchone()
            if previous is not None and previous["sha256"] != digest:
                raise ValueError("The saved Task result changed")
            db.execute(
                """INSERT OR REPLACE INTO operation_artifacts
                   (operation_id,artifact_id,kind,mime_type,local_path,size_bytes,sha256) VALUES (?,?,?,?,?,?,?)""",
                (operation_id, artifact.id, "report", "text/markdown", str(destination), len(content), digest),
            )
            db.execute("UPDATE operations SET output_dir=?,artifact_state='local',updated_at=? WHERE operation_id=?",
                       (str(destination.parent), self.clock(), operation_id))

    def commit_task_files(self, operation_id: str, *, response_id: str, candidate_id: str,
                          artifacts: tuple[Artifact, ...]) -> None:
        """Atomically publish the complete same-turn file set after verifying local bytes."""
        root = (self.path.resolve().parent / "artifacts" / operation_id).resolve()
        rows = []
        for artifact in artifacts:
            if not artifact.local_path or artifact.kind.value != 'file':
                raise ValueError('Invalid Task file artifact')
            path = Path(artifact.local_path).resolve()
            if path.parent != root or not path.name.startswith('task-file-'):
                raise ValueError('Invalid Task file location')
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if (not path.is_file() or path.stat().st_size != artifact.size_bytes
                    or digest != artifact.verification.details.get('sha256')):
                raise ValueError('Task file failed readback')
            rows.append((operation_id, artifact.id, 'file', artifact.mime_type, str(path), artifact.size_bytes, digest))
        if len({r[1] for r in rows}) != len(rows):
            raise ValueError('Duplicate Task file identity')
        with self._connect() as db:
            record = db.execute('SELECT * FROM operations WHERE operation_id=?', (operation_id,)).fetchone()
            if (record is None or record['operation'] != 'gemini_run_task' or not record['cleanup_protected']
                    or not account_matches(record['account_key'], _op_store_mod().current_account_key())
                    or record['upstream_response_id'] != response_id or record['upstream_candidate_id'] != candidate_id
                    or not db.execute("SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report'",
                                      (operation_id,)).fetchone()):
                raise ValueError('Task file ownership or identity changed')
            db.execute("DELETE FROM operation_artifacts WHERE operation_id=? AND kind='file'", (operation_id,))
            db.executemany('INSERT INTO operation_artifacts VALUES (?,?,?,?,?,?,?)', rows)
            db.execute('INSERT OR REPLACE INTO task_file_manifests VALUES (?,?,?,?,?)',
                       (operation_id, record['account_key'], response_id, candidate_id, len(rows)))

__all__ = ['_OperationStoreWorkersMixin']
