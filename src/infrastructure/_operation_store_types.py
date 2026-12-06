"""Local metadata-only persistence for explicitly addressed long operations."""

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

RETENTION_SECONDS = 7 * 24 * 60 * 60
_MEDIA_TERMINAL = {"completed", "failed", "unavailable", "cancelled"}

# Legacy workers could clear the bit after exhausting read-back. An owned Web
# conversation still needs protection until there is durable outcome evidence.
_UNVERIFIED_WEB_MEDIA = """
    media_type IS NOT NULL AND upstream_chat_id IS NOT NULL
    AND effective_backend IS NOT ?
    AND cleanup_state NOT IN ('completed', 'already_completed')
    AND NOT (
        (state='completed' AND artifact_state IS 'local' AND EXISTS (
            SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id
        ))
        OR (phase='media_rejected' AND COALESCE(error_code, '') IN
            ('UPSTREAM_LIMIT_EXCEEDED', 'ARTIFACT_NOT_RETURNED', 'UPSTREAM_REJECTED'))
    )
"""


def _account_parameters(account: str | None) -> tuple[str | None, str | None]:
    """Bind a fixed-size SQL IN clause without weakening a missing scope."""
    keys = account_key_scope(account)
    return (keys[0], keys[-1]) if keys else (None, None)


@dataclass(frozen=True)
class OperationRecord:
    operation_id: str
    operation: str
    state: str
    phase: str
    created_at: float
    updated_at: float
    upstream_chat_id: str | None = None
    upstream_operation_id: str | None = None
    verification_status: str = "not_observed"
    retain_chat: bool = True
    delete_after_seconds: int | None = None
    cleanup_state: str = "not_scheduled"
    cleanup_protected: bool = True
    requested_model: str | None = None
    thinking_level: str | None = None
    media_type: str | None = None
    request_model: str | None = None
    effective_backend: str | None = None
    output_dir: str | None = None
    filename: str | None = None
    upstream_response_id: str | None = None
    upstream_candidate_id: str | None = None
    worker_token: str | None = None
    worker_pid: int | None = None
    heartbeat_at: float | None = None
    error_code: str | None = None
    artifact_state: str | None = None
    account_key: str | None = None
    account_binding_pending: bool = False
    source_operation_id: str | None = None
    source_artifact_id: str | None = None


def _record_from_row(row: sqlite3.Row) -> OperationRecord:
    data = dict(row)
    data["retain_chat"] = bool(data["retain_chat"])
    data["cleanup_protected"] = bool(data["cleanup_protected"])
    data["account_binding_pending"] = bool(data["account_binding_pending"])
    return OperationRecord(**data)


def default_operation_db_path() -> Path:
    configured = os.environ.get("GEMINI_OPERATION_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    state_root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state_root / "gemini-web-mcp" / "operations.sqlite3"



__all__ = ['OperationRecord', 'RETENTION_SECONDS', '_MEDIA_TERMINAL', '_UNVERIFIED_WEB_MEDIA', '_account_parameters', '_record_from_row', 'default_operation_db_path']
