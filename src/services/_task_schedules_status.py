"""Status-change and delete operations for TaskScheduleService."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    result_from_exception,
)
from ..domain.task_schedules import (
    DEFAULT_SCHEDULE_GET_CHARS,
    DEFAULT_SCHEDULE_LIST_LIMIT,
    KIND_REMY_TASK,
    MAX_SCHEDULE_GET_CHARS,
    MAX_SCHEDULE_ID_LENGTH,
    MAX_SCHEDULE_LIST_LIMIT,
    MAX_SCHEDULE_LIST_OFFSET,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
    STATUS_ABSENT,
    STATUS_INVALID_REQUEST,
    STATUS_NO_OP,
    STATUS_READ_ERROR,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TASK_SCHEDULE_STATUS_ACTIVE,
    TaskSchedule,
    TaskScheduleGetData,
    TaskScheduleMutationData,
    TaskSchedulePage,
    TaskScheduleSummary,
    TaskScheduleTransportError,
    build_update_spec,
    truncate_text,
    validate_create_spec,
)
from ..infrastructure.account_identity import current_account_key
from .deadlines import await_before_deadline

_logger = logging.getLogger(__name__)

# Bounded deadline for the client initializer await; tests may monkeypatch
# this to a small value to keep timeout-path tests fast.
CLIENT_INITIALIZER_DEADLINE = 30.0


from ._task_schedules_helpers import _is_exact_status

_PATCH_KEYS = frozenset({
    "title", "instructions", "timezone", "frequency",
    "time", "weekdays", "days_of_month", "month", "day", "minute", "at",
    "starts_at", "ends_at", "window",
})


class _TaskScheduleStatusMixin:
    async def set_status(
        self, schedule_id: str, status: int, max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="set_status", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if not _is_exact_status(status):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "set_status only accepts status 1 (active) or 2 (paused).",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="set_status", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="set_status", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "set_status"},
            )

        data = TaskScheduleMutationData(
            action="set_status",
            schedule_id=schedule_id,
            changed=False,
            accepted=None,
        )

        original_owner = self._account_identity()
        client: Any = None
        try:
            await await_before_deadline(
                self._dependencies.client_initializer(), timeout=CLIENT_INITIALIZER_DEADLINE
            )
            client = self._dependencies.client_provider()
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="task_schedules.initialize_client"
            )

        owner = self._account_identity()
        if owner is None:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a schedule status can be changed.",
                STATUS_ACCOUNT_REQUIRED,
                max_chars=max_chars,
            )
        if original_owner is not None and original_owner != owner:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no status was changed.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Fresh exact-ID kind-1 get before any mutation.
        try:
            before = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} could not be read before status change; no status change was sent.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the schedule; no status change was sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        if before is None:
            return self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not visible to this account; no status change was sent.",
                STATUS_ABSENT,
                max_chars=max_chars,
            )
        if before.schedule_id != schedule_id:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read schedule identifies a different schedule; no status change was sent.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Only kind 1 (Remy Task) is managed here.
        if type(before.kind) is not int or before.kind != KIND_REMY_TASK:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not a Remy Task schedule (kind={before.kind!r}); status change refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Completed schedules only allow delete; no status change.
        if before.status == 3:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is completed; only delete is allowed.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # editable=False or unknown triggers reject status change; delete still allowed.
        if not before.editable:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not editable; status change refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Same verified status => no-op zero mutation.
        if before.status == status:
            return DomainResult.success(
                self._output_boundary(
                    replace(data, verified=True, before=before, after=before), max_chars
                ),
                verification_status=STATUS_NO_OP,
                details={"service": "task_schedules", "operation": "set_status", "schedule_id": schedule_id},
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the status change; it was not sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Dispatch the status change at most once via update_schedule.
        data, updated, possibly_sent = await self._dispatch_mutation(
            data,
            lambda: self._dependencies.update_schedule(
                client, schedule_id, {"status": status}, expected_before=before
            ),
        )

        # Known not sent: no read-back, changed=False.
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The status change was not dispatched; no change was made.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(
                    replace(data, before=before), max_chars
                ),
                details={"service": "task_schedules", "operation": "set_status"},
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the status change; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Independent read-back for the exact ID.
        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-status-change read-back for {schedule_id} failed; the change is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(
                    replace(data, verified=False, before=before), max_chars
                ),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the status change; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        verified, status_code = self._verify_status(status, before, read_back)
        if not verified:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The post-status-change read-back did not match the requested status.",
                verification_status=status_code,
                data=self._output_boundary(
                    replace(
                        data,
                        verified=False,
                        after=read_back,
                        before=before,
                    ),
                    max_chars,
                ),
                details={"service": "task_schedules", "operation": "set_status"},
            )

        final_data = replace(
            data,
            changed=True,
            verified=True,
            after=read_back,
            before=before,
        )
        # An explicit read-back proving the change establishes acceptance.
        if final_data.accepted is None:
            final_data = replace(final_data, accepted=True)

        return DomainResult.success(
            self._output_boundary(final_data, max_chars),
            verification_status=STATUS_VERIFIED,
            details={"service": "task_schedules", "operation": "set_status"},
        )

    async def delete_schedule(
        self, schedule_id: str, max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="delete", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "delete_schedule"},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="delete", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "delete_schedule"},
            )

        data = TaskScheduleMutationData(
            action="delete",
            schedule_id=schedule_id,
            changed=False,
            accepted=None,
        )

        original_owner = self._account_identity()
        client: Any = None
        try:
            await await_before_deadline(
                self._dependencies.client_initializer(), timeout=CLIENT_INITIALIZER_DEADLINE
            )
            client = self._dependencies.client_provider()
        except Exception:
            return self._mutation_failure(
                data,
                DomainErrorCode.INTERNAL_ERROR,
                "The client could not be initialized; no deletion was sent.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            )

        owner = self._account_identity()
        if owner is None:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a schedule can be deleted.",
                STATUS_ACCOUNT_REQUIRED,
                max_chars=max_chars,
            )
        if original_owner is not None and original_owner != owner:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no deletion was sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Fresh exact-ID kind-1 get before deletion (delete still allowed for
        # completed, editable=False, and unknown-trigger schedules).
        try:
            before = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} could not be read before deletion; no deletion was sent.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the schedule; no deletion was sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        if before is None:
            # Authoritative absence: verified no-op, nothing sent.
            return DomainResult.success(
                replace(data, changed=False, verified=True),
                verification_status=STATUS_NO_OP,
                details={"service": "task_schedules", "operation": "delete_schedule", "schedule_id": schedule_id},
            )
        if before.schedule_id != schedule_id:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read schedule identifies a different schedule; no deletion was sent.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )
        if type(before.kind) is not int or before.kind != KIND_REMY_TASK:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not a Remy Task schedule (kind={before.kind!r}); delete refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the deletion; the deletion was not sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Send the deletion at most once. A lost response is still a sent
        # deletion; read-back below decides the outcome, with no replay.
        data, _result, possibly_sent = await self._dispatch_mutation(
            data, lambda: self._dependencies.delete_schedule(client, schedule_id)
        )

        # Known not sent: no read-back, changed=False.
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The deletion was not dispatched; no change was made.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(
                    replace(data, before=before), max_chars
                ),
                details={"service": "task_schedules", "operation": "delete_schedule"},
            )

        # Fence before trusting the read-back.
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the deletion; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Delete verification requires a fresh complete list and exact-ID
        # absence: a missing Get alone is insufficient. Check ALL items with
        # the same ID, regardless of kind (a wrong-kind same-ID is still
        # present).
        try:
            page = await self._dependencies.list_schedules(client)
        except Exception:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-deletion list read-back for {schedule_id} failed; the deletion is unverified.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the deletion; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        still_present = any(
            item.schedule_id == schedule_id
            for item in page.items
        )

        if not still_present:
            # Absence proven by an independent fresh complete list.
            return DomainResult.success(
                self._output_boundary(
                    replace(
                        data,
                        changed=True,
                        accepted=True,
                        verified=True,
                    ),
                    max_chars,
                ),
                verification_status=STATUS_VERIFIED,
                details={"service": "task_schedules", "operation": "delete_schedule", "schedule_id": schedule_id},
            )

        # The schedule is still present: sent but unverified, no automatic replay.
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED,
            f"The post-deletion list still shows schedule {schedule_id}; the deletion is unverified.",
            verification_status=STATUS_UNVERIFIED,
            data=self._output_boundary(
                replace(data, verified=False, before=before), max_chars
            ),
            details={"service": "task_schedules", "operation": "delete_schedule", "schedule_id": schedule_id},
        )

__all__ = ['_TaskScheduleStatusMixin']
