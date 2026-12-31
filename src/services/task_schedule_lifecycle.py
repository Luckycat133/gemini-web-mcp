"""Release only owned disposable Task threads after verified schedule deletion."""

from dataclasses import replace
from typing import Any

from ..domain import DomainErrorCode, DomainResult, DomainWarning
from gemini_web_core.infrastructure.account_identity import current_account_key, operation_account_matches
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.task_schedule_store import TaskScheduleGuardStore
from gemini_web_core.services.deadlines import await_before_deadline


def _account_failure() -> DomainResult[Any]:
    return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, 'The schedule account changed.',
                                verification_status='account_mismatch')


async def delete_schedule_and_release(service: Any, schedule_id: str, *, max_chars: int,
                                      client_provider: Any, finalize_cleanup: Any,
                                      store: OperationStore | None = None) -> DomainResult[Any]:
    owner = current_account_key()
    try:
        result: DomainResult[Any] = await service.delete_schedule(schedule_id, max_chars=max_chars)
    except Exception:
        if current_account_key() != owner:
            return _account_failure()
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, 'Schedule deletion could not be verified.',
                                    verification_status='unverified')
    if not owner:
        owner = current_account_key()
    if current_account_key() != owner:
        return _account_failure()
    if not result.ok:
        return result
    if not owner:
        return _account_failure()
    if (result.data is None or getattr(result.data, 'verified', None) is not True
            or getattr(result.data, 'action', None) != 'delete'
            or getattr(result.data, 'schedule_id', None) != schedule_id):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED, 'The exact schedule deletion was not verified.',
                                    verification_status='schedule_identity_unverified')
    operations = store or OperationStore()
    guards = TaskScheduleGuardStore(operations.path)
    try:
        if current_account_key() != owner:
            return _account_failure()
        chats = guards.chats_for_schedule(owner, schedule_id)
        if current_account_key() != owner:
            return _account_failure()
        guards.forget_verified_absent(owner, schedule_id)
        if current_account_key() != owner:
            return _account_failure()
        for cid in chats:
            if current_account_key() != owner:
                return _account_failure()
            if guards.protects(cid, owner):
                continue
            if current_account_key() != owner:
                return _account_failure()
            records = operations.disposable_task_records(cid)
            if current_account_key() != owner:
                return _account_failure()
            for record in records:
                if current_account_key() != owner or not operation_account_matches(record):
                    return _account_failure()
                if record.upstream_chat_id != cid:
                    raise ValueError('The owned Task identity changed.')
                client = client_provider()
                if current_account_key() != owner or not operation_account_matches(record):
                    return _account_failure()
                observation = await await_before_deadline(finalize_cleanup(
                    cid, retain_chat=False, delete_after_seconds=record.delete_after_seconds,
                    source=record.operation, client=client, expected_account=owner), timeout=30)
                if current_account_key() != owner:
                    return _account_failure()
                if observation.upstream_chat_id not in (None, cid):
                    raise ValueError('The cleanup observation belongs to another Task.')
                operations.update_cleanup(record.operation_id, observation.state.value)
                if current_account_key() != owner:
                    return _account_failure()
    except Exception:
        if current_account_key() != owner:
            return _account_failure()
        return replace(result, warnings=(*result.warnings, DomainWarning(code='task_cleanup_unverified',
                       message='The schedule was deleted; cleanup of its owned Task thread is not yet verified.')))
    if current_account_key() != owner:
        return _account_failure()
    return result
