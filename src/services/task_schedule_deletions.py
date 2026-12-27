"""Deletion and status-mutation operations for TaskScheduleService."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from gemini_web_core.services.deadlines import await_before_deadline

from ..domain import DomainErrorCode, DomainResult, result_from_exception
from ..domain.task_schedules import (
    DEFAULT_SCHEDULE_GET_CHARS,
    KIND_REMY_TASK,
    MAX_SCHEDULE_GET_CHARS,
    STATUS_ABSENT,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
    STATUS_INVALID_REQUEST,
    STATUS_NO_OP,
    STATUS_READ_ERROR,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TaskScheduleMutationData,
)
from .task_schedule_queries import _initializer_deadline
from .task_schedules_models import TaskScheduleDependencies
from .task_schedules_parsing import is_exact_status

_logger = logging.getLogger(__name__)
_is_exact_status = is_exact_status


class TaskScheduleDeletionMixin:
    if TYPE_CHECKING:
        def _mutation_failure(self, data: TaskScheduleMutationData, code: DomainErrorCode, message: str, status: str, max_chars: int = 800) -> DomainResult[TaskScheduleMutationData]: ...
        _dependencies: TaskScheduleDependencies
        def _valid_schedule_id(self, schedule_id: str) -> bool: ...
        def _valid_max_chars(self, max_chars: int) -> bool: ...
        def _account_identity(self) -> str | None: ...
        def _scrub_data(self, data: Any) -> Any: ...
        def _output_boundary(self, data: Any, max_chars: int) -> Any: ...
        async def _dispatch_mutation(self, *args: Any, **kwargs: Any) -> Any: ...
        def _verify_status(self, *args: Any, **kwargs: Any) -> Any: ...
        def _no_update_change(self, *args: Any, **kwargs: Any) -> bool: ...
        def _verify_update(self, *args: Any, **kwargs: Any) -> Any: ...
        async def get_schedule(self, *args: Any, **kwargs: Any) -> Any: ...
    """Status-change and deletion operations with account fencing and read-back."""

    async def set_status(
        self, schedule_id: str, status: int, max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(
                    action="set_status", schedule_id=schedule_id, changed=False, accepted=None
                ),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if not _is_exact_status(status):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "set_status only accepts status 1 (active) or 2 (paused).",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(
                    action="set_status", schedule_id=schedule_id, changed=False, accepted=None
                ),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(
                    action="set_status", schedule_id=schedule_id, changed=False, accepted=None
                ),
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
            await await_before_deadline(self._dependencies.client_initializer(), timeout=_initializer_deadline())
            client = self._dependencies.client_provider()
        except Exception as exc:
            return result_from_exception(exc, logger=_logger, operation="task_schedules.initialize_client")

        owner = self._account_identity()
        if owner is None:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                data,
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a schedule status can be changed.",
                STATUS_ACCOUNT_REQUIRED,
                max_chars=max_chars,
            ))
        if original_owner is not None and original_owner != owner:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no status was changed.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            ))

        try:
            before = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} could not be read before status change; no status change was sent.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            ))
        if self._account_identity() != owner:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the schedule; no status change was sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            ))

        if before is None:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not visible to this account; no status change was sent.",
                STATUS_ABSENT,
                max_chars=max_chars,
            ))
        if before.schedule_id != schedule_id:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read schedule identifies a different schedule; no status change was sent.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            ))

        if type(before.kind) is not int or before.kind != KIND_REMY_TASK:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not a Remy Task schedule (kind={before.kind!r}); status change refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            ))

        if before.status == 3:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is completed; only delete is allowed.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            ))

        if not before.editable:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not editable; status change refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            ))

        if before.status == status:
            return DomainResult.success(
                self._output_boundary(replace(data, verified=True, before=before, after=before), max_chars),
                verification_status=STATUS_NO_OP,
                details={"service": "task_schedules", "operation": "set_status", "schedule_id": schedule_id},
            )

        if self._account_identity() != owner:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the status change; it was not sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            ))

        data, _updated, possibly_sent = await self._dispatch_mutation(
            data,
            lambda: self._dependencies.update_schedule(client, schedule_id, {"status": status}, expected_before=before),
        )

        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The status change was not dispatched; no change was made.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(replace(data, before=before), max_chars),
                details={"service": "task_schedules", "operation": "set_status"},
            )

        if self._account_identity() != owner:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the status change; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            ))

        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-status-change read-back for {schedule_id} failed; the change is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(replace(data, verified=False, before=before), max_chars),
                details={"service": "task_schedules", "operation": "set_status"},
            )
        if self._account_identity() != owner:
            return cast(DomainResult[TaskScheduleMutationData], self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the status change; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            ))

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
                self._dependencies.client_initializer(), timeout=_initializer_deadline()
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
                self._scrub_data(data),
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
                self._scrub_data(data),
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

