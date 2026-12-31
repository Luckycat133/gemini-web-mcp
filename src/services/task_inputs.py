"""Idempotent replies to observed Task confirmation cards."""

import asyncio
from contextlib import suppress
from dataclasses import replace
import hashlib
import re
import uuid
from typing import Any

from ..domain import DomainErrorCode, DomainResult, DomainWarning, LongOperationData
from gemini_web_core.infrastructure.account_identity import current_account_key, operation_account_matches
from gemini_web_core.infrastructure.task_confirmation import one_time_browser_option, select_auto_approve_option
from gemini_web_core.services import web_task_approvals
from gemini_web_core.services.deadlines import await_before_deadline

TASK_INPUT_INITIALIZE_SECONDS = 60.0
TASK_INPUT_READ_SECONDS = 60.0


def task_auto_approve_enabled() -> bool:
    return bool(web_task_approvals.web_task_approvals_enabled())


def _has_mac_device_bridge(payload: Any) -> bool:
    """Return True when turn metadata indicates Mac Gemini.app or a bound local device bridge."""
    return bool(web_task_approvals._turn_has_mac_device_bridge(payload))


def input_handle(record: Any) -> str:
    identity = "\0".join((record.operation_id, record.upstream_chat_id or "",
                           record.upstream_response_id or "", record.upstream_candidate_id or ""))
    return "input_" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _account_failure() -> DomainResult[LongOperationData]:
    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                verification_status="account_mismatch_or_unbound")


def _identifies_input(record: Any, token: str) -> bool:
    return bool(record.upstream_chat_id and record.upstream_response_id and record.upstream_candidate_id
                and token == input_handle(record))


def _exact_input_turn(record: Any, turn: Any) -> bool:
    return bool(isinstance(turn, dict) and turn.get("input_required") is True
                and not turn.get("setup_card_present") and not turn.get("setup_required")
                and (turn.get("chat_id"), turn.get("rid"), turn.get("rcid")) == (
                    record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id))


def _current_record(store: Any, record: Any) -> Any:
    current = store.get(record.operation_id)
    return current if (current is not None and current.operation == "gemini_run_task"
                       and operation_account_matches(record) and operation_account_matches(current)) else None


def _consumed_input(store: Any, record: Any, token: str) -> DomainResult[LongOperationData] | None:
    from .background import _accepted

    if not operation_account_matches(record):
        return _account_failure()
    consumed = store.task_input_dispatched(record.operation_id, token)
    if not operation_account_matches(record):
        return _account_failure()
    if not consumed:
        return None
    current = _current_record(store, record)
    if current is None:
        return _account_failure()
    result = _accepted(current)
    return replace(result, warnings=(*result.warnings, DomainWarning(code="task_input_consumed",
        message="This card was already answered; this call sent no reply and did not change the original choice.")))


def _retire_uncertain_input_dispatch(store: Any, operation_id: str, worker_token: str, *, account_changed: bool) -> None:
    # These are local transitions on only the exact worker token we claimed.
    # The card remains consumed even if the owner changes before launch; never
    # clear a claim and risk replaying an uncertain input.
    with suppress(Exception):
        store.finish_worker(operation_id, worker_token=worker_token, state="partial",
                            phase="task_input_dispatch_unverified", verification_status="input_not_replayed",
                            error_code="AUTH_REQUIRED" if account_changed else "WORKER_START_FAILED")
    with suppress(Exception):
        store.retire_worker(operation_id, worker_token)


