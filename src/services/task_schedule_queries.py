"""Query and shared guard helpers for TaskScheduleService."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
import logging
import sys
from typing import TYPE_CHECKING, Any, cast

from gemini_web_core.services.deadlines import await_before_deadline

from ..domain import DomainErrorCode, DomainResult, result_from_exception
from ..domain.task_schedules import TaskScheduleTransportError
from ..domain.task_schedules import (
    DEFAULT_SCHEDULE_GET_CHARS,
    DEFAULT_SCHEDULE_LIST_LIMIT,
    KIND_REMY_TASK,
    MAX_SCHEDULE_GET_CHARS,
    STATUS_ABSENT,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
    STATUS_INVALID_REQUEST,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TaskSchedule,
    TaskScheduleGetData,
    TaskScheduleMutationData,
    TaskSchedulePage,
    TaskScheduleSummary,
    truncate_text,
)
from .task_schedules_models import CLIENT_INITIALIZER_DEADLINE as _DEFAULT_DEADLINE, TaskScheduleDependencies
from .task_schedules_parsing import (
    format_mutation_output,
    has_no_update_change,
    is_valid_limit,
    is_valid_max_chars,
    is_valid_offset,
    is_valid_schedule_id,
    scrub_mutation_data,
    truncate_schedule_for_output,
    verify_create_read_back,
    verify_status_read_back,
    verify_update_read_back,
)

_logger = logging.getLogger(__name__)


def _initializer_deadline() -> float:
    facade = sys.modules.get('src.services.task_schedules')
    if facade is not None and hasattr(facade, 'CLIENT_INITIALIZER_DEADLINE'):
        return float(facade.CLIENT_INITIALIZER_DEADLINE)
    return float(_DEFAULT_DEADLINE)


class TaskScheduleQueryMixin:
    """Read and validation operations for TaskScheduleService."""

    if TYPE_CHECKING:
        _dependencies: TaskScheduleDependencies

    async def list_schedules(
        self,
        limit: int = DEFAULT_SCHEDULE_LIST_LIMIT,
        offset: int = 0,
        max_chars: int = DEFAULT_SCHEDULE_GET_CHARS,
    ) -> DomainResult[TaskSchedulePage]:
        if not self._valid_limit(limit):
            res = self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "limit must be an integer between 1 and 100.",
                STATUS_INVALID_REQUEST,
            )
            return cast(DomainResult[TaskSchedulePage], res)
        if not self._valid_offset(offset):
            res = self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "offset must be an integer between 0 and 10000.",
                STATUS_INVALID_REQUEST,
            )
            return cast(DomainResult[TaskSchedulePage], res)
        if not self._valid_max_chars(max_chars):
            res = self._list_failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_SCHEDULE_GET_CHARS}.",
                STATUS_INVALID_REQUEST,
            )
            return cast(DomainResult[TaskSchedulePage], res)

        original_owner = self._account_identity()
        client: Any = None
        try:
            await await_before_deadline(
                self._dependencies.client_initializer(), timeout=_initializer_deadline()
            )
            client = self._dependencies.client_provider()
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="task_schedules.initialize_client"
            )

        owner = self._account_identity()
        if owner is None:
            res = self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before schedules can be listed.",
                STATUS_ACCOUNT_REQUIRED,
            )
            return cast(DomainResult[TaskSchedulePage], res)
        if original_owner is not None and original_owner != owner:
            res = self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no schedules were read.",
                STATUS_ACCOUNT_MISMATCH,
            )
            return cast(DomainResult[TaskSchedulePage], res)

        try:
            page = await self._dependencies.list_schedules(client)
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="task_schedules.list_schedules"
            )
        # Fence the account before trusting the upstream page.
        if self._account_identity() != owner:
            res = self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading schedules; the page is not trusted.",
                STATUS_ACCOUNT_MISMATCH,
            )
            return cast(DomainResult[TaskSchedulePage], res)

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
                self._dependencies.client_initializer(), timeout=_initializer_deadline()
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

    def _account_identity(self) -> str | None:
        try:
            identity: str | None = self._dependencies.account_key_provider()
            return identity
        except Exception:
            return None

    @staticmethod
    def _valid_schedule_id(value: Any) -> bool:
        return is_valid_schedule_id(value)

    @staticmethod
    def _valid_limit(value: Any) -> bool:
        return is_valid_limit(value)

    @staticmethod
    def _valid_offset(value: Any) -> bool:
        return is_valid_offset(value)

    @staticmethod
    def _valid_max_chars(value: Any) -> bool:
        return is_valid_max_chars(value)

    @staticmethod
    def _scrub_data(data: TaskScheduleMutationData) -> TaskScheduleMutationData:
        """Scrub before/after (old account instructions) on account mismatch."""
        return scrub_mutation_data(data)

    @staticmethod
    def _truncate_for_output(
        schedule: TaskSchedule | None, max_chars: int
    ) -> TaskSchedule | None:
        """Truncate instructions on a TaskSchedule for output (never before verification)."""
        return truncate_schedule_for_output(schedule, max_chars)

    def _output_boundary(
        self, data: TaskScheduleMutationData, max_chars: int
    ) -> TaskScheduleMutationData:
        """Single output boundary: truncate before/after instructions for return."""
        return format_mutation_output(data, max_chars)

    @staticmethod
    def _no_update_change(before: TaskSchedule, normalized: dict[str, Any]) -> bool:
        """Return True if the merged spec matches the before schedule exactly."""
        return has_no_update_change(before, normalized)

    @staticmethod
    def _verify_create(
        normalized: dict[str, Any], created: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        return verify_create_read_back(normalized, created, read_back)

    @staticmethod
    def _verify_update(
        normalized: dict[str, Any], before: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        return verify_update_read_back(normalized, before, read_back)

    @staticmethod
    def _verify_status(
        status: int, before: TaskSchedule, read_back: TaskSchedule | None
    ) -> tuple[bool, str]:
        return verify_status_read_back(status, before, read_back)

    async def _dispatch_mutation(self, data: TaskScheduleMutationData, call: Callable[[], Awaitable[Any]]) -> tuple[TaskScheduleMutationData, Any, bool]:
        try:
            result = await call()
            return replace(data, changed=None, accepted=True, mutation_sent=True), result, True
        except TaskScheduleTransportError as exc:
            sent = exc.mutation_sent
            return replace(data, changed=False if sent is False else None, accepted=None, mutation_sent=sent), None, sent is not False
        except Exception:
            return replace(data, changed=None, accepted=None, mutation_sent=None), None, True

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

