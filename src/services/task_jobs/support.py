"""Gemini Task background execution and read-only, identity-bound recovery.

One generation is dispatched per operation through the observed Task transport.
Only opaque CID/RID/candidate identities and numeric status phases are
persisted; prompts, response text, notebook titles and credentials never enter
the store. Recovery and reads never replay generation: they fresh-read exact
Task metadata and answer only for the exact saved turn and candidate.
"""
from __future__ import annotations
import sys
from contextlib import nullcontext
import logging
from typing import Any
from urllib.parse import quote
from ...domain import CleanupObservation, CleanupState, DomainErrorCode, DomainResult, DomainWarning, OperationState
from gemini_web_core.domain.operations import OperationReadData, operation_failure_code
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from ..artifacts import response_chat_id  # type: ignore[import-not-found]
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.model_policy import model_selection_from_response
from ..task_result_storage import TaskResultUnavailable, load_task_files, load_task_result
logger = logging.getLogger(__name__)
TASK_INIT_TIMEOUT_SECONDS = 60.0
TASK_READBACK_TIMEOUT_SECONDS = 60.0
TASK_IN_PROGRESS_CLEANUP_SECONDS = 1800
TASK_ANSWER_MAX_CHARS = 4000
TASK_COMPLETED_STATUS = 3
_TASK_SETUP_OBSERVED_STATUS = 8
_TASK_TERMINAL_STATES = frozenset({OperationState.FAILED, OperationState.TIMED_OUT, OperationState.CANCELLED, OperationState.UNAVAILABLE})
_TASK_CLEANUP_REMOVED = 'task_removed_after_cleanup'

class _LostTaskLease(RuntimeError):
    """The worker lost its lease or the account changed; stop without replaying generation."""

def _task_unknown(store: Any, operation_id: str, worker_token: str, *, code: str | None=None, phase: str='task_outcome_unverified') -> None:
    """Record an unverified partial outcome while keeping cleanup protection."""
    store.finish_worker(operation_id, worker_token=worker_token, state='partial', phase=phase, verification_status='not_observed', error_code=code)

def _task_input_rejected(store: Any, operation_id: str, worker_token: str) -> None:
    store.finish_worker(operation_id, worker_token=worker_token, state='failed', phase='input_rejected', verification_status='input_rejected', error_code='INVALID_ARGUMENT')

def _task_response_identity(value: Any) -> tuple[str, str | None, str | None] | None:
    """Extract opaque (chat_id, response_id, candidate_id) from one upstream frame."""
    cid = response_chat_id(value)
    metadata = getattr(value, 'metadata', None)
    rid = metadata[1] if isinstance(metadata, (list, tuple)) and len(metadata) > 1 else None
    try:
        rcid = getattr(value, 'rcid', None)
    except (IndexError, AttributeError):
        rcid = None
    if not rcid and isinstance(metadata, (list, tuple)) and (len(metadata) > 2):
        rcid = metadata[2]
    if not cid or not isinstance(cid, str):
        return None
    return (cid, rid if isinstance(rid, str) else None, rcid if isinstance(rcid, str) else None)

def _checkpoint_task(store: Any, operation_id: str, worker_token: str, response: Any, previous_turn: tuple[str, str] | None=None) -> None:
    """Persist the first observed Task identity; never overwrite a conflicting turn."""
    record = store.get(operation_id) if hasattr(store, 'get') else None
    cid = response_chat_id(response) or ''
    if record is not None and (not operation_account_matches(record) or not store.is_worker_owner(operation_id, worker_token)):
        if cid:
            store.attach_late_chat(operation_id, cid)
        raise _LostTaskLease()
    metadata = getattr(response, 'metadata', ())
    rid = metadata[1] if isinstance(metadata, (list, tuple)) and len(metadata) > 1 else ''
    try:
        rcid = getattr(response, 'rcid', '')
    except (IndexError, AttributeError):
        rcid = ''
    if not rcid and isinstance(metadata, (list, tuple)) and (len(metadata) > 2):
        rcid = metadata[2]
    if previous_turn is not None:
        if rid == previous_turn[0]:
            rid, rcid = ('', '')
        elif rcid == previous_turn[1]:
            rcid = ''
    selection = model_selection_from_response(response)
    selected = {'selected_model': selection.effective_model} if selection is not None else {}
    if cid and (not store.checkpoint_media(operation_id, worker_token=worker_token, chat_id=cid, response_id=rid or None, candidate_id=rcid or None, **selected)):
        store.attach_late_chat(operation_id, cid)
        raise _LostTaskLease()
    if record is not None and (not operation_account_matches(record)):
        raise _LostTaskLease()

def _optional_scope(client: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    """Enter a client-scoped context when the SDK client offers it."""
    factory = getattr(client, name, None)
    if not callable(factory):
        if name == 'notebook_scope' and (not args or not args[0]):
            return nullcontext()
        raise getattr(sys.modules[__package__], 'ModelPolicyError')('The required Web workflow transport is unavailable.')
    return factory(*args, **kwargs)

def _task_account_mismatch() -> DomainResult[OperationReadData]:
    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, 'Operation account could not be verified.', verification_status='account_mismatch_or_unbound')

