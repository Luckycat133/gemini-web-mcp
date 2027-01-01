"""Gemini Task background execution and read-only, identity-bound recovery.

One generation is dispatched per operation through the observed Task transport.
Only opaque CID/RID/candidate identities and numeric status phases are
persisted; prompts, response text, notebook titles and credentials never enter
the store. Recovery and reads never replay generation: they fresh-read exact
Task metadata and answer only for the exact saved turn and candidate.
"""
from __future__ import annotations
import sys
from .support import _LostTaskLease
import asyncio
from contextlib import nullcontext
import inspect
import logging
from typing import Any
from gemini_web_core.constants import is_generation_failure_reply
from ...domain import OperationState, result_from_exception
from gemini_web_core.domain.web_tasks import TASK_STATUS_FAILED, TASK_STATUS_INPUT_REQUIRED
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.model_policy import model_policy_scope
from ..task_inputs import auto_approve_task_input, task_auto_approve_enabled
logger = logging.getLogger(__name__)
TASK_INIT_TIMEOUT_SECONDS = 60.0
TASK_READBACK_TIMEOUT_SECONDS = 60.0
TASK_IN_PROGRESS_CLEANUP_SECONDS = 1800
TASK_ANSWER_MAX_CHARS = 4000
TASK_COMPLETED_STATUS = 3
_TASK_SETUP_OBSERVED_STATUS = 8
_TASK_TERMINAL_STATES = frozenset({OperationState.FAILED, OperationState.TIMED_OUT, OperationState.CANCELLED, OperationState.UNAVAILABLE})
_TASK_CLEANUP_REMOVED = 'task_removed_after_cleanup'

