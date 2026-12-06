"""Shared service for Remy Task schedule management: list, get, create, update, status, delete.

The service validates every request before touching transport or client state,
guards account identity across each await, fresh-reads schedules before and
after mutations, sends each mutation at most once, and claims success only
when an independent fresh read-back proves the requested change. Transport and
identity callbacks are injected; Root connects them to observed contracts.
No mutation is ever replayed automatically.
"""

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


from ._task_schedules_helpers import _TaskScheduleHelpersMixin, _is_exact_status
from ._task_schedules_mutations import _TaskScheduleMutationsMixin
from ._task_schedules_status import _TaskScheduleStatusMixin


@dataclass(frozen=True)
class TaskScheduleDependencies:
    """Injectable transport and account callbacks; Root connects observed contracts.

    ``client_provider`` is a synchronous object accessed after
    ``client_initializer`` has been awaited; it is never awaited itself.
    ``update_schedule`` accepts an ``expected_before`` keyword argument.
    """

    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    list_schedules: Callable[[Any], Awaitable[TaskSchedulePage]]
    get_schedule: Callable[[Any, str], Awaitable[TaskSchedule | None]]
    create_schedule: Callable[[Any, dict[str, Any]], Awaitable[TaskSchedule | None]]
    update_schedule: Callable[..., Awaitable[TaskSchedule | None]]
    delete_schedule: Callable[[Any, str], Awaitable[Any]]
    account_key_provider: Callable[[], str | None] = current_account_key


class TaskScheduleService(
    _TaskScheduleMutationsMixin,
    _TaskScheduleStatusMixin,
    _TaskScheduleHelpersMixin,
):
    """Fresh Remy Task schedule reads and read-back-verified mutations."""

    def __init__(self, dependencies: TaskScheduleDependencies) -> None:
        self._dependencies = dependencies

    async def list_schedules(
        self,
        limit: int = DEFAULT_SCHEDULE_LIST_LIMIT,
        offset: int = 0,
        max_chars: int = DEFAULT_SCHEDULE_GET_CHARS,
    ) -> DomainResult[TaskSchedulePage]:
        if not self._valid_limit(limit):
            return self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "limit must be an integer between 1 and 100.",
                STATUS_INVALID_REQUEST,
            )
        if not self._valid_offset(offset):
            return self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "offset must be an integer between 0 and 10000.",
                STATUS_INVALID_REQUEST,
            )
        if not self._valid_max_chars(max_chars):
            return self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                STATUS_INVALID_REQUEST,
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
            return self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before schedules can be listed.",
                STATUS_ACCOUNT_REQUIRED,
            )
        if original_owner is not None and original_owner != owner:
            return self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no schedules were read.",
                STATUS_ACCOUNT_MISMATCH,
            )

        try:
            page = await self._dependencies.list_schedules(client)
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="task_schedules.list_schedules"
            )
        # Fence the account before trusting the upstream page.
        if self._account_identity() != owner:
            return self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading schedules; the page is not trusted.",
                STATUS_ACCOUNT_MISMATCH,
            )

        # Keep only kind 1 (Remy Task). Count all non-kind-1 schedules as
        # other/unknown (kind 0 unknown, kind 2 Chat async, etc.).
        task_items: list[TaskSchedule] = []
        unknown_kind_count = 0
        for item in page.items:
            if type(item.kind) is int and item.kind == KIND_REMY_TASK:
                task_items.append(item)
            else:
                unknown_kind_count += 1

        # Local pagination only; the remote result is complete.
        paginated = task_items[offset : offset + limit]

        summaries: list[TaskScheduleSummary] = []
        for schedule in paginated:
            preview, truncated = truncate_text(schedule.instructions, max_chars)
            summaries.append(
                TaskScheduleSummary(
                    schedule_id=schedule.schedule_id,
                    title=schedule.title,
                    instructions_preview=preview,
                    instructions_truncated=truncated,
                    timezone=schedule.timezone,
                    status=schedule.status,
                    kind=schedule.kind,
                    state=schedule.state,
                    trigger=schedule.trigger,
                    conversation_id=schedule.conversation_id,
                    project_id=schedule.project_id,
                    starts_at=schedule.starts_at,
                    ends_at=schedule.ends_at,
                )
            )

        return DomainResult.success(
            TaskSchedulePage(
                items=tuple(summaries),
                active_limit_reached=page.active_limit_reached,
                unknown_kind_count=unknown_kind_count,
            ),
            verification_status=STATUS_VERIFIED,
            details={"service": "task_schedules", "operation": "list_schedules"},
        )

    async def get_schedule(
        self, schedule_id: str, max_chars: int = DEFAULT_SCHEDULE_GET_CHARS
    ) -> DomainResult[TaskScheduleGetData]:
        if not self._valid_schedule_id(schedule_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "schedule_id must be a nonempty string up to 256 characters.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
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
            return DomainResult.failure(
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a schedule can be read.",
                verification_status=STATUS_ACCOUNT_REQUIRED,
                details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
            )
        if original_owner is not None and original_owner != owner:
            return DomainResult.failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no schedule was read.",
                verification_status=STATUS_ACCOUNT_MISMATCH,
                details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
            )

        try:
            schedule = await self._dependencies.get_schedule(client, schedule_id)
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="task_schedules.get_schedule"
            )
        # Fence the account before trusting the fetched schedule: a switch
        # during a None-returning read is a mismatch, not trusted absence.
        if self._account_identity() != owner:
            return DomainResult.failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the schedule; it is not trusted.",
                verification_status=STATUS_ACCOUNT_MISMATCH,
                details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
            )

        if schedule is None:
            # Authoritative absence: the schedule is not visible to this account.
            return DomainResult.failure(
                DomainErrorCode.SESSION_NOT_FOUND,
                f"The schedule {schedule_id} is not visible to this account.",
                verification_status=STATUS_ABSENT,
                details={
                    "service": "task_schedules",
                    "operation": "get_schedule",
                    "schedule_id": schedule_id,
                },
            )

        if schedule.schedule_id != schedule_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The fetched schedule identifies a different schedule; no schedule data is returned.",
                verification_status=STATUS_WRONG_IDENTITY,
                details={
                    "service": "task_schedules",
                    "operation": "get_schedule",
                    "schedule_id": schedule_id,
                },
            )

        # Only kind 1 (Remy Task) is managed here; kind 0/2 are refused.
        if type(schedule.kind) is not int or schedule.kind != KIND_REMY_TASK:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                f"The schedule {schedule_id} is not a Remy Task schedule (kind={schedule.kind!r}); access refused.",
                verification_status=STATUS_WRONG_IDENTITY,
                details={
                    "service": "task_schedules",
                    "operation": "get_schedule",
                    "schedule_id": schedule_id,
                },
            )

        instructions, instructions_truncated = truncate_text(schedule.instructions, max_chars)
        return DomainResult.success(
            TaskScheduleGetData(
                schedule_id=schedule.schedule_id,
                title=schedule.title,
                instructions=instructions,
                instructions_truncated=instructions_truncated,
                timezone=schedule.timezone,
                status=schedule.status,
                kind=schedule.kind,
                state=schedule.state,
                trigger=schedule.trigger,
                conversation_id=schedule.conversation_id,
                project_id=schedule.project_id,
                starts_at=schedule.starts_at,
                ends_at=schedule.ends_at,
            ),
            verification_status=STATUS_VERIFIED,
            details={"service": "task_schedules", "operation": "get_schedule", "schedule_id": schedule_id},
        )
