"""Tests for task_schedules modularization and facade re-exports."""

from __future__ import annotations

import src.services.task_schedules as facade
from src.services import task_schedules_models as models
from src.services import task_schedules_parsing as parsing
from src.services.task_schedules import (
    CLIENT_INITIALIZER_DEADLINE,
    TaskScheduleDependencies,
    TaskScheduleService,
    _PATCH_KEYS,
    _is_exact_status,
)


def test_facade_reexports_models_and_constants() -> None:
    assert TaskScheduleDependencies is models.TaskScheduleDependencies
    assert _PATCH_KEYS is models._PATCH_KEYS
    assert CLIENT_INITIALIZER_DEADLINE == models.CLIENT_INITIALIZER_DEADLINE
    assert facade.TaskScheduleService is TaskScheduleService


def test_parsing_helpers_match_facade_contracts() -> None:
    assert _is_exact_status is parsing.is_exact_status
    assert parsing.is_valid_schedule_id("sched-1")
    assert not parsing.is_valid_schedule_id("")
    assert parsing.is_valid_limit(10)
    assert not parsing.is_valid_limit(0)
    assert parsing.is_valid_offset(0)
    assert not parsing.is_valid_offset(-1)
    assert parsing.is_valid_max_chars(100)
    assert not parsing.is_valid_max_chars(True)
