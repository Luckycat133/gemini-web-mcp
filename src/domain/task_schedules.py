"""Typed contracts for Remy Task schedule management.

Gemini Web exposes Remy Task schedules (kind 1) distinct from Chat async
schedules (kind 2). This module declares only the domain boundary: the
observed schedule, page, summary, get, and mutation outcome types. It invents
no RPC ids, payload indices, endpoint URLs, browser selectors, or SDK methods.

Schedule status meaning: 1 active/resumed, 2 paused, 3 completed; 0 unknown.
Every non-1/2/3 status is unknown and the upstream integer is preserved
verbatim. ``revision`` is an opaque transport fingerprint; no raw wire fields
are modeled.

Trigger normalization converts a create/update spec into a frequency-based
dict. Unknown keys, inapplicable keys, bool ints, and ambiguous combinations
are rejected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .task_schedule_validation import (
    COMMON_SPEC_KEYS as COMMON_SPEC_KEYS,
    CREATE_SPEC_KEYS as CREATE_SPEC_KEYS,
    FREQUENCY_TRIGGER_KEYS as FREQUENCY_TRIGGER_KEYS,
    MAX_SCHEDULE_INSTRUCTIONS_LENGTH as MAX_SCHEDULE_INSTRUCTIONS_LENGTH,
    MAX_SCHEDULE_TITLE_LENGTH as MAX_SCHEDULE_TITLE_LENGTH,
    NON_TRIGGER_SPEC_KEYS as NON_TRIGGER_SPEC_KEYS,
    SUPPORTED_FREQUENCIES as SUPPORTED_FREQUENCIES,
    SUPPORTED_WINDOWS as SUPPORTED_WINDOWS,
    _AWARE_TIMESTAMP as _AWARE_TIMESTAMP,
    _LEAP_REFERENCE_YEAR as _LEAP_REFERENCE_YEAR,
    _TIME_OF_DAY_RE as _TIME_OF_DAY_RE,
    _TRUNCATION_INDICATOR as _TRUNCATION_INDICATOR,
    _is_exact_int as _is_exact_int,
    _parse_aware_iso as _parse_aware_iso,
    _parse_time_of_day as _parse_time_of_day,
    _parse_unique_ints as _parse_unique_ints,
    _timestamp_parts as _timestamp_parts,
    _validate_yearly_month_day as _validate_yearly_month_day,
    build_update_spec as build_update_spec,
    normalize_trigger as normalize_trigger,
    truncate_text as truncate_text,
    validate_create_spec as validate_create_spec,
)

# --------------------------------------------------------------------------- status constants

TASK_SCHEDULE_STATUS_ACTIVE = 1
TASK_SCHEDULE_STATUS_PAUSED = 2
TASK_SCHEDULE_STATUS_COMPLETED = 3

KIND_REMY_TASK = 1
KIND_CHAT_ASYNC = 2
KIND_UNKNOWN = 0

# --------------------------------------------------------------------------- service-side limits

DEFAULT_SCHEDULE_LIST_LIMIT = 20
MAX_SCHEDULE_LIST_LIMIT = 100
MAX_SCHEDULE_LIST_OFFSET = 10000
DEFAULT_SCHEDULE_GET_CHARS = 800
MAX_SCHEDULE_GET_CHARS = 4000
MAX_SCHEDULE_ID_LENGTH = 256

# Verification statuses consistent with src/domain/web_tasks.py.
STATUS_VERIFIED = "verified"
STATUS_NO_OP = "no_op"
STATUS_ACCOUNT_REQUIRED = "account_required"
STATUS_ACCOUNT_MISMATCH = "account_mismatch"
STATUS_INVALID_REQUEST = "invalid_request"
STATUS_ABSENT = "absent"
STATUS_WRONG_IDENTITY = "wrong_identity"
STATUS_READ_ERROR = "read_error"
STATUS_UNVERIFIED = "unverified"

TaskScheduleState = Literal["active", "paused", "completed", "unknown"]


class TaskScheduleTransportError(Exception):
    """Transport callback reported a mutation dispatch outcome.

    ``mutation_sent`` records whether the dispatch was attempted:
    ``True`` = sent, ``False`` = known not sent, ``None`` = unknown.
    Root imports this class to type-check transport exceptions.
    """

    def __init__(self, message: str, mutation_sent: bool | None = False) -> None:
        super().__init__(message)
        self.message = message
        self.mutation_sent = mutation_sent


# --------------------------------------------------------------------------- domain types

@dataclass(frozen=True)
class TaskSchedule:
    """Freshly observed Remy Task schedule; full instructions held transiently."""

    schedule_id: str
    title: str
    instructions: str
    timezone: str
    status: int
    kind: int | None
    trigger: dict[str, Any]
    conversation_id: str | None = None
    project_id: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    editable: bool = True
    revision: str | None = None
    instructions_truncated: bool = False
    state: TaskScheduleState = field(init=False)

    def __post_init__(self) -> None:
        if type(self.status) is int:
            if self.status == TASK_SCHEDULE_STATUS_ACTIVE:
                state: TaskScheduleState = "active"
            elif self.status == TASK_SCHEDULE_STATUS_PAUSED:
                state = "paused"
            elif self.status == TASK_SCHEDULE_STATUS_COMPLETED:
                state = "completed"
            else:
                state = "unknown"
        else:
            state = "unknown"
        object.__setattr__(self, "state", state)


@dataclass(frozen=True)
class TaskSchedulePage:
    """One page of schedules; items type depends on the caller (full or summary)."""

    items: tuple[Any, ...]
    active_limit_reached: bool | None = None
    unknown_kind_count: int = 0


@dataclass(frozen=True)
class TaskScheduleSummary:
    """One list page item with instructions preview bounded by max_chars."""

    schedule_id: str
    title: str
    instructions_preview: str
    instructions_truncated: bool
    timezone: str
    status: int
    kind: int | None
    state: TaskScheduleState
    trigger: dict[str, Any]
    conversation_id: str | None = None
    project_id: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None


@dataclass(frozen=True)
class TaskScheduleGetData:
    """Freshly observed schedule for one ID, with instructions bounded by max_chars."""

    schedule_id: str
    title: str
    instructions: str
    instructions_truncated: bool
    timezone: str
    status: int
    kind: int | None
    state: TaskScheduleState
    trigger: dict[str, Any]
    conversation_id: str | None = None
    project_id: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None


@dataclass(frozen=True)
class TaskScheduleMutationData:
    """Outcome of one schedule mutation request with read-back evidence."""

    action: str
    schedule_id: str
    changed: bool | None = False
    accepted: bool | None = None
    mutation_sent: bool | None = False
    verified: bool = False
    before: TaskSchedule | None = None
    after: TaskSchedule | None = None


__all__ = [
    "DEFAULT_SCHEDULE_GET_CHARS",
    "DEFAULT_SCHEDULE_LIST_LIMIT",
    "KIND_CHAT_ASYNC",
    "KIND_REMY_TASK",
    "KIND_UNKNOWN",
    "MAX_SCHEDULE_GET_CHARS",
    "MAX_SCHEDULE_ID_LENGTH",
    "MAX_SCHEDULE_INSTRUCTIONS_LENGTH",
    "MAX_SCHEDULE_LIST_LIMIT",
    "MAX_SCHEDULE_LIST_OFFSET",
    "MAX_SCHEDULE_TITLE_LENGTH",
    "STATUS_ABSENT",
    "STATUS_ACCOUNT_MISMATCH",
    "STATUS_ACCOUNT_REQUIRED",
    "STATUS_INVALID_REQUEST",
    "STATUS_NO_OP",
    "STATUS_READ_ERROR",
    "STATUS_UNVERIFIED",
    "STATUS_VERIFIED",
    "STATUS_WRONG_IDENTITY",
    "TASK_SCHEDULE_STATUS_ACTIVE",
    "TASK_SCHEDULE_STATUS_COMPLETED",
    "TASK_SCHEDULE_STATUS_PAUSED",
    "TaskSchedule",
    "TaskScheduleGetData",
    "TaskScheduleMutationData",
    "TaskSchedulePage",
    "TaskScheduleState",
    "TaskScheduleSummary",
    "TaskScheduleTransportError",
    "build_update_spec",
    "normalize_trigger",
    "truncate_text",
    "validate_create_spec",
]
