"""Gemini Task background execution and read-only, identity-bound recovery.

One generation is dispatched per operation through the observed Task transport.
Only opaque CID/RID/candidate identities and numeric status phases are
persisted; prompts, response text, notebook titles and credentials never enter
the store. Recovery and reads never replay generation: they fresh-read exact
Task metadata and answer only for the exact saved turn and candidate.
"""
from __future__ import annotations
import sys
import asyncio
import logging
from pathlib import Path
from typing import Any, cast
from gemini_web_core.constants import is_generation_failure_reply
from ...domain import CleanupObservation, CleanupState, DomainErrorCode, DomainResult, DomainWarning, OperationState, result_from_exception
from gemini_web_core.domain.operations import OperationReadData
from gemini_web_core.domain.web_tasks import TASK_STATUS_FAILED, TASK_STATUS_INPUT_REQUIRED
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS
from gemini_web_core.services.deadlines import await_before_deadline
from ..task_result_storage import TaskResultUnavailable, load_task_files, load_task_result
from ..task_inputs import input_handle as _input_id
logger = logging.getLogger(__name__)
TASK_INIT_TIMEOUT_SECONDS = 60.0
TASK_READBACK_TIMEOUT_SECONDS = 60.0
TASK_IN_PROGRESS_CLEANUP_SECONDS = 1800
TASK_ANSWER_MAX_CHARS = 4000
TASK_COMPLETED_STATUS = 3
_TASK_SETUP_OBSERVED_STATUS = 8
_TASK_TERMINAL_STATES = frozenset({OperationState.FAILED, OperationState.TIMED_OUT, OperationState.CANCELLED, OperationState.UNAVAILABLE})
_TASK_CLEANUP_REMOVED = 'task_removed_after_cleanup'