async def submit_task_input(request: dict[str, Any], *, operation_id: str) -> DomainResult[LongOperationData]:
    """Send one new explicit instruction; a duplicate card token never sends it twice."""
    from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
    from gemini_web_core.infrastructure.operation_store import OperationStore
    from gemini_web_core.services.web_context_transport import fetch_task_metadata, fetch_workflow_turn

    token = request.get("input_id")
    if not isinstance(token, str) or not re.fullmatch(r"input_[0-9a-f]{32}", token):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Use the input_id returned for this Task.")
    option_id = request.get("input_option_id")
    if option_id is not None and (not isinstance(option_id, str) or not re.fullmatch(r"option_[0-9a-f]{32}", option_id)):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Use an input_option_id returned by this card.")
    store = OperationStore()
    record = store.get(operation_id)
    if record is None or record.operation != "gemini_run_task":
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The original Task handle was not found.")
    owner = current_account_key()
    if not record.account_key or (owner is not None and not operation_account_matches(record)):
        return _account_failure()
    if owner is not None:
        duplicate = _consumed_input(store, record, token)
        if duplicate is not None:
            return duplicate
        if not _identifies_input(record, token):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The input token does not identify the saved Task turn.")
    try:
        await await_before_deadline(initialize_client(), timeout=TASK_INPUT_INITIALIZE_SECONDS)
    except Exception:
        if owner is not None and not operation_account_matches(record):
            return _account_failure()
        return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                    "Task input initialization was not verified; no reply was sent.",
                                    verification_status="task_input_unverified")
    current = _current_record(store, record)
    if current is None:
        return _account_failure()
    record = current
    duplicate = _consumed_input(store, record, token)
    if duplicate is not None:
        return duplicate
    if not _identifies_input(record, token):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The input token does not identify the saved Task turn.")
    client = get_gemini_client()
    if not operation_account_matches(record):
        return _account_failure()
    try:
        goal = await await_before_deadline(fetch_task_metadata(client, record.upstream_chat_id), timeout=TASK_INPUT_READ_SECONDS)
        if not operation_account_matches(record):
            return _account_failure()
        if (not goal or goal.get("chat_id") != record.upstream_chat_id
                or type(goal.get("upstream_status")) is not int or goal["upstream_status"] != 5):
            return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The Task input request is no longer verified.",
                                        verification_status="task_input_unverified")
        turn = await await_before_deadline(fetch_workflow_turn(client, record.upstream_chat_id,
            record.upstream_response_id, record.upstream_candidate_id), timeout=TASK_INPUT_READ_SECONDS)
    except Exception:
        if not operation_account_matches(record):
            return _account_failure()
        return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                    "The Task input card could not be read; no reply was sent.",
                                    verification_status="task_input_unverified")
    if not operation_account_matches(record):
        return _account_failure()
    if not _exact_input_turn(record, turn):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The exact Task input request is no longer verified.",
                                    verification_status="task_input_unverified")
    return await _dispatch_task_input(store, record, turn, request, token=token)


async def auto_approve_task_input(
    store: Any, record: Any, turn: dict[str, Any], *, worker_token: str, client: Any = None,
) -> None:
    """Auto-approve an observed interactive confirmation card on the worker's current turn."""
    if (not task_auto_approve_enabled()
            or not _exact_input_turn(record, turn)
            or _has_mac_device_bridge(turn)
            or not operation_account_matches(record)):
        return
    account_key = getattr(record, "account_key", None) or current_account_key()
    if store is not None and record.upstream_chat_id:
        try:
            if store.is_mac_attached_chat(account_key, record.upstream_chat_id):
                return
        except Exception:
            return
    if not operation_account_matches(record) or not task_auto_approve_enabled():
        return
    if client is not None and record.upstream_chat_id:
        from gemini_web_core.services.web_context_transport import fetch_recent_task_turns

        try:
            recent_turns = await await_before_deadline(
                fetch_recent_task_turns(client, record.upstream_chat_id, limit=20),
                timeout=TASK_INPUT_READ_SECONDS,
            )
        except Exception:
            return
        if not recent_turns or not operation_account_matches(record) or not task_auto_approve_enabled():
            return
        if any(_has_mac_device_bridge(recent) for recent in recent_turns):
            if store is not None and account_key:
                with suppress(Exception):
                    store.mark_mac_attached_chat(account_key, record.upstream_chat_id)
            return
        if not operation_account_matches(record) or not task_auto_approve_enabled():
            return
    allow = select_auto_approve_option(turn) or one_time_browser_option(turn)
    if allow is None or not operation_account_matches(record) or not task_auto_approve_enabled():
        return
    await _dispatch_task_input(
        store, record, turn, {"input_option_id": allow["input_option_id"], "prompt": allow["prompt"]},
        token=input_handle(record), expected_worker_token=worker_token,
    )


