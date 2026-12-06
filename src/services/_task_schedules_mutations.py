"""Create and update operations for TaskScheduleService."""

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




_PATCH_KEYS = frozenset({
    "title", "instructions", "timezone", "frequency",
    "time", "weekdays", "days_of_month", "month", "day", "minute", "at",
    "starts_at", "ends_at", "window",
})


class _TaskScheduleMutationsMixin:
    async def create_schedule(
        self, spec: dict[str, Any], max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="create", schedule_id="", changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )

        # Validate before auth: no transport, no client, no account touch.
        try:
            normalized = validate_create_spec(spec)
        except ValueError as exc:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                str(exc),
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="create", schedule_id="", changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )

        data = TaskScheduleMutationData(
            action="create",
            schedule_id="",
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
                "Gemini account identity is required before a schedule can be created.",
                STATUS_ACCOUNT_REQUIRED,
                max_chars=max_chars,
            )
        if original_owner is not None and original_owner != owner:
            return self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no schedule was created.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Dispatch the create at most once.
        data, created, possibly_sent = await self._dispatch_mutation(
            data, lambda: self._dependencies.create_schedule(client, normalized)
        )

        # Known not sent: no read-back, changed=False.
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The create was not dispatched; no schedule was created.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(data, max_chars),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )

        # Fence before trusting the create response.
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the create; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # The create response must supply a nonempty ID; accepted text alone
        # is not proof. A lost response / no ID cannot guess the latest title.
        if created is None or not created.schedule_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The create response supplied no schedule ID; the creation is unverified.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(
                    replace(data, verified=False), max_chars
                ),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )

        schedule_id = created.schedule_id

        # Independent read-back for the exact returned ID.
        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-create read-back for {schedule_id} failed; the creation is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(
                    replace(data, schedule_id=schedule_id, verified=False), max_chars
                ),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )
        # Fence again before interpreting the read-back.
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, schedule_id=schedule_id)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the create; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        verified, status = self._verify_create(normalized, created, read_back)
        if not verified:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The post-create read-back did not match the requested schedule.",
                verification_status=status,
                data=self._output_boundary(
                    replace(
                        data,
                        schedule_id=schedule_id,
                        verified=False,
                        after=read_back,
                    ),
                    max_chars,
                ),
                details={"service": "task_schedules", "operation": "create_schedule"},
            )

        final_data = replace(
            data,
            schedule_id=schedule_id,
            changed=True,
            verified=True,
            after=read_back,
        )
        # An explicit read-back proving the change establishes acceptance.
        if final_data.accepted is None:
            final_data = replace(final_data, accepted=True)

        return DomainResult.success(
            self._output_boundary(final_data, max_chars),
            verification_status=STATUS_VERIFIED,
            details={"service": "task_schedules", "operation": "create_schedule"},
        )

    async def update_schedule(
        self, schedule_id: str, patch: dict[str, Any], max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="update", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="update", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )

        # Reject unknown patch keys and non-dict patch before any auth.
        if not isinstance(patch, dict):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "patch must be a dictionary.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="update", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )
        unknown_keys = set(patch) - _PATCH_KEYS
        if unknown_keys:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"Unknown patch keys: {sorted(unknown_keys)}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=TaskScheduleMutationData(action="update", schedule_id=schedule_id, changed=False, accepted=None),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )

        data = TaskScheduleMutationData(
            action="update",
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
                "Gemini account identity is required before a schedule can be updated.",
                STATUS_ACCOUNT_REQUIRED,
                max_chars=max_chars,
            )
        if original_owner is not None and original_owner != owner:
            return self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no schedule was updated.",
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
                f"The schedule {schedule_id} could not be read before update; no update was sent.",
                STATUS_READ_ERROR,
                max_chars=max_chars,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the schedule; no update was sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        if before is None:
            return self._mutation_failure(
                data,
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not visible to this account; no update was sent.",
                STATUS_ABSENT,
                max_chars=max_chars,
            )
        if before.schedule_id != schedule_id:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read schedule identifies a different schedule; no update was sent.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Only kind 1 (Remy Task) is managed here.
        if type(before.kind) is not int or before.kind != KIND_REMY_TASK:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not a Remy Task schedule (kind={before.kind!r}); update refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Completed schedules only allow delete.
        if before.status == 3:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is completed; only delete is allowed.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # editable=False or unknown triggers reject update; delete still allowed.
        if not before.editable:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not editable; update refused.",
                STATUS_WRONG_IDENTITY,
                max_chars=max_chars,
            )

        # Build the full merged spec and validate before dispatch.
        try:
            merged = build_update_spec(before, patch)
            normalized = validate_create_spec(merged)
        except ValueError as exc:
            return self._mutation_failure(
                replace(data, before=before),
                DomainErrorCode.INVALID_ARGUMENT,
                str(exc),
                STATUS_INVALID_REQUEST,
                max_chars=max_chars,
            )

        # Same verified status / no change => no-op zero mutation.
        if self._no_update_change(before, normalized):
            return DomainResult.success(
                self._output_boundary(
                    replace(data, verified=True, before=before, after=before), max_chars
                ),
                verification_status=STATUS_NO_OP,
                details={"service": "task_schedules", "operation": "update_schedule", "schedule_id": schedule_id},
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the update; the update was not sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Dispatch the update at most once.
        data, updated, possibly_sent = await self._dispatch_mutation(
            data,
            lambda: self._dependencies.update_schedule(
                client, schedule_id, patch, expected_before=before
            ),
        )

        # Known not sent: no read-back, changed=False.
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The update was not dispatched; no change was made.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(
                    replace(data, before=before), max_chars
                ),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the update; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        # Independent read-back for the exact ID.
        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-update read-back for {schedule_id} failed; the change is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(
                    replace(data, verified=False, before=before), max_chars
                ),
                details={"service": "task_schedules", "operation": "update_schedule"},
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the update; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        verified, status = self._verify_update(normalized, before, read_back)
        if not verified:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The post-update read-back did not match the requested update.",
                verification_status=status,
                data=self._output_boundary(
                    replace(
                        data,
                        verified=False,
                        after=read_back,
                        before=before,
                    ),
                    max_chars,
                ),
                details={"service": "task_schedules", "operation": "update_schedule"},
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
            details={"service": "task_schedules", "operation": "update_schedule"},
        )

__all__ = ['_TaskScheduleMutationsMixin']
