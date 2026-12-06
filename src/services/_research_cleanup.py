"""Shared Deep Research application service for assistance surfaces.

The service owns the asynchronous Deep Research start workflow — fresh research
chat, transport model resolution, plan creation with capability-probe recovery,
and start-with-recovery — below the MCP presentation layers. ``start`` never
waits for the final report: it returns a typed
:class:`~src.domain.LongOperationData` handle immediately, and recoverability
rides on the preserved upstream identifiers instead of any connection-local
MCP state. The plan/start orchestration is shared with the compatibility
``gemini_deep_research`` tool through
:func:`run_deep_research_start_phase`, so both surfaces share upstream observation, recovery,
and chat-cleanup scheduling.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

from ..constants import (
    gemini_4_model_family, is_research_refusal_reply, resolve_model_name,
)
from ..domain import (
    CleanupObservation,
    CleanupState,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
    new_operation_id,
    result_from_exception,
)
from ..infrastructure.account_identity import operation_account_matches
from ..infrastructure.response_fields import has_ready_research_report
from ..infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from ..infrastructure.rpc_contracts import execute_contract, get_contract
from ..infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from .cleanup_scope import observe_cleanup_frames
from .deadlines import await_before_deadline, consume_finished_task as consume_finished_task
from .model_policy import model_policy_scope

logger = logging.getLogger(__name__)



class _SafeResearchLogger(logging.Logger):
    """Keep the shared error classifier from logging upstream response previews."""

    def error(self, msg: object, *args: Any, **kwargs: Any) -> None:
        if len(args) >= 4:
            logger.error("Research failed request_id=%s diagnostic_id=%s error_type=%s",
                         args[1], args[2], args[3])
        else:
            logger.error("Research failed")


_safe_failure_logger = _SafeResearchLogger(__name__ + ".safe")


RESEARCH_CLEANUP_SOURCE = "gemini_research"


RESEARCH_DEFERRED_CLEANUP_SECONDS = 1800


class ResearchCleanupPreconditionError(RuntimeError):
    """A research confirmation cannot proceed without durable cleanup evidence."""


class _NativeResearchOutcomeUnknown(RuntimeError):
    """A native Send may have reached Gemini before browser observation failed."""


@dataclass(frozen=True)
class _ResearchPlanRejection:
    metadata: tuple[str, str, str]


class _ResearchPlanRejectedError(RuntimeError):
    """Confirmed upstream refusal of Deep Research plan generation."""

    code = "UPSTREAM_REJECTED"

    def __init__(self, cid: str | None = None, message: str = "Deep Research request was rejected by Gemini.") -> None:
        super().__init__(message)
        self.cid = cid


def research_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *,
    response: Any = None, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any],
) -> str:
    """Persist guard and cleanup queue before sending a research confirmation."""
    chat_id = research_chat_id(plan=plan, chat=chat, response=response)
    if chat_id is None:
        raise ResearchCleanupPreconditionError("No chat ID was observed before confirmation.")
    existing = store.get(operation_id)
    if not store.attach_late_chat(operation_id, chat_id):
        raise ResearchCleanupPreconditionError("Research cleanup protection is unavailable")
    if existing is not None and (existing.phase not in {"created", "plan_created", "chat_observed", "plan_outcome_unverified"}
                                 or (existing.phase == "plan_outcome_unverified" and not plan)):
        checkpoint_state, checkpoint_phase, checkpoint_verification = (
            existing.state, existing.phase, existing.verification_status,
        )
    else:
        checkpoint_state = OperationState.ACCEPTED.value
        checkpoint_phase = "plan_created" if plan else "chat_observed"
        checkpoint_verification = "plan_observed_start_not_confirmed"
    store.update(
        operation_id, state=checkpoint_state, phase=checkpoint_phase,
        upstream_chat_id=chat_id,
        upstream_operation_id=nonempty_identifier(getattr(plan, "research_id", None)),
        verification_status=checkpoint_verification,
    )
    metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    cleanup = schedule_chat_cleanup(
        chat_id, retain_chat=retain_chat,
        delete_after_seconds=(delete_after_seconds if retain_chat else
            max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
        source=source,
    )
    expected = CleanupState.RETAINED if retain_chat else CleanupState.PENDING
    if not isinstance(cleanup, CleanupObservation) or cleanup.state is not expected:
        raise ResearchCleanupPreconditionError("Research cleanup policy could not be persisted.")
    return chat_id


def research_late_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *, response: Any = None,
    retain_chat: bool, delete_after_seconds: int | None, source: str,
    schedule_chat_cleanup: Callable[..., Any],
) -> None:
    chat_id = research_chat_id(plan=plan, chat=chat, response=response)
    if not chat_id or not store.attach_late_chat(operation_id, chat_id):
        return
    existing = store.get(operation_id)
    metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    cleanup = schedule_chat_cleanup(
        chat_id, retain_chat=retain_chat,
        delete_after_seconds=(delete_after_seconds if retain_chat else
                              max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
        source=source,
    )
    expected = CleanupState.RETAINED if retain_chat else CleanupState.PENDING
    if not isinstance(cleanup, CleanupObservation) or cleanup.state is not expected:
        raise ResearchCleanupPreconditionError("Late research cleanup policy could not be persisted.")


@dataclass(frozen=True)
class ResearchCleanupCheckpoints:
    checkpoint: Callable[..., str]
    late_checkpoint: Callable[..., None]
    early_checkpoint: Callable[[Any], None]


def make_research_cleanup_checkpoints(
    store: OperationStore, record: Any, *, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any], worker_token: str | None = None,
) -> ResearchCleanupCheckpoints:
    """Bind early and late identities to the operation's account and cleanup guard."""
    operation_id = record.operation_id

    def attach_observed(plan: Any, chat: Any, response: Any = None) -> None:
        cid = research_chat_id(plan=plan, chat=chat, response=response)
        if not cid:
            raise ResearchCleanupPreconditionError("No research chat ID was observed")
        metadata = getattr(response, "metadata", None) or getattr(chat, "metadata", None)
        values = metadata if isinstance(metadata, (list, tuple)) and metadata and metadata[0] == cid else ()
        rid = nonempty_identifier(values[1]) if len(values) > 1 else None
        rcid = nonempty_identifier(values[2]) if len(values) > 2 else None
        if not record.account_key or not store.attach_research_observation(
            operation_id, cid, account_key=record.account_key, response_id=rid, candidate_id=rcid,
        ):
            raise ResearchCleanupPreconditionError("Research identity could not be durably bound")

    def checkpoint(plan: Any, chat: Any, response: Any = None) -> str:
        attach_observed(plan, chat, response)
        if (not operation_account_matches(record)
                or (worker_token is not None and not store.is_worker_owner(operation_id, worker_token))):
            raise ResearchCleanupPreconditionError("Operation account changed")
        return research_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        )

    def late_checkpoint(plan: Any, chat: Any, response: Any = None) -> None:
        attach_observed(plan, chat, response)
        if (not operation_account_matches(record)
                or (worker_token is not None and not store.is_worker_owner(operation_id, worker_token))):
            return
        research_late_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        )

    def early_checkpoint(observed: Any) -> None:
        checkpoint(None, observed, None)

    return ResearchCleanupCheckpoints(checkpoint, late_checkpoint, early_checkpoint)


