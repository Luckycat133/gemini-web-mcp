"""Pure validation, normalization, scrubbing, and read-back verification helpers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..domain.task_schedules import (
    KIND_REMY_TASK,
    MAX_SCHEDULE_GET_CHARS,
    MAX_SCHEDULE_ID_LENGTH,
    MAX_SCHEDULE_LIST_LIMIT,
    MAX_SCHEDULE_LIST_OFFSET,
    STATUS_ABSENT,
    STATUS_READ_ERROR,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TASK_SCHEDULE_STATUS_ACTIVE,
    TaskSchedule,
    TaskScheduleMutationData,
    truncate_text,
)


def is_exact_status(value: Any) -> bool:
    return type(value) is int and value in (1, 2)


def is_valid_schedule_id(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= MAX_SCHEDULE_ID_LENGTH


def is_valid_limit(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_SCHEDULE_LIST_LIMIT


def is_valid_offset(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_SCHEDULE_LIST_OFFSET


def is_valid_max_chars(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= MAX_SCHEDULE_GET_CHARS
    )


def scrub_mutation_data(data: TaskScheduleMutationData) -> TaskScheduleMutationData:
    """Scrub before/after (old account instructions) on account mismatch."""
    return replace(data, before=None, after=None)


def truncate_schedule_for_output(
    schedule: TaskSchedule | None, max_chars: int
) -> TaskSchedule | None:
    """Truncate instructions on a TaskSchedule for output (never before verification)."""
    if schedule is None:
        return None
    instructions, truncated = truncate_text(schedule.instructions, max_chars)
    return replace(schedule, instructions=instructions, instructions_truncated=truncated)


def format_mutation_output(
    data: TaskScheduleMutationData, max_chars: int
) -> TaskScheduleMutationData:
    """Single output boundary: truncate before/after instructions for return."""
    return replace(
        data,
        before=truncate_schedule_for_output(data.before, max_chars),
        after=truncate_schedule_for_output(data.after, max_chars),
    )


def has_no_update_change(before: TaskSchedule, normalized: dict[str, Any]) -> bool:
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


_SCHEDULE_SPEC_FIELDS = ("title", "instructions", "timezone", "trigger", "starts_at", "ends_at")


def _verify_common_read_back(
    expected_status: int,
    expected_spec: dict[str, Any],
    reference: TaskSchedule,
    read_back: TaskSchedule | None,
) -> tuple[bool, str]:
    if read_back is None:
        return False, STATUS_ABSENT
    if read_back.schedule_id != reference.schedule_id:
        return False, STATUS_WRONG_IDENTITY
    if type(read_back.kind) is not int or read_back.kind != KIND_REMY_TASK:
        return False, STATUS_WRONG_IDENTITY
    if read_back.status != expected_status:
        return False, STATUS_READ_ERROR
    if any(getattr(read_back, field) != expected_spec[field] for field in _SCHEDULE_SPEC_FIELDS):
        return False, STATUS_READ_ERROR
    if read_back.conversation_id != reference.conversation_id or read_back.project_id != reference.project_id:
        return False, STATUS_READ_ERROR
    return True, STATUS_VERIFIED


def _schedule_spec(schedule: TaskSchedule) -> dict[str, Any]:
    return {field: getattr(schedule, field) for field in _SCHEDULE_SPEC_FIELDS}


def verify_create_read_back(
    normalized: dict[str, Any], created: TaskSchedule, read_back: TaskSchedule | None
) -> tuple[bool, str]:
    return _verify_common_read_back(TASK_SCHEDULE_STATUS_ACTIVE, normalized, created, read_back)


def verify_update_read_back(
    normalized: dict[str, Any], before: TaskSchedule, read_back: TaskSchedule | None
) -> tuple[bool, str]:
    return _verify_common_read_back(before.status, normalized, before, read_back)


def verify_status_read_back(
    status: int, before: TaskSchedule, read_back: TaskSchedule | None
) -> tuple[bool, str]:
    return _verify_common_read_back(status, _schedule_spec(before), before, read_back)


__all__ = [
    "format_mutation_output",
    "has_no_update_change",
    "is_exact_status",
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
