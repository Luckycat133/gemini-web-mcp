"""Mutation methods (update_task, delete_task) for WebTaskService."""

from __future__ import annotations

import asyncio as _asyncio
import logging
import sys
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    is_valid_remote_chat_id,
    result_from_exception,
)
from gemini_web_core.domain.web_tasks import (
    MAX_TASK_TITLE_LENGTH,
    STATUS_ABSENT,
    STATUS_ACCOUNT_MISMATCH,
    STATUS_ACCOUNT_REQUIRED,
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
    WebTaskMetadataUpdateData,
)
from gemini_web_core.services.deadlines import await_before_deadline as _await_before_deadline

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .web_tasks import WebTaskDependencies


def _facade_asyncio() -> Any:
    mod = sys.modules.get("src.services.web_tasks")
    return getattr(mod, "asyncio", _asyncio) if mod is not None else _asyncio


def _facade_await_before_deadline() -> Any:
    mod = sys.modules.get("src.services.web_tasks")
    return getattr(mod, "await_before_deadline", _await_before_deadline) if mod is not None else _await_before_deadline


class _WebTaskMutationsMixin:
    _dependencies: WebTaskDependencies

    if TYPE_CHECKING:
        def _account_identity(self) -> str | None:
            raise NotImplementedError

        async def _initialize_fenced_client(
            self,
            *,
            on_exception: Callable[[Exception], DomainResult[Any]],
            on_missing_account: Callable[[], DomainResult[Any]],
            on_mismatch: Callable[[], DomainResult[Any]],
        ) -> tuple[Any, str | None, DomainResult[Any] | None]:
            raise NotImplementedError

    async def update_task(
        self,
        action: TaskMetadataAction,
        chat_id: str,
        title: str | None = None,
    ) -> DomainResult[WebTaskMetadataUpdateData]:
        data = WebTaskMetadataUpdateData(action, chat_id)
        details = {"service": "web_tasks", "operation": "update_task", "action": action}

        def failure(code: DomainErrorCode, message: str, status: str) -> DomainResult[WebTaskMetadataUpdateData]:
            return DomainResult.failure(code, message, data=data, verification_status=status, details=details)

        if action not in ("rename", "pin", "unpin") or not is_valid_remote_chat_id(chat_id):
            return failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "Provide a supported action and exact Task chat_id.",
                STATUS_INVALID_REQUEST,
            )
        field: TaskMetadataField = "pinned"
        value: str | bool = action == "pin"
        if action == "rename":
            normalized = title.strip() if isinstance(title, str) else ""
            if not normalized or len(normalized) > MAX_TASK_TITLE_LENGTH:
                return failure(
                    DomainErrorCode.INVALID_ARGUMENT,
                    f"Provide a nonblank title of at most {MAX_TASK_TITLE_LENGTH} characters.",
                    STATUS_INVALID_REQUEST,
                )
            field, value = "description", normalized
        elif title is not None:
            return failure(DomainErrorCode.INVALID_ARGUMENT, "title is only valid for rename.", STATUS_INVALID_REQUEST)

        update = self._dependencies.update_metadata
        if update is None:
            return failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Task metadata updates are unavailable.",
                STATUS_UNVERIFIED,
            )

        def matches(task: WebTask) -> bool:
            observed = task.description if field == "description" else task.is_pinned
            return type(observed) is type(value) and observed == value

        def success(changed: bool) -> DomainResult[WebTaskMetadataUpdateData]:
            return DomainResult.success(
                replace(
                    data,
                    changed=changed,
                    verified=True,
                    description=value if isinstance(value, str) else None,
                    is_pinned=value if isinstance(value, bool) else None,
                ),
                verification_status=STATUS_VERIFIED if changed else STATUS_NO_OP,
                details=details,
            )

        def account_mismatch() -> DomainResult[WebTaskMetadataUpdateData]:
            return failure(
                DomainErrorCode.AUTH_REQUIRED,
                "The Task account changed. The result is unverified.",
                STATUS_ACCOUNT_MISMATCH,
            )

        client, owner, init_failure = await self._initialize_fenced_client(
            on_exception=lambda exc: replace(
                result_from_exception(exc, logger=_logger, operation="web_tasks.initialize_client"),
                data=data,
            ),
            on_missing_account=lambda: failure(
                DomainErrorCode.AUTH_REQUIRED,
                "An account is required for Task metadata updates.",
                STATUS_ACCOUNT_REQUIRED,
            ),
            on_mismatch=account_mismatch,
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        await_deadline = _facade_await_before_deadline()
        try:
            before = await await_deadline(self._dependencies.get_task(client, chat_id), timeout=30)
        except Exception:
            if self._account_identity() != owner:
                return account_mismatch()
            return failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "Task metadata could not be read before the update.",
                STATUS_READ_ERROR,
            )
        if self._account_identity() != owner:
            return account_mismatch()
        if before is None:
            return failure(DomainErrorCode.SESSION_NOT_FOUND, "The Task is absent from this account.", STATUS_ABSENT)
        if before.chat_id != chat_id:
            return failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read returned a different Task.",
                STATUS_WRONG_IDENTITY,
            )
        if matches(before):
            return success(False)

        from gemini_web_core.thinking_client import mutation_scope

        try:
            with mutation_scope(owner=owner, account_key_provider=self._account_identity):
                data = replace(data, changed=None, mutation_sent=None)
                await await_deadline(update(client, chat_id, field, value), timeout=30)
                data = replace(data, mutation_sent=True)
        except Exception:
            if data.mutation_sent is False:
                return account_mismatch()
            # The outcome may have been applied. Only independent reads can verify it.

        asyncio_mod = _facade_asyncio()
        for delay in (0, *self._dependencies.readback_delays):
            if delay:
                await asyncio_mod.sleep(delay)
            if self._account_identity() != owner:
                return account_mismatch()
            try:
                observed = await await_deadline(self._dependencies.get_task(client, chat_id), timeout=10)
            except Exception:
                if self._account_identity() != owner:
                    return account_mismatch()
                return failure(
                    DomainErrorCode.VERIFICATION_FAILED,
                    "Task metadata read-back failed.",
                    STATUS_READ_ERROR,
                )
            if self._account_identity() != owner:
                return account_mismatch()
            if observed is None:
                return failure(
                    DomainErrorCode.VERIFICATION_FAILED,
                    "The Task was absent on read-back.",
                    STATUS_ABSENT,
                )
            if observed.chat_id != chat_id:
                return failure(
                    DomainErrorCode.VERIFICATION_FAILED,
                    "Read-back returned a different Task.",
                    STATUS_WRONG_IDENTITY,
                )
            if matches(observed):
                return success(True)

        return failure(
            DomainErrorCode.VERIFICATION_FAILED,
            "Read-back did not verify the requested Task field.",
            STATUS_UNVERIFIED,
        )

    async def delete_task(self, chat_id: str) -> DomainResult[WebTaskDeleteData]:
        if not is_valid_remote_chat_id(chat_id):
            return DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT,
                "chat_id must be a Gemini Web chat identifier starting with c_.",
                verification_status=STATUS_INVALID_REQUEST,
                data=WebTaskDeleteData(chat_id=chat_id, changed=False, verified=False),
                details={"service": "web_tasks", "operation": "delete_task"},
            )

        empty_delete = WebTaskDeleteData(chat_id=chat_id, changed=False, verified=False)
        client, owner, init_failure = await self._initialize_fenced_client(
            on_exception=lambda _exc: self._delete_failure(
                chat_id,
                empty_delete,
                DomainErrorCode.INTERNAL_ERROR,
                "The client could not be initialized; no deletion was sent.",
                STATUS_READ_ERROR,
            ),
            on_missing_account=lambda: self._delete_failure(
                chat_id,
                empty_delete,
                DomainErrorCode.AUTH_REQUIRED,
                "Gemini account identity is required before a task can be deleted.",
                STATUS_ACCOUNT_REQUIRED,
            ),
            on_mismatch=lambda: self._delete_failure(
                chat_id,
                empty_delete,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while initializing the client; no deletion was sent.",
                STATUS_ACCOUNT_MISMATCH,
            ),
        )
        if init_failure is not None:
            return init_failure
        assert owner is not None

        # Pre-read the exact task to delete.
        try:
            pre_task = await self._dependencies.get_task(client, chat_id)
        except Exception:
            return self._delete_failure(
                chat_id,
                WebTaskDeleteData(chat_id=chat_id, changed=False, verified=False),
                DomainErrorCode.VERIFICATION_FAILED,
                "The task could not be read before deletion; no deletion was sent.",
                STATUS_READ_ERROR,
            )
        # Fence before trusting a None pre-read: a switch during the read is a
        # mismatch, not trusted absence evidence.
        if self._account_identity() != owner:
            return self._delete_failure(
                chat_id,
                WebTaskDeleteData(chat_id=chat_id, changed=False, verified=False),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed while reading the task; no deletion was sent.",
                STATUS_ACCOUNT_MISMATCH,
            )

        if pre_task is None:
            # Authoritative absence: verified no-op, nothing sent.
            return DomainResult.success(
                WebTaskDeleteData(
                    chat_id=chat_id,
                    changed=False,
                    mutation_sent=False,
                    verified=True,
                ),
                verification_status=STATUS_NO_OP,
                details={
                    "service": "web_tasks",
                    "operation": "delete_task",
                    "chat_id": chat_id,
                },
            )

        if pre_task.chat_id != chat_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The pre-read task identifies a different chat; no deletion was sent.",
                verification_status=STATUS_WRONG_IDENTITY,
                data=WebTaskDeleteData(
                    chat_id=chat_id,
                    changed=False,
                    mutation_sent=False,
                    verified=False,
                    pre_read_task=pre_task,
                ),
                details={
                    "service": "web_tasks",
                    "operation": "delete_task",
                    "chat_id": chat_id,
                },
            )

        if self._account_identity() != owner:
            return self._delete_failure(
                chat_id,
                WebTaskDeleteData(
                    chat_id=chat_id, changed=False, verified=False, pre_read_task=pre_task
                ),
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed before the deletion; the deletion was not sent.",
                STATUS_ACCOUNT_MISMATCH,
            )

        # Send the deletion at most once. A lost response is still a sent
        # deletion: read-back below decides the outcome, with no replay.
        try:
            await self._dependencies.delete_task(client, chat_id)
        except Exception:
            pass

        delete_data = WebTaskDeleteData(
            chat_id=chat_id,
            changed=None,
            mutation_sent=True,
            verified=False,
            pre_read_task=pre_task,
        )

        # Fence the account before trusting the read-back.
        if self._account_identity() != owner:
            return self._delete_failure(
                chat_id,
                delete_data,
                DomainErrorCode.AUTH_REQUIRED,
                "The account changed after the deletion; read-back was not trusted.",
                STATUS_ACCOUNT_MISMATCH,
            )

        # Only the read-back is polled; the mutation above is never repeated.
        asyncio_mod = _facade_asyncio()
        await_deadline = _facade_await_before_deadline()
        post_task: WebTask | None = None
        for delay in (None, *self._dependencies.readback_delays):
            if delay is not None and self._account_identity() != owner:
                return self._delete_failure(
                    chat_id,
                    replace(delete_data, pre_read_task=None, post_read_task=None),
                    DomainErrorCode.AUTH_REQUIRED,
                    "The account changed after the deletion; read-back was not trusted.",
                    STATUS_ACCOUNT_MISMATCH,
                )
            try:
                if delay is not None:
                    await await_deadline(asyncio_mod.sleep(delay), timeout=delay + 1)
                    if self._account_identity() != owner:
                        return self._delete_failure(
                            chat_id,
                            replace(delete_data, pre_read_task=None, post_read_task=None),
                            DomainErrorCode.AUTH_REQUIRED,
                            "The account changed during read-back; no further read was sent.",
                            STATUS_ACCOUNT_MISMATCH,
                        )
                post_task = await await_deadline(self._dependencies.get_task(client, chat_id), timeout=10)
            except Exception:
                if self._account_identity() != owner:
                    return self._delete_failure(
                        chat_id,
                        replace(delete_data, pre_read_task=None, post_read_task=None),
                        DomainErrorCode.AUTH_REQUIRED,
                        "The account changed during read-back; no result was trusted.",
                        STATUS_ACCOUNT_MISMATCH,
                    )
                return self._delete_failure(
                    chat_id,
                    delete_data,
                    DomainErrorCode.VERIFICATION_FAILED,
                    "The post-deletion read-back failed; the deletion is unverified.",
                    STATUS_READ_ERROR,
                )
            if self._account_identity() != owner:
                return self._delete_failure(
                    chat_id,
                    replace(delete_data, pre_read_task=None, post_read_task=None),
                    DomainErrorCode.AUTH_REQUIRED,
                    "The account changed after the deletion; read-back was not trusted.",
                    STATUS_ACCOUNT_MISMATCH,
                )
            if post_task is None or post_task.chat_id != chat_id:
                break

        if post_task is None:
            # Absence proven by an independent fresh read-back.
            return DomainResult.success(
                replace(
                    delete_data,
                    changed=True,
                    verified=True,
                    post_read_task=None,
                ),
                verification_status=STATUS_VERIFIED,
                details={
                    "service": "web_tasks",
                    "operation": "delete_task",
                    "chat_id": chat_id,
                },
            )

        if post_task.chat_id != chat_id:
            return DomainResult.failure(
                DomainErrorCode.VERIFICATION_FAILED,
                "The post-deletion read-back identifies a different chat; the deletion is unverified.",
                verification_status=STATUS_WRONG_IDENTITY,
                data=replace(delete_data, post_read_task=post_task),
                details={
                    "service": "web_tasks",
                    "operation": "delete_task",
                    "chat_id": chat_id,
                },
            )

        # The task is still present: sent but unverified, no automatic replay.
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED,
            "The post-deletion read-back still shows the task; the deletion is unverified.",
            verification_status=STATUS_UNVERIFIED,
            data=replace(delete_data, post_read_task=post_task),
            details={
                "service": "web_tasks",
                "operation": "delete_task",
                "chat_id": chat_id,
            },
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