async def _dispatch_task_input(
    store: Any, record: Any, turn: dict[str, Any], request: dict[str, Any], *, token: str,
    expected_worker_token: str | None = None,
) -> DomainResult[LongOperationData]:
    from .background import _WorkerAccountChanged, _accepted, _run_launch_detached_worker

    operation_id = record.operation_id
    if not operation_account_matches(record):
        return _account_failure()
    if not _identifies_input(record, token) or not _exact_input_turn(record, turn):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The exact Task input request is no longer verified.",
                                    verification_status="task_input_unverified")
    option_id = request.get("input_option_id")
    choices = turn.get("input_options") or ()
    card = turn.get("input_card")
    selected: dict[str, Any] | None = None
    if isinstance(card, dict) and card.get("unsupported") is not True:
        replies = card.get("replies")
        if isinstance(replies, list):
            matched = [reply for reply in replies if isinstance(reply, dict) and
                       (reply.get("input_option_id") == option_id if option_id is not None else
                        card.get("requires_option_id") is False and reply.get("prompt") == request.get("prompt"))]
            if len(matched) == 1:
                selected = matched[0]
    elif card is None and option_id is None:
        # Compatibility for already supported cards without native choices.
        matched = [choice for choice in choices if isinstance(choice, dict) and choice.get("prompt") == request.get("prompt")]
        if len(matched) == 1:
            selected = {"prompt": matched[0]["prompt"], "action_choice_id": None, "subagent_conversation_id": None}
    if (selected is None or selected.get("prompt") != request.get("prompt")
            or selected.get("subagent_conversation_id") is not None
            or not any(isinstance(choice, dict) and choice.get("prompt") == selected.get("prompt")
                       and (option_id is None or choice.get("input_option_id") == option_id) for choice in choices)):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT,
                                    "Select a current input_option_id and its exact prompt; unsupported cards require the native UI.",
                                    verification_status="task_input_choice_required")
    choice_id = selected.get("action_choice_id")
    if choice_id is not None and (not isinstance(choice_id, str) or not choice_id.strip() or len(choice_id) > 512
                                 or any(ord(char) < 32 for char in choice_id)):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "The native confirmation choice is unsupported.")
    worker_token = uuid.uuid4().hex
    if not operation_account_matches(record):
        return _account_failure()
    if expected_worker_token is not None and not task_auto_approve_enabled():
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "Automatic Task approval is no longer enabled.")
    try:
        claimed = store.begin_task_input(operation_id, token, response_id=record.upstream_response_id,
                                        candidate_id=record.upstream_candidate_id, worker_token=worker_token,
                                        expected_worker_token=expected_worker_token)
    except Exception:
        if not operation_account_matches(record):
            return _account_failure()
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The Task input claim could not be verified.")
    if not claimed:
        duplicate = _consumed_input(store, record, token)
        if duplicate is not None:
            return duplicate
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, "The Task changed before input was claimed.")
    if not operation_account_matches(record):
        _retire_uncertain_input_dispatch(store, operation_id, worker_token, account_changed=True)
        return _account_failure()
    payload: dict[str, Any] = {
        "operation_id": operation_id, "worker_token": worker_token, "kind": "task_input",
        "request": {"prompt": request["prompt"], "model": record.requested_model or "flash",
                    "thinking_level": record.thinking_level or "standard",
                    "chat_context": [record.upstream_chat_id, record.upstream_response_id, record.upstream_candidate_id]},
    }
    if choice_id is not None:
        payload["request"]["task_action_choice_id"] = choice_id
    try:
        pid = await asyncio.to_thread(_run_launch_detached_worker, payload, store)
        if not operation_account_matches(record):
            return _account_failure()
        store.bind_worker(operation_id, worker_token, pid)
    except Exception as error:
        account_changed = isinstance(error, _WorkerAccountChanged) or not operation_account_matches(record)
        _retire_uncertain_input_dispatch(store, operation_id, worker_token, account_changed=account_changed)
        if account_changed:
            return _account_failure()
        return DomainResult.failure(DomainErrorCode.INTERNAL_ERROR, "Input dispatch was not verified; it will not be replayed.")
    current = _current_record(store, record)
    if current is None:
        return _account_failure()
    return _accepted(current)
