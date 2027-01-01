"""Read and mutate exact Gemini Web Task (Remy goal) metadata.

The service validates every request before touching transport or client state,
guards account identity across each await, fresh-reads task metadata before
and after the deletion, sends the deletion at most once, and claims deletion
success only when an independent fresh read-back proves the task is absent.
Transport and identity callbacks are injected; Root connects them to observed
contracts (such as DeleteRemyGoal). No ordinary chat deletion is performed
and no mutation is ever replayed automatically.

List and get are fresh reads and never read conversation text. Task status
meaning is partial: verified statuses 3/4/5 mean completed/failed/input-required;
other values remain unknown and the upstream integer is preserved. Activity
and schedules use separate, evidence-backed contracts.
"""

from __future__ import annotations

import asyncio as asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    is_valid_remote_chat_id,
    result_from_exception,
)
from gemini_web_core.domain.web_tasks import (
    DEFAULT_TASK_GET_CHARS,
    DEFAULT_TASK_LIST_LIMIT,
    MAX_TASK_DESCRIPTION_PREVIEW,
    MAX_TASK_GET_CHARS,
    STATUS_ABSENT,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
    STATUS_INVALID_REQUEST,
    STATUS_READ_ERROR,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TaskMetadataField,
    WebTask,
    WebTaskGetData,
    WebTaskPage,
    WebTaskSummary,
    truncate_text,
)
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.deadlines import await_before_deadline as await_before_deadline
from .web_tasks_mutations import _WebTaskMutationsMixin

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WebTaskDependencies:
    """Injectable transport and account callbacks; Root connects observed contracts."""

    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    list_tasks: Callable[[Any, int, str | None], Awaitable[WebTaskPage[WebTask]]]
    get_task: Callable[[Any, str], Awaitable[WebTask | None]]
    delete_task: Callable[[Any, str], Awaitable[Any]]
    account_key_provider: Callable[[], str | None] = current_account_key
    readback_delays: tuple[float, ...] = ()
    update_metadata: Callable[[Any, str, TaskMetadataField, str | bool], Awaitable[None]] | None = None


