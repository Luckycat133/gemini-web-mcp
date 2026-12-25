"""Release only owned disposable Task threads after verified schedule deletion."""

from dataclasses import replace
import time
from typing import Any

from ..domain import DomainErrorCode, DomainResult, DomainWarning
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.task_schedule_store import TaskScheduleGuardStore
from gemini_web_core.services.deadlines import await_before_deadline


async def delete_schedule_and_release(service: Any, schedule_id: str, *, max_chars: int,
                                      client_provider: Any, finalize_cleanup: Any,
                                      store: OperationStore | None = None) -> DomainResult[Any]:
    owner = current_account_key()
    try:
        result: DomainResult[Any] = await service.delete_schedule(schedule_id, max_chars=max_chars)
    except Exception:
        if current_account_key() != owner:
            return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, 'The schedule account changed.',
                                        verification_status='account_mismatch')
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, 'Schedule deletion could not be verified.',
                                    verification_status='unverified')
    if not owner:
        owner = current_account_key()
    if not owner or current_account_key() != owner:
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, 'The schedule account changed.',
                                    verification_status='account_mismatch')
    if not result.ok or result.data is None or not result.data.verified:
        return result
    operations = store or OperationStore()
    guards = TaskScheduleGuardStore(operations.path)
    cleanup_deadline = time.monotonic() + 120.0
    try:
        chats = guards.chats_for_schedule(owner, schedule_id)
        guards.forget_verified_absent(owner, schedule_id)
        for cid in chats:
            if time.monotonic() >= cleanup_deadline:
                break
            if guards.protects(cid, owner):
                continue
            for record in operations.disposable_task_records(cid):
                remaining = cleanup_deadline - time.monotonic()
                if remaining <= 0:
                    break
                observation = await await_before_deadline(finalize_cleanup(
                    cid, retain_chat=False, delete_after_seconds=record.delete_after_seconds,
                    source=record.operation, client=client_provider()), timeout=min(30.0, remaining))
                state_value = getattr(observation.state, 'value', observation.state)
                if current_account_key() != owner:
                    return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, 'The schedule account changed.',
                                                verification_status='account_mismatch')
                operations.update_cleanup(record.operation_id, state_value)
    except Exception:
        if current_account_key() != owner:
            return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, 'The schedule account changed.',
                                        verification_status='account_mismatch')
        return replace(result, warnings=(*result.warnings, DomainWarning(code='task_cleanup_unverified',
                       message='The schedule was deleted; cleanup of its owned Task thread is not yet verified.')))
    return result
