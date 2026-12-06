"""Verification, approval, and helper methods for WebTaskService."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    is_valid_remote_chat_id,
    result_from_exception,
)
from ..domain.web_tasks import (
    DEFAULT_TASK_GET_CHARS,
    DEFAULT_TASK_LIST_LIMIT,
    MAX_TASK_DESCRIPTION_PREVIEW,
    MAX_TASK_GET_CHARS,
    MAX_TASK_TITLE_LENGTH,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
    STATUS_ABSENT,
    STATUS_INVALID_REQUEST,
    STATUS_NO_OP,
    STATUS_READ_ERROR,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    STATUS_WRONG_IDENTITY,
    TaskMetadataAction,
    TaskMetadataField,
    WebTask,
    WebTaskDeleteData,
    WebTaskGetData,
    WebTaskMetadataUpdateData,
    WebTaskPage,
    WebTaskSummary,
    truncate_text,
)
from ..infrastructure.account_identity import current_account_key
from .deadlines import await_before_deadline

_logger = logging.getLogger(__name__)




class _WebTaskHelpersMixin:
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

    def _delete_failure(
        self,
        chat_id: str,
        data: WebTaskDeleteData,
        code: DomainErrorCode,
        message: str,
        status: str,
    ) -> DomainResult[WebTaskDeleteData]:
        if status == STATUS_ACCOUNT_MISMATCH:
            data = replace(data, pre_read_task=None, post_read_task=None)
        return DomainResult.failure(
            code,
            message,
            verification_status=status,
            data=data,
            details={"service": "web_tasks", "operation": "delete_task", "chat_id": chat_id},
        )

__all__ = ['_WebTaskHelpersMixin']