@dataclass(frozen=True)
class ResearchServiceDependencies:
    """Client and cleanup seams the research service binds to at call time."""

    client_provider: Callable[[], Any]
    client_initializer: Callable[[], Awaitable[Any]]
    cleanup_due_remote_chats: Callable[[Any], Awaitable[int]]
    schedule_chat_cleanup: Callable[..., Any]
    resolve_model: Callable[[str], str]
    finalize_chat_cleanup: Callable[..., Awaitable[Any]] | None = None


@dataclass(frozen=True)
class ResearchRequest:
    """One asynchronous Deep Research start request.

    A default cleanup deadline protects an active research chat temporarily.
    """

    query: str
    model: str = "flash"
    thinking_level: str = "standard"
    retain_chat: bool = False
    delete_after_seconds: int | None = None
    cleanup_source: str = RESEARCH_CLEANUP_SOURCE
    operation: str = "gemini_research"
    operation_id: str | None = None


@dataclass(frozen=True)
class DeepResearchStart:
    """Outcome of one shared Deep Research plan/start phase run.

    ``chat``, ``plan`` and ``start_output`` preserve the partial upstream
    state so each surface can report the upstream identifiers. ``timed_out``
    or ``error`` is set only when a phase failed; chat cleanup has already
    been scheduled by :func:`run_deep_research_start_phase` in that case (and
    on success).
    """

    chat: Any
    plan: Any | None = None
    start_output: Any | None = None
    timed_out: DomainResult[LongOperationData] | None = None
    error: BaseException | None = None
    start_attempted: bool = False
    failure_phase: str | None = None


def nonempty_identifier(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def research_chat_id(
    *,
    plan: Any = None,
    chat: Any = None,
    response: Any = None,
) -> str | None:
    for owner in (chat, plan, response):
        identifier = nonempty_identifier(getattr(owner, "cid", None))
        if identifier:
            return identifier
    metadata = getattr(response, "metadata", None)
    if isinstance(metadata, list) and metadata:
        return nonempty_identifier(metadata[0])
    return None

__all__ = ['logger', '_SafeResearchLogger', '_safe_failure_logger', 'RESEARCH_CLEANUP_SOURCE', 'RESEARCH_DEFERRED_CLEANUP_SECONDS', 'ResearchCleanupPreconditionError', '_NativeResearchOutcomeUnknown', '_ResearchPlanRejection', '_ResearchPlanRejectedError', 'research_cleanup_checkpoint', 'research_late_cleanup_checkpoint', 'ResearchCleanupCheckpoints', 'make_research_cleanup_checkpoints', 'ResearchServiceDependencies', 'ResearchRequest', 'DeepResearchStart', 'nonempty_identifier', 'research_chat_id']