class WebTaskService(_WebTaskMutationsMixin):
    """Fresh Task metadata reads and independently verified mutations."""

    def __init__(self, dependencies: WebTaskDependencies) -> None:
        delays = dependencies.readback_delays
        if (
            not isinstance(delays, tuple)
            or len(delays) > 5
            or any(
                type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 5
                for value in delays
            )
        ):
            raise ValueError("Invalid Task deletion read-back delays.")
        self._dependencies = dependencies

    # ------------------------------------------------------------------ list

    async def list_tasks(
        self, limit: int = DEFAULT_TASK_LIST_LIMIT, page_token: str | None = None
    ) -> DomainResult[WebTaskPage[WebTaskSummary]]:
        rejection = self._reject_invalid_list(limit, page_token)
        if rejection is not None:
            return rejection

        client, owner, init_failure = await self._initialize_fenced_client(
            on_exception=lambda exc: result_from_exception(
                exc, logger=_logger, operation="web_tasks.initialize_client"
            ),
            on_missing_account=lambda: self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before tasks can be listed.",
                STATUS_ACCOUNT_REQUIRED,
            ),
            on_mismatch=lambda: self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no tasks were read.",
                STATUS_ACCOUNT_MISMATCH,
            ),
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        try:
            page = await self._dependencies.list_tasks(client, limit, page_token)
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="web_tasks.list_tasks"
            )
        # Fence the account before trusting the upstream page.
        if self._account_identity() != owner:
            return self._list_failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading tasks; the page is not trusted.",
                STATUS_ACCOUNT_MISMATCH,
            )

        summaries: list[WebTaskSummary] = []
        for task in page.items:
            if not is_valid_remote_chat_id(task.chat_id):
                return DomainResult.failure(
                    DomainErrorCode.VERIFICATION_FAILED,
                    "A listed task has a malformed chat identity; the page is not trusted.",
                    verification_status=STATUS_READ_ERROR,
                    details={"service": "web_tasks", "operation": "list_tasks"},
                )
            summaries.append(self._to_summary(task))

        warnings = (
            (
                DomainWarning(
                    code="unaddressable_task_goals",
                    message="Some Task entries lack a supported conversation ID.",
                ),
            )
            if page.unaddressable_count
            else ()
        )
        return DomainResult.success(
            WebTaskPage(
                items=tuple(summaries),
                next_page_token=page.next_page_token,
                unaddressable_count=page.unaddressable_count,
            ),
            operation_state=OperationState.PARTIAL if warnings else OperationState.COMPLETED,
            verification_status="partial_task_page" if warnings else STATUS_VERIFIED,
            warnings=warnings,
            details={"service": "web_tasks", "operation": "list_tasks"},
        )

    # ------------------------------------------------------------------ get

    async def get_task(
        self, chat_id: str, max_chars: int = DEFAULT_TASK_GET_CHARS
    ) -> DomainResult[WebTaskGetData]:
        rejection = self._reject_invalid_get(chat_id, max_chars)
        if rejection is not None:
            return rejection

        client, owner, init_failure = await self._initialize_fenced_client(
            on_exception=lambda exc: result_from_exception(
                exc, logger=_logger, operation="web_tasks.initialize_client"
            ),
            on_missing_account=lambda: self._get_failure(
                chat_id,
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a task can be read.",
                STATUS_ACCOUNT_REQUIRED,
            ),
            on_mismatch=lambda: self._get_failure(
                chat_id,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no task was read.",
                STATUS_ACCOUNT_MISMATCH,
            ),
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        try:
            task = await self._dependencies.get_task(client, chat_id)
        except Exception as exc:
            return result_from_exception(
                exc, logger=_logger, operation="web_tasks.get_task"
            )
        # Fence the account before trusting the fetched task: a switch during
        # a None-returning read is an account mismatch, not trusted absence.
        if self._account_identity() != owner:
            return self._get_failure(
                chat_id,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the task; it is not trusted.",
                STATUS_ACCOUNT_MISMATCH,
            )

        if task is None:
            # Authoritative absence: the task is not visible to this account.
            return DomainResult.failure(
                DomainErrorCode.SESSION_NOT_FOUND,
                f"The task {chat_id} is not visible to this account.",
                verification_status=STATUS_ABSENT,
                details={
                    "service": "web_tasks",
                    "operation": "get_task",
                    "chat_id": chat_id,
                },
            )

        if task.chat_id != chat_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The fetched task identifies a different chat; no task data is returned.",
                verification_status=STATUS_WRONG_IDENTITY,
                details={
                    "service": "web_tasks",
                    "operation": "get_task",
                    "chat_id": chat_id,
                },
            )

        description, description_truncated = self._truncate_description(
            task.description, max_chars
        )
        return DomainResult.success(
            WebTaskGetData(
                chat_id=task.chat_id,
                description=description,
                description_truncated=description_truncated,
                upstream_status=task.upstream_status,
                is_pinned=task.is_pinned,
                created_at=task.created_at,
                updated_at=task.updated_at,
            ),
            verification_status=STATUS_VERIFIED,
            details={"service": "web_tasks", "operation": "get_task", "chat_id": chat_id},
        )

    # ------------------------------------------------------------- helpers

    def _account_identity(self) -> str | None:
        try:
            return self._dependencies.account_key_provider()
        except Exception:
            return None

    async def _initialize_fenced_client(
        self,
        *,
        on_exception: Callable[[Exception], DomainResult[Any]],
        on_missing_account: Callable[[], DomainResult[Any]],
        on_mismatch: Callable[[], DomainResult[Any]],
    ) -> tuple[Any, str | None, DomainResult[Any] | None]:
        """Initialize the client and verify that account identity is present and unchanged."""
        original_owner = self._account_identity()
        try:
            await self._dependencies.client_initializer()
            client = self._dependencies.client_provider()
        except Exception as exc:
            return None, None, on_exception(exc)
        owner = self._account_identity()
        if not owner:
            return None, None, on_missing_account()
        if original_owner is not None and original_owner != owner:
            return None, None, on_mismatch()
        return client, owner, None

    @staticmethod
    def _valid_limit(value: Any) -> bool:
        return type(value) is int and 1 <= value <= 100

    @staticmethod
    def _valid_page_token(value: Any) -> bool:
        return value is None or (isinstance(value, str) and len(value) <= 4096)

    @staticmethod
    def _valid_max_chars(value: Any) -> bool:
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 1 <= value <= MAX_TASK_GET_CHARS
        )

    def _reject_invalid_list(
        self, limit: int, page_token: str | None
    ) -> DomainResult[WebTaskPage] | None:
        if not self._valid_limit(limit):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "limit must be an integer between 1 and 100.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "web_tasks", "operation": "list_tasks"},
            )
        if not self._valid_page_token(page_token):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "page_token must be a string or None.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "web_tasks", "operation": "list_tasks"},
            )
        return None

    def _reject_invalid_get(
        self, chat_id: str, max_chars: int
    ) -> DomainResult[WebTaskGetData] | None:
        if not is_valid_remote_chat_id(chat_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "chat_id must be a Gemini Web chat identifier starting with c_.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "web_tasks", "operation": "get_task"},
            )
        if not self._valid_max_chars(max_chars):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                f"max_chars must be an integer between 1 and {MAX_TASK_GET_CHARS}.",
                verification_status=STATUS_INVALID_REQUEST,
                details={"service": "web_tasks", "operation": "get_task"},
            )
        return None

    @staticmethod
    def _truncate_description(
        description: str | None, max_chars: int
    ) -> tuple[str | None, bool]:
        if description is None:
            return None, False
        return truncate_text(description, max_chars)

    @staticmethod
    def _to_summary(task: WebTask) -> WebTaskSummary:
        description = task.description or ""
        preview, truncated = truncate_text(description, MAX_TASK_DESCRIPTION_PREVIEW)
        return WebTaskSummary(
            chat_id=task.chat_id,
            description_preview=preview,
            description_truncated=truncated,
            upstream_status=task.upstream_status,
            is_pinned=task.is_pinned,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )

    def _list_failure(
        self, code: DomainErrorCode, message: str, status: str
    ) -> DomainResult[WebTaskPage]:
        return DomainResult.failure(
            code,
            message,
            verification_status=status,
            details={"service": "web_tasks", "operation": "list_tasks"},
        )

    def _get_failure(
        self, chat_id: str, code: DomainErrorCode, message: str, status: str
    ) -> DomainResult[WebTaskGetData]:
        return DomainResult.failure(
            code,
            message,
            verification_status=status,
            details={"service": "web_tasks", "operation": "get_task", "chat_id": chat_id},
        )


__all__ = ["WebTaskDependencies", "WebTaskService"]
