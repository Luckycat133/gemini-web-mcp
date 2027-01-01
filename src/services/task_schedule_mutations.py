"""Mutation and read-back verification operations for TaskScheduleService."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..domain import DomainErrorCode, DomainResult
from ..domain.task_schedules import (
    DEFAULT_SCHEDULE_GET_CHARS,
    MAX_SCHEDULE_GET_CHARS,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_INVALID_REQUEST,
    STATUS_NO_OP,
    STATUS_READ_ERROR,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    TaskScheduleMutationData,
    build_update_spec,
    validate_create_spec,
)
from .task_schedule_deletions import TaskScheduleDeletionMixin
from .task_schedules_models import TaskScheduleDependencies, _PATCH_KEYS

_logger = logging.getLogger(__name__)


class TaskScheduleMutationMixin(TaskScheduleDeletionMixin):
    """Write operations with account fencing and read-back verification."""

    if TYPE_CHECKING:
        _dependencies: TaskScheduleDependencies

        def _verify_create(self, *args: Any, **kwargs: Any) -> tuple[bool, str]: ...

    async def create_schedule(
        self, spec: dict[str, Any], max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        data = TaskScheduleMutationData(action="create", schedule_id="", changed=False, accepted=None)
        details = {"service": "task_schedules", "operation": "create_schedule"}
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )

        # Validate before auth: no transport, no client, no account touch.
        try:
            normalized = validate_create_spec(spec)
        except ValueError as exc:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                str(exc),
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )

        client, owner, init_failure = await self._init_mutation_client(
            data,
            max_chars=max_chars,
            missing_account_msg="Gemini account identity is required before a schedule can be created.",
            mismatch_msg="The account changed while initializing the client; no schedule was created.",
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        data, created, possibly_sent = await self._dispatch_mutation(
            data, lambda: self._dependencies.create_schedule(client, normalized)
        )
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The create was not dispatched; no schedule was created.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(data, max_chars),
                details=details,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(data),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the create; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )
        if created is None or not created.schedule_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The create response supplied no schedule ID; the creation is unverified.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(replace(data, verified=False), max_chars),
                details=details,
            )

        schedule_id = created.schedule_id
        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-create read-back for {schedule_id} failed; the creation is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(replace(data, schedule_id=schedule_id, verified=False), max_chars),
                details=details,
            )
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
                    replace(data, schedule_id=schedule_id, verified=False, after=read_back), max_chars
                ),
                details=details,
            )

        final_data = replace(data, schedule_id=schedule_id, changed=True, verified=True, after=read_back)
        if final_data.accepted is None:
            final_data = replace(final_data, accepted=True)
        return DomainResult.success(
            self._output_boundary(final_data, max_chars),
            verification_status=STATUS_VERIFIED,
            details=details,
        )

    async def update_schedule(
        self, schedule_id: str, patch: dict[str, Any], max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleMutationData]:
        data = TaskScheduleMutationData(action="update", schedule_id=schedule_id, changed=False, accepted=None)
        details = {"service": "task_schedules", "operation": "update_schedule"}
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )
        if not isinstance(patch, dict):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "patch must be a dictionary.",
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )
        unknown_keys = set(patch) - _PATCH_KEYS
        if unknown_keys:
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"Unknown patch keys: {sorted(unknown_keys)}.",
                verification_status=STATUS_INVALID_REQUEST,
                data=data,
                details=details,
            )

        client, owner, init_failure = await self._init_mutation_client(
            data,
            max_chars=max_chars,
            missing_account_msg="Gemini account identity is required before a schedule can be updated.",
            mismatch_msg="The account changed while initializing the client; no schedule was updated.",
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        before, preread_result = await self._preread_schedule(
            client, owner, schedule_id, data, max_chars=max_chars, action_label="update", refuse_label="update"
        )
        if preread_result is not None:
            return preread_result
        assert before is not None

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

        if self._no_update_change(before, normalized):
            return DomainResult.success(
                self._output_boundary(replace(data, verified=True, before=before, after=before), max_chars),
                verification_status=STATUS_NO_OP,
                details={**details, "schedule_id": schedule_id},
            )

        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the update; the update was not sent.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        data, _updated, possibly_sent = await self._dispatch_mutation(
            data,
            lambda: self._dependencies.update_schedule(client, schedule_id, patch, expected_before=before),
        )
        if not possibly_sent:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The update was not dispatched; no change was made.",
                verification_status=STATUS_UNVERIFIED,
                data=self._output_boundary(replace(data, before=before), max_chars),
                details=details,
            )
        if self._account_identity() != owner:
            return self._mutation_failure(
                self._scrub_data(replace(data, before=before)),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the update; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
                max_chars=max_chars,
            )

        try:
            read_back = await self._dependencies.get_schedule(client, schedule_id)
        except Exception:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The post-update read-back for {schedule_id} failed; the change is unverified.",
                verification_status=STATUS_READ_ERROR,
                data=self._output_boundary(replace(data, verified=False, before=before), max_chars),
                details=details,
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
                data=self._output_boundary(replace(data, verified=False, after=read_back, before=before), max_chars),
                details=details,
            )

        final_data = replace(data, changed=True, verified=True, after=read_back, before=before)
        if final_data.accepted is None:
            final_data = replace(final_data, accepted=True)
        return DomainResult.success(
            self._output_boundary(final_data, max_chars),
            verification_status=STATUS_VERIFIED,
            details=details,
        )
