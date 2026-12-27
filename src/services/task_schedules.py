"""Shared service for Remy Task schedule management: list, get, create, update, status, delete.

The service validates every request before touching transport or client state,
guards account identity across each await, fresh-reads schedules before and
after mutations, sends each mutation at most once, and claims success only
when an independent fresh read-back proves the requested change. Transport and
identity callbacks are injected; Root connects them to observed contracts.
No mutation is ever replayed automatically.
"""

from __future__ import annotations

from .task_schedule_deletions import TaskScheduleDeletionMixin as TaskScheduleDeletionMixin
from .task_schedule_mutations import TaskScheduleMutationMixin
from .task_schedule_queries import TaskScheduleQueryMixin
from .task_schedules_models import (
    CLIENT_INITIALIZER_DEADLINE as CLIENT_INITIALIZER_DEADLINE,
    TaskScheduleDependencies as TaskScheduleDependencies,
    _PATCH_KEYS as _PATCH_KEYS,
)
from .task_schedules_parsing import (
    format_mutation_output as format_mutation_output,
    has_no_update_change as has_no_update_change,
    is_exact_status as _is_exact_status,
    is_valid_limit as is_valid_limit,
    is_valid_max_chars as is_valid_max_chars,
    is_valid_offset as is_valid_offset,
    is_valid_schedule_id as is_valid_schedule_id,
    scrub_mutation_data as scrub_mutation_data,
    truncate_schedule_for_output as truncate_schedule_for_output,
    verify_create_read_back as verify_create_read_back,
    verify_status_read_back as verify_status_read_back,
    verify_update_read_back as verify_update_read_back,
)


class TaskScheduleService(TaskScheduleQueryMixin, TaskScheduleMutationMixin, TaskScheduleDeletionMixin):
    """Fresh Remy Task schedule reads and read-back-verified mutations."""

    def __init__(self, dependencies: TaskScheduleDependencies) -> None:
        self._dependencies = dependencies


__all__ = [
    "CLIENT_INITIALIZER_DEADLINE",
    "TaskScheduleDependencies",
    "TaskScheduleService",
    "_PATCH_KEYS",
    "_is_exact_status",
    "format_mutation_output",
    "has_no_update_change",
    "is_valid_limit",
    "is_valid_max_chars",
    "is_valid_offset",
    "is_valid_schedule_id",
    "scrub_mutation_data",
    "truncate_schedule_for_output",
    "verify_create_read_back",
    "verify_status_read_back",
    "verify_update_read_back",
]
