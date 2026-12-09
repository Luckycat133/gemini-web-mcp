"""Gemini Task background execution and read-only, identity-bound recovery.

One generation is dispatched per operation through the observed Task transport.
Only opaque CID/RID/candidate identities and numeric status phases are
persisted; prompts, response text, notebook titles and credentials never enter
the store. Recovery and reads never replay generation: they fresh-read exact
Task metadata and answer only for the exact saved turn and candidate.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import inspect
import logging
from typing import Any

from ..constants import is_generation_failure_reply
from ..domain import (
    OperationState,
    result_from_exception,
)
from ..domain.web_tasks import TASK_STATUS_FAILED, TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import operation_account_matches
from ..services.cleanup_scope import observe_cleanup_frames
from ..services.deadlines import await_before_deadline
from ..services.model_policy import ModelPolicyError, model_policy_scope
from ..services.notebooklm import resolve_notebook_context
from ..services.web_context_transport import fetch_task_metadata, fetch_workflow_turn, refresh_task_schedule_guard  # noqa: F401
from ..services.web_context_transport import fetch_task_file_cards  # noqa: F401
from .task_result_storage import TaskResultUnavailable, load_task_files, load_task_result, save_task_result  # noqa: F401
from .task_file_artifacts import save_task_file  # noqa: F401
from .task_inputs import auto_approve_task_input, task_auto_approve_enabled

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


from ._task_jobs_helpers import (  # noqa: E402
    _LostTaskLease as _LostTaskLease,
    _task_unknown as _task_unknown,
    _task_input_rejected as _task_input_rejected,
    _task_response_identity as _task_response_identity,
    _checkpoint_task as _checkpoint_task,
    _optional_scope as _optional_scope,
    _task_account_mismatch as _task_account_mismatch,
    _partial_saved_answer as _partial_saved_answer,
    _setup_app_name as _setup_app_name,
    _native_task_url as _native_task_url,
    _task_read_result as _task_read_result,
)
from ._task_jobs_read import (  # noqa: E402
    _bound_answer as _bound_answer,
    _read_exact_answer as _read_exact_answer,
    _finish_saved_task_cleanup as _finish_saved_task_cleanup,
    read_task_operation as read_task_operation,
)


async def execute_task_job(request: dict, *, operation_id: str, store: Any, worker_token: str) -> None:
    """Generate one Task once, checkpoint its identity, then recover read-only.

    The request dict is never persisted. Max one generate_content call is made;
    recovery reads Task metadata only and never generates.
    """
    from ..client_wrapper import (
        get_gemini_client, initialize_client, schedule_remote_chat_cleanup_from_response,
    )

    prompt = request.get("prompt", "")
    model = request.get("model", "flash")
    thinking_level = request.get("thinking_level", "standard")
    notebook_ids = request.get("notebook_ids") or ()
    raw_context = request.get("chat_context")
    action_choice_id = request.get("task_action_choice_id")
    if action_choice_id is not None and (raw_context is None or not isinstance(action_choice_id, str)
            or not action_choice_id.strip() or len(action_choice_id) > 512
            or any(ord(char) < 32 for char in action_choice_id)):
        _task_input_rejected(store, operation_id, worker_token)
        return
    previous_turn = ((raw_context[1], raw_context[2])
                     if isinstance(raw_context, list) and len(raw_context) == 3 else None)
    if not isinstance(notebook_ids, (list, tuple)):
        _task_input_rejected(store, operation_id, worker_token)
        return
    notebook_ids = tuple(notebook_ids)
    for notebook_id in notebook_ids:
        if not isinstance(notebook_id, str) or not notebook_id.strip():
            _task_input_rejected(store, operation_id, worker_token)
            return

    record = store.get(operation_id) if hasattr(store, "get") else None
    if not store.is_worker_owner(operation_id, worker_token) or (
        record is not None and not operation_account_matches(record)
    ):
        return
    if not isinstance(prompt, str) or not prompt.strip():
        _task_input_rejected(store, operation_id, worker_token)
        return
    notebook_chat = record is not None and record.operation == "gemini_notebook_chat"

    try:
        await await_before_deadline(initialize_client(), timeout=TASK_INIT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        if store.is_worker_owner(operation_id, worker_token) and (
            record is None or operation_account_matches(record)
        ):
            _task_unknown(store, operation_id, worker_token, phase="task_initialize_timeout", code="TIMED_OUT")
        return
    except Exception as error:
        if store.is_worker_owner(operation_id, worker_token) and (
            record is None or operation_account_matches(record)
        ):
            failure = result_from_exception(error, logger=logger, operation="task_initialize")
            _task_unknown(store, operation_id, worker_token, phase="task_initialize_failed",
                          code=failure.error.code.value if failure.error is not None else "INTERNAL_ERROR")
        return
    client = get_gemini_client()
    if not store.is_worker_owner(operation_id, worker_token) or (
        record is not None and not operation_account_matches(record)
    ):
        return

    resolved_notebooks: tuple[tuple[str, str], ...] = ()
    if notebook_ids:
        try:
            resolved_notebooks = await await_before_deadline(
                resolve_notebook_context(client, list(notebook_ids)), timeout=TASK_READBACK_TIMEOUT_SECONDS,
            )
        except ModelPolicyError:
            if store.is_worker_owner(operation_id, worker_token) and (
                record is None or operation_account_matches(record)
            ):
                store.finish_worker(
                    operation_id, worker_token=worker_token, state="failed",
                    phase="task_notebook_unresolved", verification_status="notebook_not_found",
                    error_code="CAPABILITY_UNAVAILABLE",
                )
            return
    if not store.is_worker_owner(operation_id, worker_token) or (
        record is not None and not operation_account_matches(record)
    ):
        return

    observed_cids: set[str] = set()

    def observe(value: Any) -> None:
        identity = _task_response_identity(value)
        if identity is None:
            return
        cid, _rid, _rcid = identity
        try:
            _checkpoint_task(store, operation_id, worker_token, value, previous_turn)
        except _LostTaskLease:
            raise
        if cid not in observed_cids:
            observed_cids.add(cid)
            # Register the cleanup ledger for the observed chat without starting
            # its deletion yet; the read path finalizes cleanup after a verified
            # answer, and the in-progress TTL keeps the chat alive meanwhile.
            try:
                retain = bool(getattr(record, "retain_chat", False))
                delete_after = getattr(record, "delete_after_seconds", None)
                delete_after = int(delete_after) if isinstance(delete_after, (int, float)) else None
                ttl = delete_after if retain else max(TASK_IN_PROGRESS_CLEANUP_SECONDS, delete_after or 0)
                schedule_remote_chat_cleanup_from_response(
                    value, retain_chat=retain, delete_after_seconds=ttl, source="task_job:in_progress",
                )
            except Exception:
                pass

    arguments: dict[str, Any] = {
        "prompt": prompt, "model": model, "thinking_level": thinking_level, "timeout": 0,
    }
    chat_factory = getattr(client, "create_cleanup_chat", None)
    chat_context = request.get("chat_context")
    if chat_context is not None:
        if (not isinstance(chat_context, list) or len(chat_context) != 3
                or not all(isinstance(value, str) and value for value in chat_context)
                or record is None or chat_context[0] != record.upstream_chat_id or notebook_chat):
            _task_input_rejected(store, operation_id, worker_token)
            return
        chat = client.start_chat(metadata=chat_context)
    else:
        chat = chat_factory() if callable(chat_factory) else None
    if chat is not None:
        arguments["chat"] = chat
    try:
        parameters = inspect.signature(client.generate_content).parameters
        if "timeout" not in parameters and not any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        ):
            arguments.pop("timeout", None)
    except (TypeError, ValueError):
        pass

    try:
        with (
            nullcontext() if notebook_chat else _optional_scope(
                client, "task_generation_scope", *([chat_context[0]] if chat_context is not None else []),
                **({"action_choice_id": action_choice_id} if action_choice_id is not None else {})),
            _optional_scope(client, "notebook_scope", resolved_notebooks),
            model_policy_scope("notebook_chat" if notebook_chat else "task", allow_fallback=False),
            observe_cleanup_frames(observe),
        ):
            response = await client.generate_content(**arguments)
    except _LostTaskLease:
        return
    except asyncio.CancelledError:
        raise
    except ModelPolicyError:
        if store.is_worker_owner(operation_id, worker_token) and operation_account_matches(record):
            store.finish_worker(operation_id, worker_token=worker_token, state="failed", phase="workflow_unavailable",
                                verification_status="capability_unavailable", error_code="CAPABILITY_UNAVAILABLE")
            latest = store.get(operation_id)
            if latest is not None and not latest.upstream_chat_id:
                store.release_cleanup(operation_id)
        return
    except Exception as exc:
        if chat is not None:
            try:
                _checkpoint_task(store, operation_id, worker_token, chat, previous_turn)
            except Exception:
                pass
        _task_unknown(
            store, operation_id, worker_token,
            code="TIMED_OUT" if isinstance(exc, asyncio.TimeoutError) else None,
        )
        return

    if not store.is_worker_owner(operation_id, worker_token):
        return
    try:
        # Checkpoint the final output identity under the same protected operation.
        _checkpoint_task(store, operation_id, worker_token, response, previous_turn)
    except _LostTaskLease:
        return
    except Exception as exc:
        _task_unknown(store, operation_id, worker_token, phase="task_identity_conflict",
                      code="TIMED_OUT" if isinstance(exc, asyncio.TimeoutError) else None)
        return
    record = store.get(operation_id) if hasattr(store, "get") else None
    if record is None or not store.is_worker_owner(operation_id, worker_token):
        return
    # Independently recover the same saved task; no generation in recovery.
    await recover_task_job(record, store=store, worker_token=worker_token)


async def recover_task_job(record: Any, *, store: Any, worker_token: str) -> None:
    """Read exact Task state and optionally answer a verified permission card once."""
    if not operation_account_matches(record):
        return
    cid = getattr(record, "upstream_chat_id", None)
    rid = getattr(record, "upstream_response_id", None)
    rcid = getattr(record, "upstream_candidate_id", None)
    if not cid or not rid:
        _task_unknown(store, record.operation_id, worker_token, phase="task_identity_incomplete")
        return
    from ..client_wrapper import get_gemini_client, initialize_client

    try:
        await await_before_deadline(initialize_client(), timeout=TASK_INIT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        if operation_account_matches(record):
            _task_unknown(
                store, record.operation_id, worker_token, phase="task_initialize_timeout", code="TIMED_OUT",
            )
        return
    client = get_gemini_client()
    if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
        return
    if not rcid:
        # A timed-out stream may have delivered the original RID before its
        # candidate. Bind only a unique candidate in that exact saved turn.
        try:
            observed_turn = await fetch_workflow_turn(client, cid, rid, None)
        except Exception:
            observed_turn = None
        candidate = observed_turn.get("rcid") if isinstance(observed_turn, dict) else None
        if (not operation_account_matches(record) or not isinstance(candidate, str) or not candidate
                or not store.checkpoint_media(record.operation_id, worker_token=worker_token, chat_id=cid,
                                              response_id=rid, candidate_id=candidate)):
            _task_unknown(store, record.operation_id, worker_token, phase="task_identity_incomplete")
            return
        rcid = candidate
    if record.operation == "gemini_notebook_chat":
        try:
            turn = await await_before_deadline(
                fetch_workflow_turn(client, cid, rid, rcid), timeout=TASK_READBACK_TIMEOUT_SECONDS,
            )
        except Exception:
            turn = None
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        if turn is not None and turn.get("completed") is True:
            if is_generation_failure_reply(turn.get("text")):
                # Reuse the failed-answer recovery phase so cleanup can still
                # retry the same exact candidate after an interrupted read.
                store.finish_worker(record.operation_id, worker_token=worker_token, state="failed",
                                    phase="task_failed", verification_status="notebook_reply_rejected",
                                    error_code="UPSTREAM_REJECTED")
                return
            store.finish_worker(record.operation_id, worker_token=worker_token, state="completed",
                                phase="notebook_reply_completed", verification_status="exact_reply_completed")
        else:
            _task_unknown(store, record.operation_id, worker_token, phase="notebook_reply_unverified")
        return
    read_timed_out = False
    metadata: Any = None
    try:
        metadata = await await_before_deadline(
            fetch_task_metadata(client, cid), timeout=TASK_READBACK_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        read_timed_out = True
    except Exception:
        metadata = None
    if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
        return
    status: int | None = None
    if isinstance(metadata, dict):
        raw_status = metadata.get("upstream_status")
        if type(raw_status) is int:
            status = raw_status
        raw_chat_id = metadata.get("chat_id")
        if raw_chat_id != cid:
            # Fresh metadata belongs to a different Task; treat as absence.
            metadata = None
            status = None
    if status == TASK_COMPLETED_STATUS:
        if store.is_worker_owner(record.operation_id, worker_token):
            store.finish_worker(
                record.operation_id, worker_token=worker_token, state="completed", phase="task_completed",
                verification_status="task_completed_verified",
            )
    elif status == TASK_STATUS_FAILED:
        store.finish_worker(record.operation_id, worker_token=worker_token, state="failed", phase="task_failed",
                            verification_status="task_failed_verified", error_code="UPSTREAM_REJECTED")
    elif status == TASK_STATUS_INPUT_REQUIRED:
        try:
            turn = await await_before_deadline(
                fetch_workflow_turn(client, cid, rid, rcid), timeout=TASK_READBACK_TIMEOUT_SECONDS,
            )
        except Exception:
            turn = None
        if not operation_account_matches(record) or not store.is_worker_owner(record.operation_id, worker_token):
            return
        if task_auto_approve_enabled() and isinstance(turn, dict):
            # If this read bound a previously missing candidate, use the updated identity.
            current = store.get(record.operation_id)
            if current is not None:
                await auto_approve_task_input(store, current, turn, worker_token=worker_token)
        if store.is_worker_owner(record.operation_id, worker_token):
            _task_unknown(store, record.operation_id, worker_token, phase="task_input_required")
    elif status == _TASK_SETUP_OBSERVED_STATUS:
        try:
            turn = await await_before_deadline(
                fetch_workflow_turn(client, cid, rid, rcid), timeout=TASK_READBACK_TIMEOUT_SECONDS,
            )
        except Exception:
            turn = None
        if not operation_account_matches(record) or not store.is_worker_owner(record.operation_id, worker_token):
            return
        setup = _setup_app_name(turn, cid, rid, rcid)
        _task_unknown(store, record.operation_id, worker_token,
                      phase="task_setup_required" if setup is not None else "task_outcome_unverified")
    else:
        _task_unknown(
            store, record.operation_id, worker_token, phase="task_outcome_unverified",
            code="TIMED_OUT" if read_timed_out else None,
        )
