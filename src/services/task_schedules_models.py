"""Models, constants, and dependency contracts for task schedule services."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from gemini_web_core.infrastructure.account_identity import current_account_key

from ..domain.task_schedules import TaskSchedule, TaskSchedulePage

# Bounded deadline for the client initializer await; tests may monkeypatch
# this to a small value to keep timeout-path tests fast.
CLIENT_INITIALIZER_DEADLINE = 30.0

# Patch keys accepted by update_schedule (everything in a create spec except
# read-only/system fields). "status" is intentionally excluded: status changes
# go through set_status only.
_PATCH_KEYS = frozenset({
    "title", "instructions", "timezone", "frequency",
    "time", "weekdays", "days_of_month", "month", "day", "minute", "at",
    "starts_at", "ends_at", "window",
})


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


__all__ = [
    "CLIENT_INITIALIZER_DEADLINE",
    "TaskScheduleDependencies",
    "_PATCH_KEYS",
]
