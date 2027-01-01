"""Trigger validation, spec normalization, and truncation helpers for Remy Task schedules."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .task_schedules import TaskSchedule

MAX_SCHEDULE_TITLE_LENGTH = 256
MAX_SCHEDULE_INSTRUCTIONS_LENGTH = 16000
_TRUNCATION_INDICATOR = "…"
_LEAP_REFERENCE_YEAR = 2024

SUPPORTED_FREQUENCIES = frozenset({"daily", "weekly", "hourly", "monthly", "yearly", "once"})
SUPPORTED_WINDOWS = frozenset({"overnight", "daytime", "evening"})

_TIME_OF_DAY_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

CREATE_SPEC_KEYS = frozenset({
    "title", "instructions", "timezone", "frequency",
    "time", "weekdays", "days_of_month", "month", "day", "minute", "at",
    "starts_at", "ends_at", "window",
})

FREQUENCY_TRIGGER_KEYS = {
    "daily": frozenset({"time", "window"}),
    "weekly": frozenset({"time", "weekdays", "window"}),
    "monthly": frozenset({"time", "days_of_month", "window"}),
    "yearly": frozenset({"time", "month", "day", "window"}),
    "hourly": frozenset({"minute"}),
    "once": frozenset({"at"}),
}

COMMON_SPEC_KEYS = frozenset({"starts_at", "ends_at"})
NON_TRIGGER_SPEC_KEYS = frozenset({"title", "instructions", "timezone"})

_AWARE_TIMESTAMP = re.compile(
    r"(?P<local>\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2})?)"
    r"(?:[.,](?P<fraction>\d+))?(?P<offset>Z|[+-]\d{2}(?::?\d{2})?(?::?\d{2})?)\Z"
)


def _is_exact_int(value: Any) -> bool:
    """Return True for ints that are not bools (bool is a subclass of int)."""
    return type(value) is int


def _parse_time_of_day(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("time must be an HH:MM string.")
    if not _TIME_OF_DAY_RE.match(value):
        raise ValueError("time must be an HH:MM string (e.g. 09:00).")
    return value


def _parse_unique_ints(values: Any, minimum: int, maximum: int, label: str) -> list[int]:
    if not isinstance(values, list) or not values:
        raise ValueError(f"{label} must be a nonempty list.")
    result: list[int] = []
    for item in values:
        if not _is_exact_int(item):
            raise ValueError(f"{label} items must be exact integers, not bools.")
        if item < minimum or item > maximum:
            raise ValueError(f"{label} items must be between {minimum} and {maximum}.")
        if item in result:
            raise ValueError(f"{label} must not contain duplicates.")
        result.append(item)
    return result


def _timestamp_parts(value: Any, label: str) -> tuple[datetime, int, int]:
    """Parse an aware instant into whole UTC seconds and nanoseconds without float rounding."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO-8601 string.")
    match = _AWARE_TIMESTAMP.fullmatch(value)
    if not match:
        raise ValueError(f"{label} must be a timezone-aware ISO-8601 timestamp with a whole-second offset.")
    fraction = match.group("fraction") or ""
    if len(fraction) > 9 or (fraction and len(match.group("local").split(":")) != 3):
        raise ValueError(f"{label} must use at most nine fractional-second digits.")
    nanos = int(fraction.ljust(9, "0")) if fraction else 0
    try:
        parsed = datetime.fromisoformat(match.group("local") + match.group("offset").replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("missing timezone")
        utc = parsed.astimezone(timezone.utc)
        seconds = calendar.timegm(utc.utctimetuple())
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a valid aware ISO-8601 timestamp.") from exc
    return utc, seconds, nanos


def _parse_aware_iso(value: Any, label: str) -> str:
    utc, _seconds, nanos = _timestamp_parts(value, label)
    base = utc.replace(microsecond=0).isoformat()[:-6]
    fraction = ("." + f"{nanos:09d}".rstrip("0")) if nanos else ""
    return base + fraction + "+00:00"


def _validate_yearly_month_day(month: Any, day: Any) -> tuple[int, int]:
    if not _is_exact_int(month):
        raise ValueError("yearly month must be an integer between 1 and 12.")
    assert isinstance(month, int)
    if not 1 <= month <= 12:
        raise ValueError("yearly month must be an integer between 1 and 12.")
    if not _is_exact_int(day):
        raise ValueError("yearly day must be an integer between 1 and 31.")
    assert isinstance(day, int)
    if not 1 <= day <= 31:
        raise ValueError("yearly day must be an integer between 1 and 31.")
    try:
        date(_LEAP_REFERENCE_YEAR, month, day)
    except ValueError as exc:
        raise ValueError(f"yearly month/day {month}/{day} is not a valid calendar date.") from exc
    return month, day


def normalize_trigger(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a trigger spec into a frequency-based dict."""
    frequency = spec.get("frequency")
    if not isinstance(frequency, str) or frequency not in SUPPORTED_FREQUENCIES:
        raise ValueError(
            "frequency is required and must be one of: daily, weekly, hourly, monthly, yearly, once."
        )

    allowed = FREQUENCY_TRIGGER_KEYS[frequency]
    for key in spec:
        if key in COMMON_SPEC_KEYS or key in NON_TRIGGER_SPEC_KEYS or key == "frequency":
            continue
        if key not in allowed:
            raise ValueError(f"Trigger key {key!r} is not applicable to frequency {frequency!r}.")

    trigger: dict[str, Any] = {"frequency": frequency}
    if frequency in {"daily", "weekly", "monthly", "yearly"}:
        time_value = spec.get("time")
        if not isinstance(time_value, str) or not _TIME_OF_DAY_RE.match(time_value):
            raise ValueError("time must be an HH:MM string (e.g. 09:00).")
        trigger["time"] = time_value

        window = spec.get("window")
        if window is not None:
            if window not in SUPPORTED_WINDOWS:
                raise ValueError("window must be one of: overnight, daytime, evening.")
            trigger["window"] = window

        if frequency == "weekly":
            trigger["weekdays"] = sorted(_parse_unique_ints(spec.get("weekdays"), 1, 7, "weekdays"))
        elif frequency == "monthly":
            trigger["days_of_month"] = sorted(_parse_unique_ints(spec.get("days_of_month"), 1, 31, "days_of_month"))
        elif frequency == "yearly":
            month, day = _validate_yearly_month_day(spec.get("month"), spec.get("day"))
            trigger["month"] = month
            trigger["day"] = day
    elif frequency == "hourly":
        minute = spec.get("minute")
        if not _is_exact_int(minute):
            raise ValueError("hourly minute must be an exact integer between 0 and 59.")
        assert isinstance(minute, int)
        if not 0 <= minute <= 59:
            raise ValueError("hourly minute must be an exact integer between 0 and 59.")
        trigger["minute"] = minute
    elif frequency == "once":
        trigger["at"] = _parse_aware_iso(spec.get("at"), "at")
    return trigger


def validate_create_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete create spec and return normalized fields."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be a dictionary.")

    unknown_keys = set(spec) - CREATE_SPEC_KEYS
    if unknown_keys:
        raise ValueError(f"Unknown create spec keys: {sorted(unknown_keys)}.")

    title = spec.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be nonblank.")
    if len(title) > MAX_SCHEDULE_TITLE_LENGTH:
        raise ValueError(f"title must not exceed {MAX_SCHEDULE_TITLE_LENGTH} characters.")

    instructions = spec.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise ValueError("instructions must be nonblank.")
    if len(instructions) > MAX_SCHEDULE_INSTRUCTIONS_LENGTH:
        raise ValueError(f"instructions must not exceed {MAX_SCHEDULE_INSTRUCTIONS_LENGTH} characters.")

    timezone_value = spec.get("timezone")
    if not isinstance(timezone_value, str) or not timezone_value:
        raise ValueError("timezone is required.")
    try:
        import zoneinfo

        zoneinfo.ZoneInfo(timezone_value)
    except Exception as exc:
        raise ValueError(f"timezone {timezone_value!r} is not a valid IANA timezone.") from exc

    trigger = normalize_trigger(spec)

    starts_at_raw: Any = spec.get("starts_at")
    ends_at_raw: Any = spec.get("ends_at")
    starts_at: str | None = _parse_aware_iso(starts_at_raw, "starts_at") if starts_at_raw is not None else None
    ends_at: str | None = _parse_aware_iso(ends_at_raw, "ends_at") if ends_at_raw is not None else None
    if (
        starts_at is not None
        and ends_at is not None
        and _timestamp_parts(ends_at, "ends_at")[1:] <= _timestamp_parts(starts_at, "starts_at")[1:]
    ):
        raise ValueError("ends_at must be after starts_at.")

    return {
        "title": title.strip(),
        "instructions": instructions.strip(),
        "timezone": timezone_value,
        "trigger": trigger,
        "starts_at": starts_at,
        "ends_at": ends_at,
    }


def build_update_spec(before: TaskSchedule, patch: dict[str, Any]) -> dict[str, Any]:
    """Build a full update spec from the before schedule and a partial patch."""
    before_trigger = dict(before.trigger or {})
    before_frequency = before_trigger.get("frequency")

    new_frequency = patch.get("frequency", before_frequency)
    if not isinstance(new_frequency, str) or new_frequency not in SUPPORTED_FREQUENCIES:
        raise ValueError("frequency must be one of: daily, weekly, hourly, monthly, yearly, once.")

    if new_frequency == before_frequency:
        trigger_args = {k: v for k, v in before_trigger.items() if k != "frequency"}
    else:
        trigger_args = {}

    for key in ("time", "weekdays", "days_of_month", "month", "day", "minute", "at", "window"):
        if key in patch:
            value = patch[key]
            if key == "window" and value is None:
                trigger_args.pop("window", None)
            else:
                trigger_args[key] = value

    return {
        "title": patch.get("title", before.title),
        "instructions": patch.get("instructions", before.instructions),
        "timezone": patch.get("timezone", before.timezone),
        "frequency": new_frequency,
        **trigger_args,
        "starts_at": patch.get("starts_at", before.starts_at),
        "ends_at": patch.get("ends_at", before.ends_at),
    }


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """Return ``text`` truncated to at most ``limit`` characters."""
    if len(text) <= limit:
        return text, False
    keep = max(0, limit - len(_TRUNCATION_INDICATOR))
    return text[:keep] + _TRUNCATION_INDICATOR, True
