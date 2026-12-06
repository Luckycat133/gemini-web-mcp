"""Shared checkpoint, identity, and error helpers for task jobs."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import inspect
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..constants import is_generation_failure_reply
from ..domain import (
    CleanupObservation,
    CleanupState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    result_from_exception,
)
from ..domain.operations import OperationReadData, operation_failure_code
from ..domain.web_tasks import TASK_STATUS_FAILED, TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import operation_account_matches
from ..infrastructure.operation_store import RETENTION_SECONDS
from ..services.artifacts import response_chat_id
from ..services.cleanup_scope import observe_cleanup_frames
from ..services.deadlines import await_before_deadline
from ..services.model_policy import ModelPolicyError, model_policy_scope, model_selection_from_response
from ..services.notebooklm import resolve_notebook_context
from ..services.web_context_transport import fetch_task_metadata, fetch_workflow_turn, refresh_task_schedule_guard
from ..services.web_context_transport import fetch_task_file_cards
from .task_result_storage import TaskResultUnavailable, load_task_files, load_task_result, save_task_result
from .task_file_artifacts import save_task_file
from .task_inputs import auto_approve_task_input, task_auto_approve_enabled
from .task_inputs import input_handle as _input_id

logger = logging.getLogger(__name__)

TASK_INIT_TIMEOUT_SECONDS = 60.0
TASK_READBACK_TIMEOUT_SECONDS = 60.0
TASK_IN_PROGRESS_CLEANUP_SECONDS = 1800
TASK_ANSWER_MAX_CHARS = 4000
TASK_COMPLETED_STATUS = 3
# A native setup card was observed while this goal status was 8. The status
# itself remains unknown; only an exact, independently read card is classified.
_TASK_SETUP_OBSERVED_STATUS = 8
_TASK_TERMINAL_STATES = frozenset({
    OperationState.FAILED,
    OperationState.TIMED_OUT,
    OperationState.CANCELLED,
    OperationState.UNAVAILABLE,
})
_TASK_CLEANUP_REMOVED = "task_removed_after_cleanup"




class _LostTaskLease(RuntimeError):
    """The worker lost its lease or the account changed; stop without replaying generation."""


def _task_unknown(
    store: Any, operation_id: str, worker_token: str, *, code: str | None = None,
    phase: str = "task_outcome_unverified",
) -> None:
    """Record an unverified partial outcome while keeping cleanup protection."""
    store.finish_worker(
        operation_id, worker_token=worker_token, state="partial", phase=phase,
        verification_status="not_observed", error_code=code,
    )


def _task_input_rejected(store: Any, operation_id: str, worker_token: str) -> None:
    store.finish_worker(
        operation_id, worker_token=worker_token, state="failed", phase="input_rejected",
        verification_status="input_rejected", error_code="INVALID_ARGUMENT",
    )


def _task_response_identity(value: Any) -> tuple[str, str | None, str | None] | None:
    """Extract opaque (chat_id, response_id, candidate_id) from one upstream frame."""
    cid = response_chat_id(value)
    metadata = getattr(value, "metadata", None)
    rid = metadata[1] if isinstance(metadata, (list, tuple)) and len(metadata) > 1 else None
    try:
        rcid = getattr(value, "rcid", None)
    except (IndexError, AttributeError):
        rcid = None
    if not rcid and isinstance(metadata, (list, tuple)) and len(metadata) > 2:
        rcid = metadata[2]
    if not cid or not isinstance(cid, str):
        return None
    return cid, rid if isinstance(rid, str) else None, rcid if isinstance(rcid, str) else None


def _checkpoint_task(store: Any, operation_id: str, worker_token: str, response: Any,
                     previous_turn: tuple[str, str] | None = None) -> None:
    """Persist the first observed Task identity; never overwrite a conflicting turn."""
    record = store.get(operation_id) if hasattr(store, "get") else None
    cid = response_chat_id(response) or ""
    if record is not None and (not operation_account_matches(record) or not store.is_worker_owner(operation_id, worker_token)):
        if cid:
            store.attach_late_chat(operation_id, cid)
        raise _LostTaskLease()
    metadata = getattr(response, "metadata", ())
    rid = metadata[1] if isinstance(metadata, (list, tuple)) and len(metadata) > 1 else ""
    try:
        rcid = getattr(response, "rcid", "")
    except (IndexError, AttributeError):
        rcid = ""
    if not rcid and isinstance(metadata, (list, tuple)) and len(metadata) > 2:
        rcid = metadata[2]
    if previous_turn is not None:
        if rid == previous_turn[0]:
            rid, rcid = "", ""
        elif rcid == previous_turn[1]:
            # ChatSession keeps the previous candidate while receiving the new
            # RID. Never checkpoint that stale candidate as the new answer.
            rcid = ""
    selection = model_selection_from_response(response)
    selected = {"selected_model": selection.effective_model} if selection is not None else {}
    if cid and not store.checkpoint_media(
        operation_id, worker_token=worker_token, chat_id=cid,
        response_id=rid or None, candidate_id=rcid or None,
        **selected,
    ):
        # A replacement worker may have taken the lease while the SDK request
        # was still receiving its first CID. Save only the opaque ID under the
        # existing protected operation; never schedule under a different account
        # or replace a conflicting identity.
        store.attach_late_chat(operation_id, cid)
        raise _LostTaskLease()
    if record is not None and not operation_account_matches(record):
        raise _LostTaskLease()


def _optional_scope(client: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Enter a client-scoped context when the SDK client offers it."""
    factory = getattr(client, name, None)
    if not callable(factory):
        if name == "notebook_scope" and (not args or not args[0]):
            return nullcontext()
        raise ModelPolicyError("The required Web workflow transport is unavailable.")
    return factory(*args, **kwargs)


