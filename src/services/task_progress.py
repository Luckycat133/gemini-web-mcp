"""Read bounded Task activity for an explicitly identified turn."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from urllib.parse import quote

from gemini_web_core.domain.results import DomainErrorCode, DomainResult, OperationState
from gemini_web_core.domain.task_progress import TaskActivity, TaskPendingApproval, TaskProgress
from gemini_web_core.infrastructure.task_progress import (
    MAX_ACTIVITIES as MAX_ACTIVITIES,
    MAX_DEPTH, MAX_LABEL_CHARS,
    parse_task_progress as parse_task_progress,
)
from gemini_web_core.services.web_task_approvals import pending_web_task_card

from .task_read_evidence import (
    TASK_READ_TIMEOUT, TaskReadError, TaskReadScope, begin_task_read, evidence_error,
    valid_task_identity, valid_timeout,
)


def _verified_progress(value: Any, chat_id: str, rid: str, rcid: str) -> TaskProgress:
    if not isinstance(value, TaskProgress):
        raise evidence_error()
    activities, verification, truncated = value.activities, value.verification, value.truncated
    if ((value.chat_id, value.response_id, value.candidate_id) != (chat_id, rid, rcid)
            or verification != "exact_candidate_observed" or type(truncated) is not bool
            or not isinstance(activities, tuple) or len(activities) > MAX_ACTIVITIES
            or value.pending_approval is not None):
        raise evidence_error()
    observed = []
    for item in activities:
        if not isinstance(item, TaskActivity):
            raise evidence_error()
        label, tool, output, sources, depth, status = (
            item.label, item.tool_name, item.output_node_count, item.source_count, item.depth, item.status,
        )
        if (status != "unknown"
                or any(text is not None and (not isinstance(text, str) or len(text) > MAX_LABEL_CHARS)
                       for text in (label, tool))
                or any(type(count) is not int or not 0 <= count <= 2**53 - 1 for count in (output, sources))
                or type(depth) is not int or not 0 <= depth <= MAX_DEPTH):
            raise evidence_error()
        observed.append(TaskActivity(label, tool, output, sources, depth, status))
    return TaskProgress(chat_id, rid, rcid, tuple(observed), verification, truncated)


def _approval_summary(card: Any, chat_id: str, rid: str, rcid: str) -> TaskPendingApproval:
    # Recognition, eligibility, state labels and native routing remain core
    # decisions. Publish only that exact recognized card's public summary.
    if (card.chat_id, card.response_id, card.candidate_id) != (chat_id, rid, rcid):
        raise evidence_error()
    summary = card.summary
    expected_url = "https://gemini.google.com/app/" + quote(chat_id.removeprefix("c_"), safe="")
    if not isinstance(summary, TaskPendingApproval):
        raise evidence_error()
    kind, action, state, url = summary.kind, summary.action, summary.state, summary.url
    if (url != expected_url or any(not isinstance(text, str) or not 0 < len(text) <= MAX_LABEL_CHARS
                                  or not text.isprintable() for text in (kind, action, state))):
        raise evidence_error()
    return TaskPendingApproval(kind, action, state, url)


class TaskProgressService:
    """Injected reads never initiate or resume generation."""

    def __init__(self, initializer: Callable[[], Awaitable[Any]],
                 read_exact: Callable[[str, str], Awaitable[Any]],
                 read_latest: Callable[[str], Awaitable[Any]],
                 account_key: Callable[[], str | None], *, timeout_seconds: float = TASK_READ_TIMEOUT,
                 client_provider: Callable[[], Any] | None = None):
        if not valid_timeout(timeout_seconds):
            raise ValueError("Timeout must be positive and finite.")
        self.initializer, self.read_exact, self.read_latest = initializer, read_exact, read_latest
        self.account_key, self.client_provider = account_key, client_provider
        self.timeout_seconds = timeout_seconds

    async def read_exact_turn(self, chat_id: str, response_id: str, candidate_id: str) -> DomainResult[TaskProgress]:
        if (not valid_task_identity(chat_id) or not valid_task_identity(response_id, "r_")
                or not valid_task_identity(candidate_id, "rc_")):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Exact Task identity required.")
        return await self._read(chat_id, response_id, candidate_id)

    async def read_latest_task(self, chat_id: str) -> DomainResult[TaskProgress]:
        if not valid_task_identity(chat_id):
            return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Task identity required.")
        return await self._read(chat_id, None, None)

    @staticmethod
    def _failure(error: Exception, scope: TaskReadScope | None) -> DomainResult[TaskProgress]:
        if scope is not None:
            try:
                scope.check()
            except Exception as changed:
                error = changed
        if isinstance(error, TaskReadError):
            # Retain the original progress API's account-unavailable code.
            code = (DomainErrorCode.CAPABILITY_UNAVAILABLE if error.code == DomainErrorCode.AUTH_REQUIRED else error.code)
            return DomainResult.failure(code, str(error), verification_status=error.verification)
        if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
            return DomainResult.failure(DomainErrorCode.TIMED_OUT, "Task progress read timed out.")
        return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Task progress read could not be verified.")

    async def _read(self, chat_id: str, response_id: str | None,
                    candidate_id: str | None) -> DomainResult[TaskProgress]:
        scope: TaskReadScope | None = None
        try:
            contracts = (
                ("tasks.get", {"chat_id": chat_id}),
                ("tasks.progress_turn", {"chat_id": chat_id, "rid": response_id}) if response_id is not None else
                ("tasks.progress_latest", {"chat_id": chat_id, "limit": 1}),
            )
            scope = await begin_task_read(self.initializer, self.account_key, self.client_provider,
                                          init_timeout=self.timeout_seconds, read_timeout=self.timeout_seconds,
                                          contracts=contracts)
            payload = (await scope.invoke(self.read_exact, chat_id, response_id) if response_id is not None else
                       await scope.invoke(self.read_latest, chat_id))
            if not isinstance(payload, dict) or payload.get("chat_id") != chat_id:
                raise evidence_error()
            if response_id is None and payload.get("latest_verified") is not True:
                raise evidence_error()
            rid = payload.get("response_id")
            candidate = payload.get("candidate")
            rcid = candidate[0] if isinstance(candidate, list) and candidate else None
            if (not valid_task_identity(rid, "r_") or not valid_task_identity(rcid, "rc_")
                    or response_id is not None and rid != response_id
                    or candidate_id is not None and rcid != candidate_id):
                raise evidence_error(wrong_identity=True)
            try:
                progress = parse_task_progress(candidate, chat_id=chat_id, response_id=rid, candidate_id=rcid)
            except ValueError:
                scope.check()
                return DomainResult.failure(DomainErrorCode.UPSTREAM_CHANGED, "Task progress shape changed.")
            if progress is not None:
                progress = _verified_progress(progress, chat_id, rid, rcid)
            approval = pending_web_task_card(payload) if response_id is None else None
            if approval is not None:
                summary = _approval_summary(approval, chat_id, rid, rcid)
                progress = (replace(progress, pending_approval=summary) if progress is not None else
                            TaskProgress(chat_id, rid, rcid, (), "pending_approval_observed", pending_approval=summary))
            scope.check()
            if progress is None:
                return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Task progress was not observed.",
                                            verification_status="task_progress_not_observed")
            return DomainResult.success(progress, operation_state=OperationState.PARTIAL,
                                        verification_status=progress.verification)
        except Exception as error:
            return self._failure(error, scope)
        finally:
            if scope is not None:
                scope.close()
