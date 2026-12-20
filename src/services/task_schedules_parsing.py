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


def verify_create_read_back(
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


def verify_update_read_back(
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


def verify_status_read_back(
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