def _task_account_mismatch() -> DomainResult[OperationReadData]:
    return DomainResult.failure(
        DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
        verification_status="account_mismatch_or_unbound",
    )


def _partial_saved_answer(record: Any, saved: Any, *, reason: str) -> DomainResult[OperationReadData]:
    """Keep a verified answer usable when its associated file set is uncertain."""
    notebook_chat = record.operation == "gemini_notebook_chat"
    # Notebook Chat has no associated Task files. A failure here means its
    # answer itself failed revalidation, so an earlier snapshot is stale.
    artifact, preview = saved if saved is not None and not notebook_chat else (None, None)
    data = OperationReadData(
        operation_id=record.operation_id, operation=record.operation, state=OperationState.PARTIAL,
        continuation_possible=bool(record.cleanup_protected), report_available=False,
        verification_status=reason, task_response=preview[:TASK_ANSWER_MAX_CHARS] if preview else None,
        execution_mode="chat" if notebook_chat else "task", upstream_chat_id=record.upstream_chat_id,
        artifacts=(artifact,) if artifact is not None else (),
        artifact_state=artifact.state if artifact is not None else None,
    )
    message = ("Notebook Chat answer artifact could not be reverified." if notebook_chat
               else "Task file evidence is incomplete; the saved answer remains available.")
    return _task_read_result(data, warnings=(DomainWarning(code=reason, message=message),))


def _setup_app_name(turn: Any, cid: str, rid: str, rcid: str) -> str | None:
    if (not isinstance(turn, dict) or turn.get("chat_id") != cid or turn.get("rid") != rid
            or turn.get("rcid") != rcid or turn.get("setup_required") is not True
            or turn.get("setup_kind") != "app_connection"):
        return None
    name = turn.get("setup_app_name")
    if (not isinstance(name, str) or not name.strip() or len(name) > 160
            or any(ord(character) < 32 for character in name)):
        return None
    return name


def _native_task_url(cid: str) -> str:
    return "https://gemini.google.com/app/" + quote(cid.removeprefix("c_"), safe="")


def _task_read_result(
    data: OperationReadData, *, warnings: tuple[DomainWarning, ...] = (),
) -> DomainResult[OperationReadData]:
    if data.state in _TASK_TERMINAL_STATES:
        workflow = "Notebook Chat" if data.execution_mode == "chat" else "Task"
        return DomainResult.failure(
            operation_failure_code(data.error_code), f"The {workflow} operation did not complete.",
            data=data, operation_state=data.state, verification_status=data.verification_status,
            warnings=warnings,
        )
    return DomainResult.success(
        data, operation_state=data.state, verification_status=data.verification_status, warnings=warnings,
    )

__all__ = ['_LostTaskLease', '_task_unknown', '_task_input_rejected', '_task_response_identity', '_checkpoint_task', '_optional_scope', '_task_account_mismatch', '_partial_saved_answer', '_setup_app_name', '_native_task_url', '_task_read_result']
