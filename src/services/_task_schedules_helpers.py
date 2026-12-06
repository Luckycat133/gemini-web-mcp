"""Validation, verification, and error helpers for TaskScheduleService."""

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


class _TaskScheduleHelpersMixin:
    def _account_identity(self) -> str | None:
        try:
            return self._dependencies.account_key_provider()
        except Exception:
            return None

    @staticmethod
    def _valid_schedule_id(value: Any) -> bool:
        return isinstance(value, str) and 1 <= len(value) <= MAX_SCHEDULE_ID_LENGTH

    @staticmethod
    def _valid_limit(value: Any) -> bool:
        return type(value) is int and 1 <= value <= MAX_SCHEDULE_LIST_LIMIT

    @staticmethod
    def _valid_offset(value: Any) -> bool:
        return type(value) is int and 0 <= value <= MAX_SCHEDULE_LIST_OFFSET

    @staticmethod
    def _valid_max_chars(value: Any) -> bool:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 1 <= value <= MAX_SCHEDULE_GET_CHARS
        )

    @staticmethod
    def _scrub_data(data: TaskScheduleMutationData) -> TaskScheduleMutationData:
        """Scrub before/after (old account instructions) on account mismatch."""
        return replace(data, before=None, after=None)

    @staticmethod
    def _truncate_for_output(
        schedule: TaskSchedule | None, max_chars: int
    ) -> TaskSchedule | None:
        """Truncate instructions on a TaskSchedule for output (never before verification)."""
        if schedule is None:
            return None
        instructions, truncated = truncate_text(schedule.instructions, max_chars)
        return replace(schedule, instructions=instructions, instructions_truncated=truncated)

    def _output_boundary(
        self, data: TaskScheduleMutationData, max_chars: int
    ) -> TaskScheduleMutationData:
        """Single output boundary: truncate before/after instructions for return."""
        return replace(
            data,
            before=self._truncate_for_output(data.before, max_chars),
            after=self._truncate_for_output(data.after, max_chars),
        )

    async def _dispatch_mutation(
        self,
        data: TaskScheduleMutationData,
        call: Callable[[], Awaitable[Any]],
    ) -> tuple[TaskScheduleMutationData, Any, bool]:
        """Dispatch one mutation callback.

        Returns ``(data, result, possibly_sent)``:

        * Normal return: ``accepted=True``, ``mutation_sent=True``, ``changed=None``.
        * ``TaskScheduleTransportError``: ``mutation_sent`` from the typed
          exception, ``accepted=None``.
        * Any other exception: ``mutation_sent=None`` (unknown),
          ``accepted=None``.

        ``possibly_sent`` is ``False`` only when the mutation is known not to
        have been sent (``mutation_sent is False``); in that case no read-back
        should be attempted and ``changed`` is definitively ``False``.
        """
        try:
            result = await call()
            return replace(data, changed=None, accepted=True, mutation_sent=True), result, True
        except TaskScheduleTransportError as exc:
            sent = exc.mutation_sent
            return (
                replace(
                    data,
                    changed=False if sent is False else None,
                    accepted=None,
                    mutation_sent=sent,
                ),
                None,
                sent is not False,
            )
        except Exception:
            return replace(data, changed=None, accepted=None, mutation_sent=None), None, True

    @staticmethod
    def _no_update_change(before: TaskSchedule, normalized: dict[str, Any]) -> bool:
        """Return True if the merged spec matches the before schedule exactly."""
        if normalized["title"] != before.title:
            return False
        if normalized["instructions"] != before.instructions:
            return False
        if normalized["timezone"] != before.timezone:
            return False
        if normalized["starts_at"] != before.starts_at:
            return False
        if normalized["ends_at"] != before.ends_at:
            return False
        # Compare triggers: same frequency and same logical args.
        before_trigger = dict(before.trigger or {})
        if normalized["trigger"] != before_trigger:
            return False
        return True

    @staticmethod
    def _verify_create(
        normalized: dict[str, Any], created: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        if read_back is None:
            return False, STATUS_ABSENT
        if read_back.schedule_id != created.schedule_id:
            return False, STATUS_WRONG_IDENTITY
        if type(read_back.kind) is not int or read_back.kind != KIND_REMY_TASK:
            return False, STATUS_WRONG_IDENTITY
        # Create status must be active.
        if read_back.status != TASK_SCHEDULE_STATUS_ACTIVE:
            return False, STATUS_READ_ERROR
        if read_back.title != normalized["title"]:
            return False, STATUS_READ_ERROR
        if read_back.instructions != normalized["instructions"]:
            return False, STATUS_READ_ERROR
        if read_back.timezone != normalized["timezone"]:
            return False, STATUS_READ_ERROR
        if read_back.trigger != normalized["trigger"]:
            return False, STATUS_READ_ERROR
        if read_back.starts_at != normalized["starts_at"]:
            return False, STATUS_READ_ERROR
        if read_back.ends_at != normalized["ends_at"]:
            return False, STATUS_READ_ERROR
        # Preserved association to the acknowledged (created) object.
        if read_back.conversation_id != created.conversation_id:
            return False, STATUS_READ_ERROR
        if read_back.project_id != created.project_id:
            return False, STATUS_READ_ERROR
        return True, STATUS_VERIFIED

    @staticmethod
    def _verify_update(
        normalized: dict[str, Any], before: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        if read_back is None:
            return False, STATUS_ABSENT
        if read_back.schedule_id != before.schedule_id:
            return False, STATUS_WRONG_IDENTITY
        if type(read_back.kind) is not int or read_back.kind != KIND_REMY_TASK:
            return False, STATUS_WRONG_IDENTITY
        # Status is preserved by update (status changes go through set_status).
        if read_back.status != before.status:
            return False, STATUS_READ_ERROR
        if read_back.title != normalized["title"]:
            return False, STATUS_READ_ERROR
        if read_back.instructions != normalized["instructions"]:
            return False, STATUS_READ_ERROR
        if read_back.timezone != normalized["timezone"]:
            return False, STATUS_READ_ERROR
        if read_back.trigger != normalized["trigger"]:
            return False, STATUS_READ_ERROR
        if read_back.starts_at != normalized["starts_at"]:
            return False, STATUS_READ_ERROR
        if read_back.ends_at != normalized["ends_at"]:
            return False, STATUS_READ_ERROR
        # Preserved conversation/project IDs must match the pre-read.
        if read_back.conversation_id != before.conversation_id:
            return False, STATUS_READ_ERROR
        if read_back.project_id != before.project_id:
            return False, STATUS_READ_ERROR
        return True, STATUS_VERIFIED

    @staticmethod
    def _verify_status(
        status: int, before: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        if read_back is None:
            return False, STATUS_ABSENT
        if read_back.schedule_id != before.schedule_id:
            return False, STATUS_WRONG_IDENTITY
        if type(read_back.kind) is not int or read_back.kind != KIND_REMY_TASK:
            return False, STATUS_WRONG_IDENTITY
        if read_back.status != status:
            return False, STATUS_READ_ERROR
        # Preserve every other field incl IDs/kind/CID/project.
        if read_back.title != before.title:
            return False, STATUS_READ_ERROR
        if read_back.instructions != before.instructions:
            return False, STATUS_READ_ERROR
        if read_back.timezone != before.timezone:
            return False, STATUS_READ_ERROR
        if read_back.trigger != before.trigger:
            return False, STATUS_READ_ERROR
        if read_back.starts_at != before.starts_at:
            return False, STATUS_READ_ERROR
        if read_back.ends_at != before.ends_at:
            return False, STATUS_READ_ERROR
        if read_back.conversation_id != before.conversation_id:
            return False, STATUS_READ_ERROR
        if read_back.project_id != before.project_id:
            return False, STATUS_READ_ERROR
        return True, STATUS_VERIFIED

    def _mutation_failure(
        self,
        data: TaskScheduleMutationData,
        code: DomainErrorCode,
        message: str,
        status: str,
        max_chars: int = DEFAULT_SCHEDULE_GET_CHARS,
    ) -> DomainResult[TaskScheduleMutationData]:
        return DomainResult.failure(
            code,
            message,
            verification_status=status,
            data=self._output_boundary(data, max_chars),
            details={"service": "task_schedules"},
        )

    def _list_failure(
        self, code: DomainErrorCode, message: str, status: str
    ) -> DomainResult[TaskSchedulePage]:
        return DomainResult.failure(
            code,
            message,
            verification_status=status,
            details={"service": "task_schedules", "operation": "list_schedules"},
        )


def _is_exact_status(value: Any) -> bool:
    return type(value) is int and value in (1, 2)

__all__ = ['_TaskScheduleHelpersMixin', '_is_exact_status']