async def execute_task_job(request: dict, *, operation_id: str, store: Any, worker_token: str) -> None:
    """Generate one Task once, checkpoint its identity, then recover read-only.

    The request dict is never persisted. Max one generate_content call is made;
    recovery reads Task metadata only and never generates.
    """
    from gemini_web_core.client_wrapper import get_gemini_client, initialize_client, schedule_remote_chat_cleanup_from_response
    prompt = request.get('prompt', '')
    model = request.get('model', 'flash')
    thinking_level = request.get('thinking_level', 'standard')
    notebook_ids = request.get('notebook_ids') or ()
    raw_context = request.get('chat_context')
    action_choice_id = request.get('task_action_choice_id')
    if action_choice_id is not None and (raw_context is None or not isinstance(action_choice_id, str) or (not action_choice_id.strip()) or (len(action_choice_id) > 512) or any((ord(char) < 32 for char in action_choice_id))):
        getattr(sys.modules[__package__], '_task_input_rejected')(store, operation_id, worker_token)
        return
    previous_turn = (raw_context[1], raw_context[2]) if isinstance(raw_context, list) and len(raw_context) == 3 else None
    if not isinstance(notebook_ids, (list, tuple)):
        getattr(sys.modules[__package__], '_task_input_rejected')(store, operation_id, worker_token)
        return
    notebook_ids = tuple(notebook_ids)
    for notebook_id in notebook_ids:
        if not isinstance(notebook_id, str) or not notebook_id.strip():
            getattr(sys.modules[__package__], '_task_input_rejected')(store, operation_id, worker_token)
            return
    record = store.get(operation_id) if hasattr(store, 'get') else None
    if not store.is_worker_owner(operation_id, worker_token) or (record is not None and (not operation_account_matches(record))):
        return
    if not isinstance(prompt, str) or not prompt.strip():
        getattr(sys.modules[__package__], '_task_input_rejected')(store, operation_id, worker_token)
        return
    notebook_chat = record is not None and record.operation == 'gemini_notebook_chat'
    try:
        await await_before_deadline(initialize_client(), timeout=getattr(sys.modules[__package__], 'TASK_INIT_TIMEOUT_SECONDS'))
    except asyncio.TimeoutError:
        if store.is_worker_owner(operation_id, worker_token) and (record is None or operation_account_matches(record)):
            getattr(sys.modules[__package__], '_task_unknown')(store, operation_id, worker_token, phase='task_initialize_timeout', code='TIMED_OUT')
        return
    except Exception as error:
        if store.is_worker_owner(operation_id, worker_token) and (record is None or operation_account_matches(record)):
            failure = result_from_exception(error, logger=logger, operation='task_initialize')
            error_code = failure.error.code.value if failure.error is not None else 'INTERNAL_ERROR'
            has_upstream = bool(record is not None and (record.upstream_chat_id or record.upstream_operation_id))
            if not has_upstream and error_code in {'AUTH_REQUIRED', 'INVALID_ARGUMENT', 'CAPABILITY_UNAVAILABLE'}:
                verification = 'auth_required_before_dispatch' if error_code == 'AUTH_REQUIRED' else 'not_dispatched'
                if store.finish_worker(
                    operation_id,
                    worker_token=worker_token,
                    state='failed',
                    phase='task_initialize_failed',
                    verification_status=verification,
                    error_code=error_code,
                ):
                    store.release_cleanup(operation_id)
            else:
                getattr(sys.modules[__package__], '_task_unknown')(
                    store, operation_id, worker_token, phase='task_initialize_failed', code=error_code
                )
        return
    client = get_gemini_client()
    if not store.is_worker_owner(operation_id, worker_token) or (record is not None and (not operation_account_matches(record))):
        return
    resolved_notebooks: tuple[tuple[str, str], ...] = ()
    if notebook_ids:
        try:
            resolved_notebooks = await await_before_deadline(getattr(sys.modules[__package__], 'resolve_notebook_context')(client, list(notebook_ids)), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
        except getattr(sys.modules[__package__], 'ModelPolicyError'):
            if store.is_worker_owner(operation_id, worker_token) and (record is None or operation_account_matches(record)):
                store.finish_worker(operation_id, worker_token=worker_token, state='failed', phase='task_notebook_unresolved', verification_status='notebook_not_found', error_code='CAPABILITY_UNAVAILABLE')
            return
    if not store.is_worker_owner(operation_id, worker_token) or (record is not None and (not operation_account_matches(record))):
        return
    observed_cids: set[str] = set()

    def observe(value: Any) -> None:
        identity = getattr(sys.modules[__package__], '_task_response_identity')(value)
        if identity is None:
            return
        cid, _rid, _rcid = identity
        try:
            getattr(sys.modules[__package__], '_checkpoint_task')(store, operation_id, worker_token, value, previous_turn)
        except _LostTaskLease:
            raise
        if cid not in observed_cids:
            observed_cids.add(cid)
            try:
                retain = bool(getattr(record, 'retain_chat', False))
                delete_after = getattr(record, 'delete_after_seconds', None)
                delete_after = int(delete_after) if isinstance(delete_after, (int, float)) else None
                ttl = delete_after if retain else max(getattr(sys.modules[__package__], 'TASK_IN_PROGRESS_CLEANUP_SECONDS'), delete_after or 0)
                schedule_remote_chat_cleanup_from_response(value, retain_chat=retain, delete_after_seconds=ttl, source='task_job:in_progress')
            except Exception:
                pass
    arguments: dict[str, Any] = {'prompt': prompt, 'model': model, 'thinking_level': thinking_level, 'timeout': 0}
    chat_factory = getattr(client, 'create_cleanup_chat', None)
    chat_context = request.get('chat_context')
    if chat_context is not None:
        if not isinstance(chat_context, list) or len(chat_context) != 3 or (not all((isinstance(value, str) and value for value in chat_context))) or (record is None) or (chat_context[0] != record.upstream_chat_id) or notebook_chat:
            getattr(sys.modules[__package__], '_task_input_rejected')(store, operation_id, worker_token)
            return
        chat = client.start_chat(metadata=chat_context)
    else:
        chat = chat_factory() if callable(chat_factory) else None
    if chat is not None:
        arguments['chat'] = chat
    try:
        parameters = inspect.signature(client.generate_content).parameters
        if 'timeout' not in parameters and (not any((parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()))):
            arguments.pop('timeout', None)
    except (TypeError, ValueError):
        pass
    try:
        with nullcontext() if notebook_chat else getattr(sys.modules[__package__], '_optional_scope')(client, 'task_generation_scope', *([chat_context[0]] if chat_context is not None else []), **{'action_choice_id': action_choice_id} if action_choice_id is not None else {}), getattr(sys.modules[__package__], '_optional_scope')(client, 'notebook_scope', resolved_notebooks), model_policy_scope('notebook_chat' if notebook_chat else 'task', allow_fallback=False), observe_cleanup_frames(observe):
            response = await client.generate_content(**arguments)
    except _LostTaskLease:
        return
    except asyncio.CancelledError:
        raise
    except getattr(sys.modules[__package__], 'ModelPolicyError'):
        if store.is_worker_owner(operation_id, worker_token) and operation_account_matches(record):
            store.finish_worker(operation_id, worker_token=worker_token, state='failed', phase='workflow_unavailable', verification_status='capability_unavailable', error_code='CAPABILITY_UNAVAILABLE')
            latest = store.get(operation_id)
            if latest is not None and (not latest.upstream_chat_id):
                store.release_cleanup(operation_id)
        return
    except Exception as exc:
        if chat is not None:
            try:
                getattr(sys.modules[__package__], '_checkpoint_task')(store, operation_id, worker_token, chat, previous_turn)
            except Exception:
                pass
        getattr(sys.modules[__package__], '_task_unknown')(store, operation_id, worker_token, code='TIMED_OUT' if isinstance(exc, asyncio.TimeoutError) else None)
        return
    if not store.is_worker_owner(operation_id, worker_token):
        return
    try:
        getattr(sys.modules[__package__], '_checkpoint_task')(store, operation_id, worker_token, response, previous_turn)
    except _LostTaskLease:
        return
    except Exception as exc:
        getattr(sys.modules[__package__], '_task_unknown')(store, operation_id, worker_token, phase='task_identity_conflict', code='TIMED_OUT' if isinstance(exc, asyncio.TimeoutError) else None)
        return
    record = store.get(operation_id) if hasattr(store, 'get') else None
    if record is None or not store.is_worker_owner(operation_id, worker_token):
        return
    await getattr(sys.modules[__package__], 'recover_task_job')(record, store=store, worker_token=worker_token)

async def recover_task_job(record: Any, *, store: Any, worker_token: str) -> None:
    """Read exact Task state and optionally answer a verified permission card once."""
    if not operation_account_matches(record):
        return
    cid = getattr(record, 'upstream_chat_id', None)
    rid = getattr(record, 'upstream_response_id', None)
    rcid = getattr(record, 'upstream_candidate_id', None)
    if not cid:
        getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_identity_incomplete')
        return
    if not rid:
        previous_turn: tuple[str, str] | None = None
        if getattr(record, 'operation', None) == 'gemini_run_task':
            get_prev = getattr(store, 'latest_task_input_previous_turn', None)
            if callable(get_prev):
                raw_prev = get_prev(record.operation_id)
                if (
                    isinstance(raw_prev, tuple)
                    and len(raw_prev) == 2
                    and isinstance(raw_prev[0], str)
                    and raw_prev[0].strip()
                    and isinstance(raw_prev[1], str)
                    and raw_prev[1].strip()
                ):
                    previous_turn = (raw_prev[0], raw_prev[1])
        if previous_turn is None:
            getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_identity_incomplete')
            return
        prev_rid, prev_rcid = previous_turn
        from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
        try:
            await await_before_deadline(initialize_client(), timeout=getattr(sys.modules[__package__], 'TASK_INIT_TIMEOUT_SECONDS'))
        except asyncio.TimeoutError:
            if operation_account_matches(record):
                getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_initialize_timeout', code='TIMED_OUT')
            return
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        client = get_gemini_client()
        fetch_recent = getattr(sys.modules[__package__], 'fetch_recent_task_turns', None)
        recent_turns: list[Any] = []
        if callable(fetch_recent):
            try:
                recent_turns = await await_before_deadline(fetch_recent(client, cid, limit=20), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
            except Exception:
                recent_turns = []
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        continuation: tuple[str, str | None] | None = None
        if isinstance(recent_turns, list):
            prev_idx: int | None = None
            for idx, item in enumerate(recent_turns):
                if isinstance(item, dict) and item.get('chat_id') == cid and (item.get('rid') or item.get('response_id')) == prev_rid:
                    prev_idx = idx
                    break
            if prev_idx is not None:
                for item in recent_turns[:prev_idx]:
                    if not isinstance(item, dict) or item.get('chat_id') != cid:
                        continue
                    item_rid_raw = item.get('rid') or item.get('response_id')
                    if not isinstance(item_rid_raw, str):
                        continue
                    item_rid = item_rid_raw.strip()
                    if not item_rid or item_rid == prev_rid.strip():
                        continue
                    item_rcid_raw = item.get('rcid') or item.get('candidate_id')
                    if not isinstance(item_rcid_raw, str) or not item_rcid_raw.strip():
                        item_candidates = item.get('candidates')
                        if isinstance(item_candidates, list) and item_candidates:
                            first_cand = item_candidates[0]
                            if isinstance(first_cand, (list, tuple)) and first_cand and isinstance(first_cand[0], str):
                                item_rcid_raw = first_cand[0]
                            elif isinstance(first_cand, str):
                                item_rcid_raw = first_cand
                    item_rcid: str | None = item_rcid_raw.strip() if isinstance(item_rcid_raw, str) else None
                    if not item_rcid or item_rcid == prev_rcid.strip():
                        item_rcid = None
                    continuation = (item_rid, item_rcid)
                    break
        if continuation is None:
            getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_identity_incomplete')
            return
        new_rid, new_rcid = continuation
        if not store.checkpoint_media(record.operation_id, worker_token=worker_token, chat_id=cid, response_id=new_rid, candidate_id=new_rcid):
            return
        record = store.get(record.operation_id) if hasattr(store, 'get') else record
        if record is None or not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        rid = new_rid
        rcid = new_rcid
    else:
        from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
        try:
            await await_before_deadline(initialize_client(), timeout=getattr(sys.modules[__package__], 'TASK_INIT_TIMEOUT_SECONDS'))
        except asyncio.TimeoutError:
            if operation_account_matches(record):
                getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_initialize_timeout', code='TIMED_OUT')
            return
        client = get_gemini_client()
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
    if not rcid:
        try:
            observed_turn = await getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, cid, rid, None)
        except Exception:
            observed_turn = None
        candidate = observed_turn.get('rcid') if isinstance(observed_turn, dict) else None
        if not operation_account_matches(record) or not isinstance(candidate, str) or (not candidate) or (not store.checkpoint_media(record.operation_id, worker_token=worker_token, chat_id=cid, response_id=rid, candidate_id=candidate)):
            getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_identity_incomplete')
            return
        rcid = candidate
    if record.operation == 'gemini_notebook_chat':
        try:
            turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, cid, rid, rcid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
        except Exception:
            turn = None
        if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
            return
        if turn is not None and turn.get('completed') is True:
            if is_generation_failure_reply(turn.get('text')):
                store.finish_worker(record.operation_id, worker_token=worker_token, state='failed', phase='task_failed', verification_status='notebook_reply_rejected', error_code='UPSTREAM_REJECTED')
                return
            store.finish_worker(record.operation_id, worker_token=worker_token, state='completed', phase='notebook_reply_completed', verification_status='exact_reply_completed')
        else:
            getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='notebook_reply_unverified')
        return
    read_timed_out = False
    metadata: Any = None
    try:
        metadata = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_task_metadata')(client, cid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
    except asyncio.TimeoutError:
        read_timed_out = True
    except Exception:
        metadata = None
    if not store.is_worker_owner(record.operation_id, worker_token) or not operation_account_matches(record):
        return
    status: int | None = None
    if isinstance(metadata, dict):
        raw_status = metadata.get('upstream_status')
        if type(raw_status) is int:
            status = raw_status
        raw_chat_id = metadata.get('chat_id')
        if raw_chat_id != cid:
            metadata = None
            status = None
    if status == TASK_COMPLETED_STATUS:
        if store.is_worker_owner(record.operation_id, worker_token):
            store.finish_worker(record.operation_id, worker_token=worker_token, state='completed', phase='task_completed', verification_status='task_completed_verified')
    elif status == TASK_STATUS_FAILED:
        store.finish_worker(record.operation_id, worker_token=worker_token, state='failed', phase='task_failed', verification_status='task_failed_verified', error_code='UPSTREAM_REJECTED')
    elif status == TASK_STATUS_INPUT_REQUIRED:
        try:
            turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, cid, rid, rcid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
        except Exception:
            turn = None
        if not operation_account_matches(record) or not store.is_worker_owner(record.operation_id, worker_token):
            return
        if task_auto_approve_enabled() and isinstance(turn, dict):
            current = store.get(record.operation_id)
            if current is not None:
                await auto_approve_task_input(store, current, turn, worker_token=worker_token, client=client)
        if store.is_worker_owner(record.operation_id, worker_token):
            getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_input_required')
    elif status == _TASK_SETUP_OBSERVED_STATUS:
        try:
            turn = await await_before_deadline(getattr(sys.modules[__package__], 'fetch_workflow_turn')(client, cid, rid, rcid), timeout=getattr(sys.modules[__package__], 'TASK_READBACK_TIMEOUT_SECONDS'))
        except Exception:
            turn = None
        if not operation_account_matches(record) or not store.is_worker_owner(record.operation_id, worker_token):
            return
        setup = getattr(sys.modules[__package__], '_setup_app_name')(turn, cid, rid, rcid)
        getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_setup_required' if setup is not None else 'task_outcome_unverified')
    else:
        getattr(sys.modules[__package__], '_task_unknown')(store, record.operation_id, worker_token, phase='task_outcome_unverified', code='TIMED_OUT' if read_timed_out else None)
