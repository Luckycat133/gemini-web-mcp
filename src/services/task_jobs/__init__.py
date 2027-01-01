"""Background task job execution, recovery, and readback."""

from __future__ import annotations

import asyncio as asyncio
import inspect as inspect
import logging as logging
from pathlib import Path as Path
from typing import Any as Any
from gemini_web_core.constants import is_generation_failure_reply as is_generation_failure_reply
from ...domain import DomainErrorCode as DomainErrorCode
from ...domain import DomainResult as DomainResult
from ...domain import DomainWarning as DomainWarning
from ...domain import OperationState as OperationState
from ...domain import result_from_exception as result_from_exception
from gemini_web_core.domain.web_tasks import TASK_STATUS_FAILED as TASK_STATUS_FAILED
from gemini_web_core.domain.web_tasks import TASK_STATUS_INPUT_REQUIRED as TASK_STATUS_INPUT_REQUIRED
from gemini_web_core.infrastructure.account_identity import operation_account_matches as operation_account_matches
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS as RETENTION_SECONDS
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames as observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline as await_before_deadline
from gemini_web_core.services.model_policy import ModelPolicyError as ModelPolicyError
from gemini_web_core.services.model_policy import model_policy_scope as model_policy_scope
from gemini_web_core.services.model_policy import model_selection_from_response as model_selection_from_response
from ..notebooklm import resolve_notebook_context as resolve_notebook_context  # type: ignore[import-not-found]
from gemini_web_core.services.web_context_transport import fetch_recent_task_turns as fetch_recent_task_turns
from gemini_web_core.services.web_context_transport import fetch_task_metadata as fetch_task_metadata
from gemini_web_core.services.web_context_transport import fetch_task_file_cards as fetch_task_file_cards
from gemini_web_core.services.web_context_transport import fetch_workflow_turn as fetch_workflow_turn
from gemini_web_core.services.web_context_transport import refresh_task_schedule_guard as refresh_task_schedule_guard
from ..task_result_storage import TaskResultUnavailable as TaskResultUnavailable
from ..task_result_storage import load_task_files as load_task_files
from ..task_result_storage import load_task_result as load_task_result
from ..task_result_storage import save_task_result as save_task_result
from ..task_file_artifacts import save_task_file as save_task_file
from ..task_inputs import auto_approve_task_input as auto_approve_task_input
from ..task_inputs import task_auto_approve_enabled as task_auto_approve_enabled
from ..task_inputs import input_handle as _input_id  # noqa: F401
from .support import TASK_INIT_TIMEOUT_SECONDS as TASK_INIT_TIMEOUT_SECONDS
from .support import TASK_READBACK_TIMEOUT_SECONDS as TASK_READBACK_TIMEOUT_SECONDS
from .support import TASK_IN_PROGRESS_CLEANUP_SECONDS as TASK_IN_PROGRESS_CLEANUP_SECONDS
from .support import TASK_ANSWER_MAX_CHARS as TASK_ANSWER_MAX_CHARS
from .support import TASK_COMPLETED_STATUS as TASK_COMPLETED_STATUS
from .support import _TASK_SETUP_OBSERVED_STATUS as _TASK_SETUP_OBSERVED_STATUS
from .support import _TASK_TERMINAL_STATES as _TASK_TERMINAL_STATES
from .support import _TASK_CLEANUP_REMOVED as _TASK_CLEANUP_REMOVED
from .support import _LostTaskLease as _LostTaskLease
from .support import _task_unknown as _task_unknown
from .support import _task_input_rejected as _task_input_rejected
from .support import _task_response_identity as _task_response_identity
from .support import _checkpoint_task as _checkpoint_task
from .support import _optional_scope as _optional_scope
from .support import _task_account_mismatch as _task_account_mismatch
from .support import _partial_saved_answer as _partial_saved_answer
from .support import _unverified_task_output as _unverified_task_output
from .support import _revalidate_task_output as _revalidate_task_output
from .support import _setup_app_name as _setup_app_name
from .support import _native_task_url as _native_task_url
from .support import _task_read_result as _task_read_result
from .support import _bound_answer as _bound_answer
from .support import _read_exact_answer as _read_exact_answer
from .support import _finish_saved_task_cleanup as _finish_saved_task_cleanup
from .execution import execute_task_job as execute_task_job
from .execution import recover_task_job as recover_task_job
from .readback import read_task_operation as read_task_operation
from .support import annotations as annotations
from .support import nullcontext as nullcontext
from .support import quote as quote
from .support import CleanupObservation as CleanupObservation
from .support import CleanupState as CleanupState
from .support import OperationReadData as OperationReadData
from .support import operation_failure_code as operation_failure_code
from .support import response_chat_id as response_chat_id
from .support import logger as logger

__all__ = [
    "TASK_ANSWER_MAX_CHARS",
    "TASK_COMPLETED_STATUS",
    "TASK_INIT_TIMEOUT_SECONDS",
    "TASK_IN_PROGRESS_CLEANUP_SECONDS",
    "TASK_READBACK_TIMEOUT_SECONDS",
    "execute_task_job",
    "read_task_operation",
    "recover_task_job",
    "save_task_result",
]