async def read_task_operation(record: Any, *, store: Any, client_provider: Any, client_initializer: Any, finalize_chat_cleanup: Any, include_answer: bool) -> DomainResult[OperationReadData]:
    """Read one saved Task operation without replaying generation or reading text.

    include_answer=False never reads conversation text or deletes anything.
    include_answer=True may read bounded history for the exact saved CID/RID/
    candidate and a completed status3 Task only, then releases cleanup on a
    verified exact answer.
    """
    notebook_chat = getattr(record, 'operation', '') == 'gemini_notebook_chat'
    execution_mode = 'chat' if notebook_chat else 'task'
    workflow = 'Notebook Chat' if notebook_chat else 'Task'
    operation_id = getattr(record, 'operation_id', '') or ''
    if not isinstance(operation_id, str) or not operation_id.strip():
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, 'operation_id must not be blank.', verification_status='input_rejected')
    if not operation_account_matches(record):
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
    now = store.clock()
    created_at = getattr(record, 'created_at', now) or now
    expired = now - created_at >= RETENTION_SECONDS
    expired_protected = expired and bool(getattr(record, 'cleanup_protected', False)) and bool(getattr(record, 'upstream_chat_id', None))
    if expired and (not expired_protected):
        store.delete_expired(operation_id)
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, 'The operation handle has expired.', verification_status='operation_expired')
    upstream_chat_id = getattr(record, 'upstream_chat_id', None)
    try:
        saved_state = OperationState(getattr(record, 'state', OperationState.PARTIAL.value))
    except ValueError:
        saved_state = OperationState.PARTIAL
    heartbeat = getattr(record, 'heartbeat_at', None)
    worker_active = bool(getattr(record, 'worker_token', None) and heartbeat is not None and (now - heartbeat < 60))
    if not upstream_chat_id:
        state = saved_state if worker_active or saved_state in _TASK_TERMINAL_STATES else OperationState.PARTIAL
        data = OperationReadData(operation_id=operation_id, operation=getattr(record, 'operation', ''), state=state, continuation_possible=worker_active, report_available=False, verification_status='task_dispatched' if worker_active else 'task_identity_incomplete', worker_active=worker_active, error_code=getattr(record, 'error_code', None), execution_mode=execution_mode)
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_read_result')(data))
    saved_cleanup_state = getattr(record, 'cleanup_state', None) or 'not_scheduled'
    try:
        saved_artifact = load_task_result(store, record, include_text=include_answer)
    except (TaskResultUnavailable, OSError, UnicodeError):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, f'The saved {workflow} result was removed or changed.', verification_status='task_artifact_verification_failed')
    # Publishing a report (and its file manifest) and recording the observed
    # terminal outcome are separate transactions. If the reader was interrupted
    # between them, recovering the local bytes alone cannot distinguish a
    # completed Task from a failed one. Re-observe the exact terminal reply
    # before taking the cache-only path or releasing cleanup.
    terminal_checkpoint_saved = (
        getattr(record, 'verification_status', None) == 'task_artifact_verified'
        or not getattr(record, 'cleanup_protected', False)
    )
    if saved_artifact is not None and terminal_checkpoint_saved and (notebook_chat or store.task_files_committed(operation_id)):
        artifact, preview = saved_artifact
        try:
            file_artifacts = () if notebook_chat else load_task_files(store, record)
        except (TaskResultUnavailable, OSError, UnicodeError):
            return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_partial_saved_answer')(record, saved_artifact, reason='task_artifact_verification_failed'))
        cached_state = OperationState.FAILED if saved_state == OperationState.FAILED else OperationState.COMPLETED
        cached_warnings: tuple[DomainWarning, ...] = ()
        cleanup = CleanupObservation(state=CleanupState(saved_cleanup_state), upstream_chat_id=upstream_chat_id) if saved_cleanup_state in {state.value for state in CleanupState} else None
        if include_answer and getattr(record, 'cleanup_protected', False):
            try:
                await await_before_deadline(client_initializer(), timeout=getattr(sys.modules[__package__], 'TASK_INIT_TIMEOUT_SECONDS'))
                if not operation_account_matches(record):
                    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
                cleanup, cached_warnings = await getattr(sys.modules[__package__], '_finish_saved_task_cleanup')(record, store, client_provider(), finalize_chat_cleanup, cached_state)
            except TaskResultUnavailable:
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_unverified_task_output')(record, store))
            except Exception:
                if not operation_account_matches(record):
                    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
                try:
                    getattr(sys.modules[__package__], '_revalidate_task_output')(record, store)
                except TaskResultUnavailable:
                    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_unverified_task_output')(record, store))
                cached_warnings = (DomainWarning(code='cleanup_unverified', message=f'{workflow} cleanup is still protected.'),)
            if not operation_account_matches(record):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
        data = OperationReadData(operation_id=operation_id, operation=record.operation, state=cached_state, continuation_possible=False, report_available=False, verification_status='task_artifact_verified', task_response=preview[:getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS')] if preview is not None and (not notebook_chat) else None, answer=preview[:getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS')] if preview is not None and notebook_chat else None, execution_mode=execution_mode, upstream_chat_id=upstream_chat_id, upstream_status=None if notebook_chat else TASK_STATUS_FAILED if cached_state == OperationState.FAILED else TASK_COMPLETED_STATUS, cleanup=cleanup, error_code=record.error_code, artifacts=(artifact, *file_artifacts), artifact_state=artifact.state, worker_active=worker_active)
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_read_result')(data, warnings=cached_warnings))
    if saved_artifact is not None and (not notebook_chat) and (saved_cleanup_state in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}):
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_partial_saved_answer')(record, saved_artifact, reason='task_file_manifest_unavailable'))
    if saved_cleanup_state in {CleanupState.COMPLETED.value, CleanupState.ALREADY_COMPLETED.value}:
        if include_answer:
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, f'The remote {workflow} was deleted before its answer was saved.', verification_status=_TASK_CLEANUP_REMOVED)
        if saved_state != OperationState.COMPLETED:
            remote_chat = 'Notebook Chat' if notebook_chat else 'Task chat'
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, f'The remote {remote_chat} was deleted and cannot be read again.', verification_status=_TASK_CLEANUP_REMOVED)
        cleanup = CleanupObservation(state=CleanupState(saved_cleanup_state), upstream_chat_id=upstream_chat_id)
        data = OperationReadData(operation_id=operation_id, operation=getattr(record, 'operation', ''), state=OperationState.COMPLETED, continuation_possible=False, report_available=False, verification_status=_TASK_CLEANUP_REMOVED, task_response=None, upstream_chat_id=upstream_chat_id, upstream_status=None, cleanup=cleanup, error_code=getattr(record, 'error_code', None), execution_mode=execution_mode)
        return DomainResult.success(data, operation_state=OperationState.COMPLETED, verification_status=_TASK_CLEANUP_REMOVED)
    try:
        await await_before_deadline(client_initializer(), timeout=getattr(sys.modules[__package__], 'TASK_INIT_TIMEOUT_SECONDS'))
        client = client_provider()
    except Exception as error:
        return result_from_exception(error, logger=logger, operation='task_operation_read')
    if not operation_account_matches(record):
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
    upstream_status: int | None = None
    metadata = None
    if not notebook_chat:
        try:
            metadata = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_task_metadata')(client, upstream_chat_id), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
        except asyncio.TimeoutError:
            metadata = None
        except Exception:
            logger.exception('Task metadata read failed')
    if not operation_account_matches(record):
        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
    if isinstance(metadata, dict):
        if metadata.get('chat_id') != upstream_chat_id:
            metadata = None
    if isinstance(metadata, dict):
        raw_status = metadata.get('upstream_status')
        if type(raw_status) is int:
            upstream_status = raw_status
    if notebook_chat:
        state = saved_state if saved_state in _TASK_TERMINAL_STATES or saved_state == OperationState.COMPLETED else OperationState.PARTIAL
        if state == OperationState.COMPLETED:
            verification_status = 'exact_reply_completed'
        elif state == OperationState.FAILED and getattr(record, 'verification_status', None) == 'notebook_reply_rejected':
            verification_status = 'notebook_reply_rejected'
        else:
            verification_status = 'notebook_reply_unverified'
    elif upstream_status == TASK_COMPLETED_STATUS:
        state = OperationState.COMPLETED
        verification_status = 'task_completed_verified'
    elif upstream_status == TASK_STATUS_FAILED:
        state = OperationState.FAILED
        verification_status = 'task_failed_verified'
    elif upstream_status == TASK_STATUS_INPUT_REQUIRED:
        state = OperationState.PARTIAL
        verification_status = 'task_input_required'
    elif upstream_status is not None:
        state = saved_state if saved_state in _TASK_TERMINAL_STATES else OperationState.PARTIAL
        verification_status = 'task_status_not_completed'
    else:
        state = saved_state if saved_state in _TASK_TERMINAL_STATES else OperationState.PARTIAL
        verification_status = 'task_readback_unverified' if upstream_chat_id else 'task_identity_incomplete'
    warnings: list[DomainWarning] = []
    answer: str | None = None
    input_required = not notebook_chat and upstream_status == TASK_STATUS_INPUT_REQUIRED
    rid = getattr(record, 'upstream_response_id', None)
    rcid = getattr(record, 'upstream_candidate_id', None)
    awaiting_continuation = False
    if not notebook_chat:
        awaiting_continuation = store.task_input_dispatched(operation_id, _input_id(record)) if rid and rcid else store.has_task_input(operation_id)
    if input_required and awaiting_continuation:
        input_required = False
        verification_status = 'task_awaiting_continuation'
    input_prompt: str | None = None
    input_options: tuple[dict[str, str], ...] = ()
    needs_attention = upstream_status == _TASK_SETUP_OBSERVED_STATUS and getattr(record, 'phase', None) == 'task_setup_required'
    setup_required = False
    setup_app_name: str | None = None
    if needs_attention:
        verification_status = 'task_setup_previously_observed'
    read_limit = 0
    if include_answer and (not awaiting_continuation or upstream_status == _TASK_SETUP_OBSERVED_STATUS):
        if not notebook_chat and upstream_status == _TASK_SETUP_OBSERVED_STATUS:
            setup_required = False
            needs_attention = False
            verification_status = 'task_status_not_completed'
            if rid and rcid:
                try:
                    turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, upstream_chat_id, rid, rcid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
                except Exception:
                    turn = None
                if not operation_account_matches(record):
                    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
                setup_app_name = getattr(sys.modules[__package__], '_setup_app_name')(turn, upstream_chat_id, rid, rcid)
                setup_required = setup_app_name is not None
                needs_attention = setup_required
                if setup_required:
                    verification_status = 'task_setup_required'
        elif not notebook_chat and upstream_status == TASK_STATUS_INPUT_REQUIRED and (not awaiting_continuation) and rid and rcid:
            try:
                turn = await getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, upstream_chat_id, rid, rcid)
            except Exception:
                turn = None
            if not operation_account_matches(record):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
            if isinstance(turn, dict) and turn.get('input_required') is True:
                input_required = True
                raw_prompt = turn.get('input_prompt')
                input_prompt = raw_prompt[:1000] if isinstance(raw_prompt, str) else None
                input_options = tuple(({key: option[key] for key in ('label', 'prompt', 'input_option_id', 'choice_label') if isinstance(option.get(key), str)} for option in turn.get('input_options') or () if isinstance(option, dict)))
                verification_status = 'task_input_required'
        elif notebook_chat and isinstance(rid, str) and rid and isinstance(rcid, str) and rcid:
            read_limit = 100
            try:
                turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, upstream_chat_id, rid, rcid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
            except Exception:
                turn = None
            if not operation_account_matches(record):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
            if isinstance(turn, dict) and turn.get('completed') is True and isinstance(turn.get('text'), str) and turn['text'].strip():
                answer = turn['text']
                state = OperationState.FAILED if is_generation_failure_reply(answer) else OperationState.COMPLETED
                verification_status = 'notebook_reply_rejected' if state == OperationState.FAILED else 'exact_reply_completed'
            else:
                verification_status = 'notebook_reply_unverified'
        elif upstream_status in {TASK_COMPLETED_STATUS, TASK_STATUS_FAILED} and upstream_chat_id and isinstance(rid, str) and rid and isinstance(rcid, str) and rcid:
            read_limit = 10
            answer = await getattr(sys.modules[__package__], '_read_exact_answer')(client, upstream_chat_id, rid, rcid, limit=10)
            if not operation_account_matches(record):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
            if answer is None:
                read_limit = 100
                answer = await getattr(sys.modules[__package__], '_read_exact_answer')(client, upstream_chat_id, rid, rcid, limit=100)
                if not operation_account_matches(record):
                    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
            if answer is None:
                verification_status = 'task_answer_not_observed'
                warnings.append(DomainWarning(code='task_answer_not_in_read_window', message='No ready answer was found in the bounded recent-history window.'))
        elif upstream_status is not None and (not awaiting_continuation):
            verification_status = 'task_status_not_completed'
        elif not (isinstance(rid, str) and rid and isinstance(rcid, str) and rcid):
            verification_status = 'task_identity_incomplete'
    if needs_attention:
        input_required = False
        input_prompt = None
        input_options = ()
        warnings.append(DomainWarning(code='task_setup_requires_native_ui', message='Connect or decline the app in the original Gemini Task. A text reply cannot complete app setup or OAuth.'))
    finalized: CleanupObservation | None = None
    answer_artifact = None
    file_artifacts = ()
    if answer is not None:
        try:
            answer_artifact = getattr(sys.modules[__package__], 'save_task_result')(store, record, answer)
            if not notebook_chat:
                if not isinstance(rid, str) or not rid or (not isinstance(rcid, str)) or (not rcid):
                    raise ValueError('Task result identity unavailable')
                if not answer_artifact.local_path:
                    raise ValueError('Task answer location unavailable')
                if store.task_files_committed(operation_id):
                    # A previous reader may have committed the complete file
                    # set just before its terminal-state checkpoint was lost.
                    file_artifacts = load_task_files(store, record)
                else:
                    cards = await getattr(sys.modules[__package__], 'fetch_task_file_cards')(client, upstream_chat_id, rid, rcid)
                    if not operation_account_matches(record):
                        return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
                    downloaded = []
                    for card in cards:
                        downloaded.append(await getattr(sys.modules[__package__], 'save_task_file')(client.client, card, output_dir=Path(answer_artifact.local_path).parent, chat_id=upstream_chat_id, rid=rid, rcid=rcid, account_matches=lambda: operation_account_matches(record)))
                        if not operation_account_matches(record):
                            return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
                    file_artifacts = tuple(downloaded)
                    store.commit_task_files(operation_id, response_id=rid, candidate_id=rcid, artifacts=file_artifacts)
            if not store.checkpoint_task_result_state(operation_id, terminal_state='failed' if state == OperationState.FAILED else 'completed'):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
        except Exception:
            if not operation_account_matches(record):
                return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
            answer = None
            answer_artifact = None
            file_artifacts = ()
            state = OperationState.PARTIAL
            verification_status = 'task_files_unverified'
            message = 'The Notebook Chat answer could not be verified; its thread remains protected.' if notebook_chat else 'The Task result files could not be verified; its thread remains protected.'
            warnings.append(DomainWarning(code='task_files_unverified', message=message))
    if answer is not None:
        answer, truncated = getattr(sys.modules[__package__], '_bound_answer')(answer)
        if truncated:
            warnings.append(DomainWarning(code='task_answer_truncated', message=f"The preview is limited to {getattr(sys.modules[__package__], 'TASK_ANSWER_MAX_CHARS')} characters; the complete answer is in its artifact."))
        verification_status = 'task_answer_observed'
        if not operation_account_matches(record):
            return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
        try:
            finalized, cleanup_warnings = await getattr(sys.modules[__package__], '_finish_saved_task_cleanup')(record, store, client, finalize_chat_cleanup, state)
        except TaskResultUnavailable:
            return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_unverified_task_output')(record, store))
        warnings.extend(cleanup_warnings)
        if not operation_account_matches(record):
            return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_account_mismatch')())
    cleanup_observation: CleanupObservation | None = None
    if finalized is not None:
        cleanup_observation = finalized
    else:
        cleanup_state_value = saved_cleanup_state if saved_cleanup_state in {state.value for state in CleanupState} else 'not_scheduled'
        if cleanup_state_value != 'not_scheduled' and upstream_chat_id:
            try:
                cleanup_observation = CleanupObservation(state=CleanupState(cleanup_state_value), upstream_chat_id=upstream_chat_id)
            except ValueError:
                cleanup_observation = None
    continuation_possible = state not in _TASK_TERMINAL_STATES and (not needs_attention) and (not (finalized is not None and finalized.state in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED}))
    data = OperationReadData(operation_id=operation_id, operation=getattr(record, 'operation', ''), state=state, continuation_possible=continuation_possible, report_available=False, verification_status=verification_status, task_response=None if notebook_chat else answer, answer=answer if notebook_chat else None, execution_mode=execution_mode, input_required=input_required, input_prompt=input_prompt, input_url=f"https://gemini.google.com/app/{upstream_chat_id.removeprefix('c_')}" if input_required else None, input_id=_input_id(record) if input_required and input_options else None, input_options=input_options, needs_attention=needs_attention, setup_required=setup_required, setup_kind='app_connection' if needs_attention else None, setup_app_name=setup_app_name, setup_url=getattr(sys.modules[__package__], '_native_task_url')(upstream_chat_id) if needs_attention else None, upstream_chat_id=upstream_chat_id, upstream_status=upstream_status, cleanup=cleanup_observation, worker_active=worker_active, error_code='UPSTREAM_REJECTED' if state == OperationState.FAILED else getattr(record, 'error_code', None), read_window_limit=read_limit, artifacts=(answer_artifact, *file_artifacts) if answer_artifact is not None else (), artifact_state=answer_artifact.state if answer_artifact is not None else None)
    return cast(DomainResult[OperationReadData], getattr(sys.modules[__package__], '_task_read_result')(data, warnings=tuple(warnings)))