def _partial_saved_answer(record: Any, saved: Any, *, reason: str) -> DomainResult[OperationReadData]:
    """Keep a verified answer usable when its associated file set is uncertain."""
    notebook_chat = record.operation == 'gemini_notebook_chat'
    artifact, preview = saved if saved is not None and (not notebook_chat) else (None, None)
    data = OperationReadData(operation_id=record.operation_id, operation=record.operation, state=OperationState.PARTIAL, continuation_possible=bool(record.cleanup_protected), report_available=False, verification_status=reason, task_response=preview[:getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS')] if preview else None, execution_mode='chat' if notebook_chat else 'task', upstream_chat_id=record.upstream_chat_id, artifacts=(artifact,) if artifact is not None else (), artifact_state=artifact.state if artifact is not None else None)
    if artifact is None:
        workflow = 'Notebook Chat' if notebook_chat else 'Task'
        message = f'{workflow} answer artifact could not be reverified.'
    else:
        message = 'Task file evidence is incomplete; the saved answer remains available.'
    result: DomainResult[OperationReadData] = getattr(sys.modules[__package__], '_task_read_result')(data, warnings=(DomainWarning(code=reason, message=message),))
    return result


def _unverified_task_output(record: Any, store: Any) -> DomainResult[OperationReadData]:
    """After a cleanup await, only a freshly verified Task report can survive a file failure."""
    saved = None
    if record.operation == 'gemini_run_task':
        try:
            saved = load_task_result(store, record, include_text=True)
        except (TaskResultUnavailable, OSError, UnicodeError):
            pass
    return _partial_saved_answer(record, saved, reason='task_artifact_verification_failed')

def _setup_app_name(turn: Any, cid: str, rid: str, rcid: str) -> str | None:
    if not isinstance(turn, dict) or turn.get('chat_id') != cid or turn.get('rid') != rid or (turn.get('rcid') != rcid) or (turn.get('setup_required') is not True) or (turn.get('setup_kind') != 'app_connection'):
        return None
    name = turn.get('setup_app_name')
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or any((ord(character) < 32 for character in name)):
        return None
    return name

def _native_task_url(cid: str) -> str:
    return 'https://gemini.google.com/app/' + quote(cid.removeprefix('c_'), safe='')

def _task_read_result(data: OperationReadData, *, warnings: tuple[DomainWarning, ...]=()) -> DomainResult[OperationReadData]:
    if data.state in _TASK_TERMINAL_STATES:
        workflow = 'Notebook Chat' if data.execution_mode == 'chat' else 'Task'
        return DomainResult.failure(operation_failure_code(data.error_code), f'The {workflow} operation did not complete.', data=data, operation_state=data.state, verification_status=data.verification_status, warnings=warnings)
    return DomainResult.success(data, operation_state=data.state, verification_status=data.verification_status, warnings=warnings)

def _bound_answer(text: str) -> tuple[str, bool]:
    if len(text) > getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS'):
        return (text[:getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS')], True)
    return (text, False)

async def _read_exact_answer(client: Any, cid: str, rid: str, rcid: str, *, limit: int) -> str | None:
    """Require the original candidate's explicit completion, never SDK text alone."""
    try:
        turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, cid, rid, rcid, limit=limit), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
    except Exception:
        return None
    text = turn.get('text') if isinstance(turn, dict) else None
    if isinstance(turn, dict) and turn.get('completed') is True and isinstance(text, str) and text.strip():
        return text
    return None

def _revalidate_task_output(record: Any, store: Any) -> None:
    try:
        if load_task_result(store, record, include_text=False) is None:
            raise TaskResultUnavailable('Task answer unavailable.')
        if record.operation == 'gemini_run_task':
            load_task_files(store, record)
    except (OSError, UnicodeError) as error:
        raise TaskResultUnavailable('Task artifact could not be revalidated.') from error


async def _finish_saved_task_cleanup(record: Any, store: Any, client: Any, finalize: Any, state: OperationState) -> tuple[CleanupObservation | None, tuple[DomainWarning, ...]]:
    """A saved answer permits cleanup only after checking for persistent schedules."""
    if not operation_account_matches(record):
        return (None, ())
    try:
        if record.operation == 'gemini_run_task':
            schedules = await getattr(sys.modules[__package__], 'refresh_task_schedule_guard')(client, record.upstream_chat_id, store=store)
            if not operation_account_matches(record):
                return (None, ())
        else:
            schedules = []
        _revalidate_task_output(record, store)
        terminal = 'failed' if state == OperationState.FAILED else 'completed'
        if not store.release_task_result_cleanup(record.operation_id, terminal_state=terminal):
            return (None, ())
        if schedules:
            store.update_cleanup(record.operation_id, CleanupState.RETAINED.value)
            return (CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=record.upstream_chat_id), (DomainWarning(code='task_schedule_retained', message='The Task thread is retained because deleting it would also delete its schedules.'),))
        if finalize is None:
            raise RuntimeError('cleanup callback unavailable')
        observation = await finalize(record.upstream_chat_id, retain_chat=record.retain_chat, delete_after_seconds=record.delete_after_seconds, source=record.operation, client=client)
        if not operation_account_matches(record):
            return (None, ())
        store.update_cleanup(record.operation_id, observation.state.value)
        return (observation, ())
    except TaskResultUnavailable:
        raise
    except (OSError, UnicodeError) as error:
        raise TaskResultUnavailable('Task artifact could not be revalidated.') from error
    except Exception:
        if operation_account_matches(record):
            _revalidate_task_output(record, store)
        message = 'Notebook Chat cleanup could not be verified.' if record.operation == 'gemini_notebook_chat' else 'Task cleanup or its schedule protection could not be verified.'
        return (None, (DomainWarning(code='cleanup_unverified', message=message),))
