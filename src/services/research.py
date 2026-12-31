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
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
import uuid

from gemini_web_core.constants import (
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
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline, consume_finished_task as consume_finished_task
from gemini_web_core.services.model_policy import model_policy_scope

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


def research_scope_current(store: OperationStore, record: Any, worker_token: str | None = None) -> bool:
    """Fence the original account, observed identity and exact lease at each boundary."""
    if not operation_account_matches(record):
        return False
    current = store.get(record.operation_id)
    if (current is None or current.operation != record.operation or current.account_key != record.account_key
            or any(getattr(record, field, None) not in (None, getattr(current, field, None))
                   for field in ("upstream_chat_id", "upstream_response_id", "upstream_candidate_id", "upstream_operation_id"))
            or not operation_account_matches(record)):
        return False
    return worker_token is None or bool(store.is_worker_owner(record.operation_id, worker_token))


def research_scope_failure() -> DomainResult[Any]:
    return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                verification_status="account_mismatch_or_unbound")


@asynccontextmanager
async def inline_research_lease(store: OperationStore, operation_id: str) -> AsyncIterator[str | None]:
    """Use the same durable lease as detached workers for an in-process caller."""
    token = uuid.uuid4().hex
    if not store.claim_worker(operation_id, token):
        yield None
        return

    async def heartbeat() -> None:
        while store.heartbeat_worker(operation_id, token):
            await asyncio.sleep(10)

    task = asyncio.create_task(heartbeat())
    try:
        yield token
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        store.retire_worker(operation_id, token)


def claim_research_confirmation(
    store: OperationStore, record: Any, *, expected_phase: str, worker_token: str | None,
) -> bool:
    fields = ("operation", "account_key", "upstream_chat_id", "upstream_response_id",
              "upstream_candidate_id", "upstream_operation_id")

    def ready(phase: str) -> bool:
        current = store.get(record.operation_id)
        return bool(current is not None and research_scope_current(store, record, worker_token)
                    and all(getattr(current, key) == getattr(record, key) for key in fields)
                    and current.phase == phase and current.cleanup_protected and current.upstream_chat_id
                    and current.state not in {"completed", "failed", "unavailable", "cancelled"})

    if not ready(expected_phase):
        return False
    claimed = store.claim_research_confirmation(record.operation_id, expected_phase=expected_phase)
    # An uncertain durable claim stays consumed. Never send its confirmation
    # if the original account, turn, terminal state or lease changed while committing.
    return bool(claimed and ready("confirmation_requested"))


def research_response_matches_chat(response: Any, chat_id: str) -> bool:
    """Reject contradictory explicit identities; older bound clients may omit metadata."""
    explicit = nonempty_identifier(getattr(response, "cid", None))
    metadata = getattr(response, "metadata", None)
    observed = nonempty_identifier(metadata[0]) if isinstance(metadata, (list, tuple)) and metadata else None
    return explicit in (None, chat_id) and observed in (None, chat_id)


def _research_checkpoint_metadata(plan: Any, chat: Any, response: Any, cid: str) -> tuple | list:
    """Prefer the exact structured plan turn, then other bound observations."""
    for value in (plan, response, chat):
        metadata = getattr(value, "metadata", None)
        if isinstance(metadata, (list, tuple)) and len(metadata) >= 3 and metadata[0] == cid:
            if all(nonempty_identifier(item) for item in metadata[:3]):
                return metadata
    for value in (plan, response, chat):
        metadata = getattr(value, "metadata", None)
        if isinstance(metadata, (list, tuple)) and metadata and metadata[0] == cid:
            return metadata
    return ()


def _schedule_research_protection(
    store: OperationStore, record: Any, cid: str, *, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any], worker_token: str | None,
) -> None:
    if not research_scope_current(store, record, worker_token):
        raise ResearchCleanupPreconditionError("Research cleanup owner changed.")
    cleanup = schedule_chat_cleanup(
        cid, retain_chat=retain_chat,
        delete_after_seconds=(delete_after_seconds if retain_chat else
                              max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
        source=source, _owner_account=record.account_key,
    )
    expected = CleanupState.RETAINED if retain_chat else CleanupState.PENDING
    if (not isinstance(cleanup, CleanupObservation) or cleanup.state is not expected
            or cleanup.upstream_chat_id != cid or not research_scope_current(store, record, worker_token)):
        raise ResearchCleanupPreconditionError("Research cleanup policy could not be persisted.")


async def finalize_terminal_research(
    store: OperationStore, record: Any, result: DomainResult[LongOperationData], *,
    source: str, finalize_chat_cleanup: Callable[..., Awaitable[Any]] | None, worker_token: str | None,
) -> DomainResult[LongOperationData]:
    """Release only a definitively failed original operation; never retarget cleanup."""
    if not research_scope_current(store, record, worker_token):
        return research_scope_failure()
    if record.retain_chat:
        return result
    try:
        current = store.get(record.operation_id)
        if current is None or not research_scope_current(store, record, worker_token):
            return research_scope_failure()
        if current.cleanup_protected:
            store.release_cleanup(record.operation_id)
        if not research_scope_current(store, record, worker_token):
            return research_scope_failure()
        cid = current.upstream_chat_id
        if result.data is not None and result.data.upstream_chat_id not in (None, cid):
            raise ResearchCleanupPreconditionError("Research cleanup identity changed.")
        if cid and finalize_chat_cleanup is not None:
            cleanup = await finalize_chat_cleanup(cid, retain_chat=False,
                delete_after_seconds=current.delete_after_seconds, source=source, expected_account=current.account_key)
            if not research_scope_current(store, record, worker_token):
                return research_scope_failure()
            if not isinstance(cleanup, CleanupObservation) or cleanup.upstream_chat_id not in (None, cid):
                raise ResearchCleanupPreconditionError("Research cleanup observation belongs to another chat.")
            store.update_cleanup(record.operation_id, cleanup.state.value)
            if result.data is not None:
                result = replace(result, data=replace(result.data, cleanup=cleanup,
                    continuation_possible=cleanup.state.value not in {"completed", "already_completed"}))
    except Exception:
        if not research_scope_current(store, record, worker_token):
            return research_scope_failure()
        result = replace(result, warnings=(*result.warnings, DomainWarning(
            code="cleanup_unverified", message="Research chat cleanup was not verified.")))
    return result if research_scope_current(store, record, worker_token) else research_scope_failure()


def research_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *,
    response: Any = None, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any], worker_token: str | None = None,
) -> str:
    """Persist guard and cleanup queue before sending a research confirmation."""
    chat_id = research_chat_id(plan=plan, chat=chat, response=response)
    if chat_id is None:
        raise ResearchCleanupPreconditionError("No chat ID was observed before confirmation.")
    existing = store.get(operation_id)
    if existing is None or not research_scope_current(store, existing, worker_token):
        raise ResearchCleanupPreconditionError("Research cleanup owner changed.")
    plan_id = nonempty_identifier(getattr(plan, "research_id", None))
    if existing.upstream_operation_id and plan_id and existing.upstream_operation_id != plan_id:
        raise ResearchCleanupPreconditionError("Research plan identity changed.")
    if existing.state in {"completed", "failed", "unavailable", "cancelled"}:
        raise ResearchCleanupPreconditionError("The original research is already terminal.")
    if not store.attach_late_chat(operation_id, chat_id):
        raise ResearchCleanupPreconditionError("Research cleanup protection is unavailable")
    if not research_scope_current(store, existing, worker_token):
        raise ResearchCleanupPreconditionError("Research cleanup owner changed.")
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
        upstream_operation_id=plan_id,
        verification_status=checkpoint_verification,
    )
    metadata = _research_checkpoint_metadata(plan, chat, response, chat_id)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    _schedule_research_protection(store, existing, chat_id, retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        worker_token=worker_token)
    return chat_id


def research_late_cleanup_checkpoint(
    store: OperationStore, operation_id: str, plan: Any, chat: Any, *, response: Any = None,
    retain_chat: bool, delete_after_seconds: int | None, source: str,
    schedule_chat_cleanup: Callable[..., Any], worker_token: str | None = None,
) -> None:
    chat_id = research_chat_id(plan=plan, chat=chat, response=response)
    if not chat_id or not store.attach_late_chat(operation_id, chat_id):
        return
    existing = store.get(operation_id)
    if existing is None or not research_scope_current(store, existing, worker_token):
        return
    metadata = _research_checkpoint_metadata(plan, chat, response, chat_id)
    if (existing is not None and existing.account_key and isinstance(metadata, (list, tuple))
            and len(metadata) >= 3 and metadata[0] == chat_id
            and all(isinstance(value, str) and value.strip() for value in metadata[:3])):
        store.bind_research_turn(operation_id, account_key=existing.account_key, chat_id=chat_id,
                                 response_id=metadata[1], candidate_id=metadata[2])
    _schedule_research_protection(store, existing, chat_id, retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
        worker_token=worker_token)


@dataclass(frozen=True)
class ResearchCleanupCheckpoints:
    checkpoint: Callable[..., str]
    late_checkpoint: Callable[..., None]
    early_checkpoint: Callable[[Any], None]
    claim_confirmation: Callable[[], bool]
    can_continue: Callable[[], bool]


def make_research_cleanup_checkpoints(
    store: OperationStore, record: Any, *, retain_chat: bool, delete_after_seconds: int | None,
    source: str, schedule_chat_cleanup: Callable[..., Any], worker_token: str | None = None,
) -> ResearchCleanupCheckpoints:
    """Bind early and late identities to the operation's account and cleanup guard."""
    operation_id = record.operation_id
    bound_record = record

    def own_scope() -> bool:
        return research_scope_current(store, bound_record, worker_token)

    def attach_observed(plan: Any, chat: Any, response: Any = None) -> None:
        cid = research_chat_id(plan=plan, chat=chat, response=response)
        if not cid or not all(research_response_matches_chat(value, cid) for value in (plan, chat, response)):
            raise ResearchCleanupPreconditionError("Research chat identity changed or was not observed")
        values = _research_checkpoint_metadata(plan, chat, response, cid)
        rid = nonempty_identifier(values[1]) if len(values) > 1 else None
        rcid = nonempty_identifier(values[2]) if len(values) > 2 else None
        if not record.account_key or not store.attach_research_observation(
            operation_id, cid, account_key=record.account_key, response_id=rid, candidate_id=rcid,
        ):
            raise ResearchCleanupPreconditionError("Research identity could not be durably bound")

    def checkpoint(plan: Any, chat: Any, response: Any = None) -> str:
        nonlocal bound_record
        attach_observed(plan, chat, response)
        if not own_scope():
            raise ResearchCleanupPreconditionError("Operation account or identity changed")
        cid = research_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
            worker_token=worker_token,
        )
        current = store.get(operation_id)
        if current is None or current.upstream_chat_id != cid or not own_scope():
            raise ResearchCleanupPreconditionError("The original research checkpoint changed")
        bound_record = current
        return cid

    def late_checkpoint(plan: Any, chat: Any, response: Any = None) -> None:
        attach_observed(plan, chat, response)
        if not research_scope_current(store, record, worker_token):
            return
        research_late_cleanup_checkpoint(
            store, operation_id, plan, chat, response=response, retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds, source=source, schedule_chat_cleanup=schedule_chat_cleanup,
            worker_token=worker_token,
        )

    def early_checkpoint(observed: Any) -> None:
        checkpoint(None, observed, None)

    def claim_confirmation() -> bool:
        return claim_research_confirmation(store, bound_record, expected_phase="plan_created", worker_token=worker_token)

    return ResearchCleanupCheckpoints(checkpoint, late_checkpoint, early_checkpoint, claim_confirmation, own_scope)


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


class ResearchService:
    """Start Deep Research asynchronously and return a typed operation handle.

    The service reuses the same native plan/start workflow as the compatibility
    ``gemini_deep_research`` tool (fresh research chat, transport model
    resolution, capability-probe recovery, start-with-recovery) but returns as
    soon as the upstream research has started, issuing one opaque high-entropy
    ``operation_id`` and preserving the upstream operation/chat identifiers in
    structured metadata. It keeps no connection-local operation registry.
    """

    def __init__(self, dependencies: ResearchServiceDependencies):
        self._dependencies = dependencies

    async def start(self, request: ResearchRequest, *, worker_token: str | None = None) -> DomainResult[LongOperationData]:
        if request.operation_id is not None and not re.fullmatch(r"op_[0-9a-f]{32}", request.operation_id):
            return _input_rejected("operation_id must be op_ followed by 32 lowercase hexadecimal characters.")
        query = request.query.strip()
        if not query:
            return _input_rejected("query must not be blank.")
        operation_id = request.operation_id or new_operation_id()
        store = OperationStore()
        try:
            if worker_token is not None:
                record = store.get(operation_id)
                if (record is None or record.operation != request.operation
                        or not store.is_worker_owner(operation_id, worker_token)):
                    return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Worker ownership was not verified.")
                created = record.phase == "created"
            else:
                record, created = store.create_or_get(
                    operation_id, request.operation, retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    requested_model=request.model, thinking_level=request.thinking_level,
                )
        except Exception:
            logger.exception("Unable to persist research operation metadata")
            return DomainResult.failure(
                DomainErrorCode.INTERNAL_ERROR,
                "Unable to persist research operation metadata; research was not started.",
                verification_status="operation_not_persisted",
            )
        if not operation_account_matches(record):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        recoverable_plan = bool(record.phase == "plan_outcome_unverified" and record.upstream_chat_id
                                and record.cleanup_protected and record.requested_model and record.thinking_level)
        if worker_token is None and (created or recoverable_plan):
            async with inline_research_lease(store, operation_id) as token:
                current = store.get(operation_id)
                if current is None or not operation_account_matches(current):
                    return research_scope_failure()
                if token is not None:
                    result = await self._start_record(store, current, created and current.phase == "created", request, query, token)
                else:
                    # A duplicate request cannot steal an active worker's plan.
                    result = self._existing_result(current)
            return result if research_scope_current(store, record) else research_scope_failure()
        return await self._start_record(store, record, created, request, query, worker_token)

    @staticmethod
    def _existing_result(record: Any) -> DomainResult[LongOperationData]:
        if not operation_account_matches(record):
            return research_scope_failure()
        data = LongOperationData(
            operation=record.operation, state=OperationState(record.state),
            operation_id=record.operation_id, upstream_chat_id=record.upstream_chat_id,
            upstream_operation_id=record.upstream_operation_id,
            continuation_possible=bool(record.upstream_chat_id and record.state not in {"failed", "cancelled", "unavailable"}),
            report_available=False,
        )
        existing = research_domain_result(data)
        return replace(existing, meta=replace(existing.meta, verification_status=record.verification_status),
            warnings=(*existing.warnings, DomainWarning(code="operation_already_exists",
                message="The handle was already claimed; no new research was started.")))

    async def _start_record(self, store: OperationStore, record: Any, created: bool, request: ResearchRequest,
                            query: str, worker_token: str | None) -> DomainResult[LongOperationData]:
        operation_id = record.operation_id
        if not research_scope_current(store, record, worker_token):
            return research_scope_failure()
        if record.operation != request.operation:
            return _input_rejected("operation_id is already used by a different operation.")
        request = replace(request, model=record.requested_model or request.model,
            thinking_level=record.thinking_level or request.thinking_level, retain_chat=record.retain_chat,
            delete_after_seconds=record.delete_after_seconds)
        if not created:
            recoverable_plan = bool(
                record.phase == "plan_outcome_unverified" and record.upstream_chat_id and record.cleanup_protected
                and record.requested_model and record.thinking_level
            )
            if store.clock() - record.created_at >= RETENTION_SECONDS and not recoverable_plan:
                return DomainResult.failure(
                    DomainErrorCode.INVALID_ARGUMENT, "The operation handle has expired.",
                    verification_status="operation_expired",
                )
            if record.operation != request.operation:
                return _input_rejected("operation_id is already used by a different operation.")
            if recoverable_plan and worker_token is not None:
                return await self._resume_existing_plan(store, record, worker_token=worker_token)
            return self._existing_result(record)

        try:
            client = await self._prepare_client(store, record, worker_token)
        except Exception as error:
            if not research_scope_current(store, record, worker_token):
                return research_scope_failure()
            result = _failure_from_exception(error, request, operation_id=operation_id, failure_phase="initialization")
            store.update(operation_id, state=result.meta.operation_state.value, phase="initialization_failed",
                         verification_status=result.meta.verification_status)
            if research_scope_current(store, record, worker_token):
                store.release_cleanup(operation_id)
            return result if research_scope_current(store, record, worker_token) else research_scope_failure()

        if not research_scope_current(store, record, worker_token):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        if not has_native_research_api(client):
            store.update(operation_id, state=OperationState.UNAVAILABLE.value, phase="capability_unavailable",
                         verification_status="capability_not_available")
            if research_scope_current(store, record, worker_token):
                store.release_cleanup(operation_id)
            return _capability_unavailable(request) if research_scope_current(store, record, worker_token) else research_scope_failure()

        research_model, model_note = resolve_deep_research_transport_model(request.model, client)

        checkpoints = make_research_cleanup_checkpoints(
            store, record, retain_chat=request.retain_chat, delete_after_seconds=request.delete_after_seconds,
            source=request.cleanup_source, schedule_chat_cleanup=self._dependencies.schedule_chat_cleanup,
            worker_token=worker_token,
        )

        start = await run_deep_research_start_phase(
            client,
            query=query,
            requested_model=request.model,
            resolved_model=self._dependencies.resolve_model(request.model),
            research_model=research_model,
            model_note=model_note,
            thinking_level=request.thinking_level,
            operation=request.operation,
            operation_id=operation_id,
            schedule_chat_cleanup=self._dependencies.schedule_chat_cleanup,
            retain_chat=request.retain_chat,
            delete_after_seconds=request.delete_after_seconds,
            cleanup_source=request.cleanup_source,
            checkpoint=checkpoints.checkpoint,
            late_checkpoint=checkpoints.late_checkpoint,
            early_checkpoint=checkpoints.early_checkpoint,
            claim_confirmation=checkpoints.claim_confirmation,
            can_continue=checkpoints.can_continue,
        )
        if not checkpoints.can_continue():
            return research_scope_failure()
        current = store.get(operation_id)
        if current is None:
            return research_scope_failure()
        if current.state in {"completed", "failed", "unavailable", "cancelled"}:
            return self._existing_result(current)
        observed_cid = current.upstream_chat_id
        if observed_cid and not all(research_response_matches_chat(value, observed_cid)
                                    for value in (start.plan, start.chat, start.start_output)):
            return research_unknown_result(record.operation, operation_id, None, SimpleNamespace(cid=observed_cid))
        if start.timed_out is not None:
            result = start.timed_out
        elif start.error is not None:
            if research_start_outcome_unknown(start):
                result = research_unknown_result(request.operation, operation_id, start.plan, start.chat)
                if isinstance(start.error, ResearchCleanupPreconditionError):
                    result = _failure_from_exception(start.error, request, operation_id=operation_id,
                        plan=start.plan, chat=start.chat, failure_phase=start.failure_phase)
            else:
                result = _failure_from_exception(
                    start.error, request, operation_id=operation_id, plan=start.plan, chat=start.chat,
                    failure_phase=start.failure_phase,
                )
        else:
            state = (OperationState.COMPLETED if _has_ready_research_document(start.start_output)
                     else operation_state_from_upstream(getattr(start.start_output, "state", None)))
            if state is OperationState.COMPLETED:
                document = getattr(start.start_output, "deep_research_document", None)
                content = getattr(document, "content", "")
                if not (getattr(document, "ready", False) and isinstance(content, str) and content.strip()):
                    state = OperationState.PARTIAL
            data = research_operation_data(
                state, operation=request.operation, operation_id=operation_id, plan=start.plan,
                chat=start.chat, response=start.start_output,
                latest_upstream_state=upstream_state(getattr(start.start_output, "state", None)), poll_count=0,
            )
            result = research_domain_result(data)
        assert result.data is not None
        try:
            store.update(
                operation_id, state=(OperationState.PARTIAL.value
                    if _has_ready_research_document(start.start_output) or (
                        isinstance(start.error, ResearchCleanupPreconditionError) and research_start_outcome_unknown(start))
                    else result.data.state.value),
                phase=("confirmation_requested"
                       if current.phase == "confirmation_requested" and start.error is not None
                       else "plan_outcome_unverified"
                       if start.failure_phase in {"plan", "checkpoint"} and not start.start_attempted and
                       (research_start_outcome_unknown(start) or start.timed_out is not None)
                       else "start_returned"),
                upstream_chat_id=result.data.upstream_chat_id,
                upstream_operation_id=result.data.upstream_operation_id,
                verification_status=result.meta.verification_status,
            )
        except Exception:
            logger.exception("Unable to update research operation metadata")
            return DomainResult.failure(
                DomainErrorCode.INTERNAL_ERROR,
                "Research outcome could not be saved; use any observed upstream chat ID to recover it.",
                data=result.data,
                verification_status="operation_not_persisted",
            )
        if not research_scope_current(store, record, worker_token):
            return research_scope_failure()
        if start.error is None and start.timed_out is None and _has_ready_research_document(start.start_output):
            from .operations import OperationService
            current = store.get(operation_id)
            if current is None:
                return DomainResult.failure(DomainErrorCode.INTERNAL_ERROR,
                    "The original research operation could not be read back.")
            saved = await OperationService(
                store, self._dependencies.client_provider, self._dependencies.client_initializer,
                self._dependencies.finalize_chat_cleanup, worker_token=worker_token,
            ).save_report(current, getattr(start.start_output, "deep_research_document", None))
            saved_data = saved.data
            return DomainResult(
                ok=saved.ok,
                data=(replace(result.data, state=saved_data.state, report_available=saved_data.report_available,
                              cleanup=saved_data.cleanup, continuation_possible=not saved_data.report_available)
                      if saved_data is not None else None),
                error=saved.error, warnings=saved.warnings, meta=saved.meta,
            )
        definitely_failed = (
            (start.error is not None and not start.start_attempted and not research_start_outcome_unknown(start))
            or (start.error is None and start.timed_out is None
                and result.data.state in {OperationState.FAILED, OperationState.CANCELLED})
        )
        if definitely_failed:
            return await finalize_terminal_research(store, record, result, source=request.cleanup_source,
                finalize_chat_cleanup=self._dependencies.finalize_chat_cleanup, worker_token=worker_token)
        return result if research_scope_current(store, record, worker_token) else research_scope_failure()

    async def _resume_existing_plan(self, store: OperationStore, record: Any, *,
                                    worker_token: str) -> DomainResult[LongOperationData]:
        """Confirm a verified unclaimed plan once, then checkpoint any ready report."""
        def owns() -> bool:
            return research_scope_current(store, record, worker_token)

        if not owns():
            return research_scope_failure()
        original = research_unknown_result(record.operation, record.operation_id, None,
                                           SimpleNamespace(cid=record.upstream_chat_id))
        try:
            client = await self._prepare_client(store, record, worker_token)
            if not owns():
                return research_scope_failure()
            plan = await read_existing_research_plan(client, record.upstream_chat_id)
            if not owns():
                return research_scope_failure()
            if plan is None:
                return original
            if isinstance(plan, _ResearchPlanRejection):
                cid, rid, rcid = plan.metadata
                # A rejection is only authoritative for an already bound turn.
                if (not record.account_key or not store.reject_research_turn(record.operation_id,
                        account_key=record.account_key, chat_id=cid, response_id=rid, candidate_id=rcid)):
                    return original
                if not owns():
                    return research_scope_failure()
                data = LongOperationData(operation=record.operation, state=OperationState.FAILED,
                    operation_id=record.operation_id, upstream_chat_id=cid,
                    continuation_possible=False, error_code="UPSTREAM_REJECTED")
                rejected = DomainResult.failure(DomainErrorCode.UPSTREAM_REJECTED,
                    "The research plan request was rejected.", data=data, operation_state=OperationState.FAILED,
                    verification_status="research_rejection_observed")
                return await finalize_terminal_research(store, record, rejected, source=record.operation,
                    finalize_chat_cleanup=self._dependencies.finalize_chat_cleanup, worker_token=worker_token)

            metadata = getattr(plan, "metadata", None)
            if (not isinstance(metadata, (list, tuple)) or len(metadata) < 3
                    or not all(isinstance(value, str) and value.strip() for value in metadata[:3])
                    or metadata[0] != record.upstream_chat_id
                    or getattr(plan, "cid", None) != record.upstream_chat_id
                    or (record.upstream_response_id and metadata[1] != record.upstream_response_id)
                    or (record.upstream_candidate_id and metadata[2] != record.upstream_candidate_id)
                    or (record.upstream_operation_id and getattr(plan, "research_id", None)
                        and record.upstream_operation_id != plan.research_id)):
                return original
            model, _note = resolve_deep_research_transport_model(record.requested_model, client)
            if is_default_deep_research_transport(model):
                return original
            registry = getattr(client, "_model_registry", None)
            if not isinstance(registry, dict):
                return original
            if isinstance(model, str):
                exact = [item for item in registry.values()
                         if str(getattr(item, "model_name", "")).lower() == model.lower()]
                if len(exact) != 1:
                    return original
                model = exact[0]
            if not any(model is item for item in registry.values()):
                return original
            chat = client.start_chat(metadata=list(plan.metadata), cid=plan.cid, model=model)
            if not owns():
                return research_scope_failure()
            if not record.account_key or not store.bind_research_turn(record.operation_id,
                    account_key=record.account_key, chat_id=metadata[0], response_id=metadata[1],
                    candidate_id=metadata[2]):
                return original
            if not owns():
                return research_scope_failure()
            bound = store.get(record.operation_id)
            if (bound is None or bound.phase != "plan_outcome_unverified" or not owns()
                    or (bound.upstream_chat_id, bound.upstream_response_id, bound.upstream_candidate_id) != tuple(metadata[:3])):
                return original if owns() else research_scope_failure()
            research_id = nonempty_identifier(getattr(plan, "research_id", None))
            if research_id and bound.upstream_operation_id not in (None, research_id):
                return original
            if research_id and bound.upstream_operation_id is None:
                store.update(record.operation_id, state=bound.state, phase=bound.phase,
                             upstream_operation_id=research_id, verification_status=bound.verification_status)
                bound = store.get(record.operation_id)
                if bound is None or bound.upstream_operation_id != research_id or not owns():
                    return original if owns() else research_scope_failure()
            # The earlier worker can have crashed between the guarded CID and
            # queue registration. Independently prove that exact policy again.
            _schedule_research_protection(store, bound, metadata[0], retain_chat=record.retain_chat,
                delete_after_seconds=record.delete_after_seconds, source=record.operation,
                schedule_chat_cleanup=self._dependencies.schedule_chat_cleanup, worker_token=worker_token)
        except Exception:
            return original if owns() else research_scope_failure()

        if not claim_research_confirmation(store, bound, expected_phase="plan_outcome_unverified",
                                           worker_token=worker_token):
            if not research_scope_current(store, bound, worker_token):
                return research_scope_failure()
            current = store.get(record.operation_id)
            if current is not None and current.state in {"completed", "failed", "unavailable", "cancelled"}:
                return self._existing_result(current)
            return original
        try:
            with research_thinking_scope(client, model, self._dependencies.resolve_model(record.requested_model),
                                         record.thinking_level), model_policy_scope("research"):
                output = await start_deep_research_with_recovery(client, plan, chat,
                    account_matches=lambda: research_scope_current(store, bound, worker_token))
            if not research_scope_current(store, bound, worker_token):
                return research_scope_failure()
            current = store.get(record.operation_id)
            if current is None:
                return research_scope_failure()
            if current.state in {"completed", "failed", "unavailable", "cancelled"}:
                return self._existing_result(current)
            if not research_response_matches_chat(output, record.upstream_chat_id):
                return original
            ready = _has_ready_research_document(output)
            state = OperationState.COMPLETED if ready else operation_state_from_upstream(getattr(output, "state", None))
            if getattr(output, "timeout_during_start", False) or state is OperationState.COMPLETED and not ready:
                state = OperationState.PARTIAL
            data = research_operation_data(state, operation=record.operation, operation_id=record.operation_id,
                                           plan=plan, chat=chat, response=output)
            if not data.upstream_operation_id:
                data = replace(data, upstream_operation_id=bound.upstream_operation_id)
            store.update(record.operation_id, state=OperationState.PARTIAL.value if ready else data.state.value,
                         phase="confirmation_returned",
                         upstream_chat_id=record.upstream_chat_id, upstream_operation_id=data.upstream_operation_id,
                         verification_status="report_observed" if ready else "start_outcome_unverified")
            if not owns():
                return research_scope_failure()
            result = research_domain_result(data)
            if ready:
                from .operations import OperationService
                current = store.get(record.operation_id)
                if current is None or not owns():
                    return research_scope_failure()
                saved = await OperationService(store, self._dependencies.client_provider,
                    self._dependencies.client_initializer, self._dependencies.finalize_chat_cleanup,
                    worker_token=worker_token).save_report(current, output.deep_research_document)
                saved_data = saved.data
                result = DomainResult(ok=saved.ok,
                    data=(replace(data, state=saved_data.state, report_available=saved_data.report_available,
                                  cleanup=saved_data.cleanup, continuation_possible=not saved_data.report_available)
                          if saved_data is not None else None),
                    error=saved.error, warnings=saved.warnings, meta=saved.meta)
            elif state in {OperationState.FAILED, OperationState.CANCELLED}:
                result = await finalize_terminal_research(store, record, result, source=record.operation,
                    finalize_chat_cleanup=self._dependencies.finalize_chat_cleanup, worker_token=worker_token)
            if not owns():
                return research_scope_failure()
            return replace(result, warnings=(*result.warnings, DomainWarning(
                code="operation_already_exists", message="The saved plan was confirmed; the new query was ignored.")))
        except Exception:
            return original if owns() else research_scope_failure()

    async def _prepare_client(self, store: OperationStore, record: Any, worker_token: str | None) -> Any:
        await self._dependencies.client_initializer()
        if not research_scope_current(store, record, worker_token):
            raise ResearchCleanupPreconditionError("Operation account changed during initialization")
        # Initialization can replace the session/client. Never use the stale
        # object obtained before its account was verified.
        client = self._dependencies.client_provider()
        if not research_scope_current(store, record, worker_token):
            raise ResearchCleanupPreconditionError("Operation account changed during client acquisition")
        await self._dependencies.cleanup_due_remote_chats(client)
        if not research_scope_current(store, record, worker_token):
            raise ResearchCleanupPreconditionError("Operation account changed during initialization")
        return client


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


def native_research_enabled(client: Any) -> bool:
    """Use headless Chrome submission in live sessions so BotGuard attestation passes."""
    selected = os.environ.get("GEMINI_WEB_RESEARCH_TRANSPORT", "").strip().lower()
    if selected == "sdk":
        return False
    if selected == "native":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    from gemini_web_core.client_manager import get_extra_cookies
    from gemini_web_core.thinking_client import ThinkingLevelGeminiClient

    return isinstance(client, ThinkingLevelGeminiClient) and bool(get_extra_cookies().get("__Secure-1PSID"))


def _native_research_model_label(client: Any, requested_model: str, research_model: Any) -> str:
    target = (requested_model or "flash").strip().lower()
    if target in {"flash", "fast", "thinking", "auto"}:
        # Leave Gemini Web's active Deep Research default selector untouched unless explicitly overridden.
        return ""
    if isinstance(research_model, str) and not is_default_deep_research_transport(research_model):
        name = research_model
        display = ""
    else:
        name = str(getattr(research_model, "model_name", "") or target)
        display = str(getattr(research_model, "display_name", "") or "")
    family = gemini_4_model_family(name) or gemini_4_model_family(target)
    if family:
        return f"4 {family.title()}"
    if display:
        return display
    registry = getattr(client, "_model_registry", None)
    if isinstance(registry, dict):
        for item in registry.values():
            if getattr(item, "model_name", None) == name and getattr(item, "display_name", None):
                return str(item.display_name)
    return ""


async def _run_native_research_start(
    client: Any,
    *,
    query: str,
    requested_model: str,
    research_model: Any,
    thinking_level: str,
    operation: str,
    operation_id: str | None,
    schedule_chat_cleanup: Callable[..., Any],
    retain_chat: bool,
    delete_after_seconds: int | None,
    cleanup_source: str,
    checkpoint: Callable[[Any, Any, Any], str] | None = None,
    early_checkpoint: Callable[[Any], None] | None = None,
    claim_confirmation: Callable[[], bool] | None = None,
    can_continue: Callable[[], bool] = lambda: True,
) -> DeepResearchStart:
    from gemini_web_core.client_manager import get_extra_cookies
    from gemini_web_core.infrastructure.account_identity import current_account_key
    from ..infrastructure.native_research_browser import run_native_research_browser

    expected_account = current_account_key()
    raw_client_cookies = getattr(client, "cookies", None)
    client_cookie_map = dict(raw_client_cookies.items()) if raw_client_cookies is not None and hasattr(raw_client_cookies, "items") else {}
    cookies = {**dict(get_extra_cookies()), **client_cookie_map}

    def owns() -> bool:
        return bool(can_continue() and expected_account and current_account_key() == expected_account
                    and cookies.get("__Secure-1PSID") == os.environ.get("GEMINI_PSID"))

    if not owns():
        return DeepResearchStart(None, error=ResearchCleanupPreconditionError(
            "Research browser account could not be verified."), failure_phase="chat_setup")
    model_label = _native_research_model_label(client, requested_model, research_model)
    observed_cid: str | None = None
    checkpointed_cid: str | None = None
    start_attempted = False

    async def on_chat(cid: str) -> None:
        nonlocal observed_cid
        observed_cid = cid
        if early_checkpoint is not None:
            early_checkpoint(SimpleNamespace(cid=cid, metadata=[cid]))

    def claim_confirm(cid: str) -> bool:
        nonlocal checkpointed_cid, start_attempted
        chat_obj = SimpleNamespace(cid=cid, metadata=[cid])
        plan_obj = SimpleNamespace(cid=cid, title=None, metadata=[cid], research_id=None)
        if not owns():
            return False
        if checkpoint is not None:
            checkpointed_cid = checkpoint(plan_obj, chat_obj, None)
        start_attempted = True
        if claim_confirmation is not None and not claim_confirmation():
            return False
        return owns()

    obs = await run_native_research_browser(
        query,
        model_label,
        cookies,
        account_matches=owns,
        thinking_level=thinking_level,
        on_chat=on_chat,
        claim_confirmation=claim_confirm,
    )
    cid = obs.chat_id or observed_cid
    chat_obj = SimpleNamespace(cid=cid, metadata=[cid]) if cid else None
    plan_obj = (
        SimpleNamespace(cid=cid, title=obs.title, metadata=[cid], research_id=None)
        if cid else None
    )
    if cid and cid != checkpointed_cid:
        try:
            if checkpoint is not None and obs.state == "started":
                checkpoint(plan_obj, chat_obj, None)
            elif checkpoint is None:
                schedule_chat_cleanup(
                    cid,
                    retain_chat=retain_chat,
                    delete_after_seconds=(
                        delete_after_seconds if retain_chat else
                        max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)
                    ),
                    source=cleanup_source,
                )
        except Exception:
            logger.exception("Native research cleanup backstop could not be registered")

    if obs.state == "rejected":
        return DeepResearchStart(
            chat_obj,
            None,
            None,
            error=_ResearchPlanRejectedError(cid=cid, message=obs.error_message or "Deep Research request was rejected."),
            start_attempted=False,
            failure_phase="plan",
        )
    if obs.state == "started" and cid:
        start_output = SimpleNamespace(cid=cid, metadata=[cid], state="running", text="")
        return DeepResearchStart(chat_obj, plan_obj, start_output, start_attempted=True)
    if obs.submitted:
        return DeepResearchStart(
            chat_obj,
            plan_obj,
            error=_NativeResearchOutcomeUnknown(),
            start_attempted=start_attempted,
            failure_phase="start" if start_attempted or obs.confirmed else "plan",
        )
    if obs.error_code == "TIMED_OUT":
        return DeepResearchStart(
            chat_obj,
            plan_obj,
            None,
            timed_out=research_timed_out_result(
                operation=operation, operation_id=operation_id, plan=plan_obj, chat=chat_obj,
            ),
            start_attempted=start_attempted,
            failure_phase="start" if obs.confirmed else "plan",
        )
    return DeepResearchStart(
        chat_obj,
        plan_obj,
        None,
        error=RuntimeError(obs.error_message or "Native Deep Research start could not be verified."),
        start_attempted=start_attempted,
        failure_phase="start" if obs.confirmed else "plan",
    )


async def run_deep_research_start_phase(
    client: Any,
    *,
    query: str,
    requested_model: str,
    resolved_model: str,
    research_model: Any,
    model_note: str,
    thinking_level: str,
    operation: str,
    operation_id: str | None,
    schedule_chat_cleanup: Callable[..., Any],
    retain_chat: bool,
    delete_after_seconds: int | None,
    cleanup_source: str,
    checkpoint: Callable[[Any, Any, Any], str] | None = None,
    late_checkpoint: Callable[[Any, Any, Any], None] | None = None,
    early_checkpoint: Callable[[Any], None] | None = None,
    claim_confirmation: Callable[[], bool] | None = None,
    can_continue: Callable[[], bool] = lambda: True,
) -> DeepResearchStart:
    """Run the shared Deep Research plan/start phases for both surfaces.

    The asynchronous ``gemini_research`` service and the compatibility
    ``gemini_deep_research`` tool start Deep Research identically: fresh
    research chat, optional thinking scope, plan creation and confirmation.
    Time spent generating either response does not end the operation.
    This coroutine also captures transport errors and schedules retention-aware
    chat cleanup in ``finally``.
    """
    if native_research_enabled(client):
        return await _run_native_research_start(
            client,
            query=query,
            requested_model=requested_model,
            research_model=research_model,
            thinking_level=thinking_level,
            operation=operation,
            operation_id=operation_id,
            schedule_chat_cleanup=schedule_chat_cleanup,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            cleanup_source=cleanup_source,
            checkpoint=checkpoint,
            early_checkpoint=early_checkpoint,
            claim_confirmation=claim_confirmation,
            can_continue=can_continue,
        )

    chat = None
    plan = None
    start_output = None
    start_attempted = False
    checkpointed_chat_id: str | None = None
    observed_chat: Any = None
    active = True
    phase = "chat_setup"

    def observe_identity(value: Any) -> None:
        nonlocal observed_chat, checkpointed_chat_id
        if phase != "plan" or early_checkpoint is None:
            return
        cid = research_chat_id(chat=value, response=value)
        if not cid:
            return
        if observed_chat is not None and observed_chat.cid != cid:
            raise ResearchCleanupPreconditionError("Research chat identity changed")
        metadata = getattr(value, "metadata", None)
        metadata = list(metadata) if isinstance(metadata, (list, tuple)) else [cid]
        if not metadata:
            metadata = [cid]
        metadata[0] = cid
        observed_chat = SimpleNamespace(cid=cid, metadata=metadata)
        if not active and late_checkpoint is not None:
            late_checkpoint(None, observed_chat, None)
        elif active and early_checkpoint is not None:
            early_checkpoint(observed_chat)
            checkpointed_chat_id = cid

    def safe_chat() -> Any:
        return observed_chat if observed_chat is not None and research_chat_id(chat=chat) != observed_chat.cid else chat

    def checkpoint_late(done: asyncio.Future[Any]) -> None:
        try:
            output = done.result()
        except BaseException:
            output = None
        late_id = research_chat_id(plan=plan, chat=chat, response=output)
        if not late_id:
            return
        if late_id == checkpointed_chat_id:
            # The pre-confirmation checkpoint already durably registered this
            # exact chat. A late cancellation must not enqueue it again.
            return
        if late_checkpoint is not None:
            late_checkpoint(plan, chat, output)
        else:
            schedule_chat_cleanup(
                late_id, retain_chat=retain_chat,
                delete_after_seconds=(delete_after_seconds if retain_chat else
                                      max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)),
                source=cleanup_source,
            )

    try:
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed before chat preparation")
        chat = start_fresh_research_chat(client, research_model)
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed before plan creation")
        scope = research_thinking_scope(client, research_model, resolved_model, thinking_level)
        with scope, observe_cleanup_frames(observe_identity), model_policy_scope("research"):
            phase = "plan"
            plan = await await_before_deadline(
                create_deep_research_plan(
                    client,
                    format_research_query(query, requested_model, model_note),
                    chat=chat,
                    model=research_model,
                    can_continue=can_continue,
                ),
                timeout=None,
                on_late=checkpoint_late,
            )
            if observed_chat is not None and research_chat_id(plan=plan, chat=chat) != observed_chat.cid:
                raise ResearchCleanupPreconditionError("Research chat identity changed")
            phase = "checkpoint"
            if not can_continue():
                raise ResearchCleanupPreconditionError("Research scope changed after plan creation")
            if checkpoint is not None:
                checkpointed_chat_id = checkpoint(plan, chat, None)
            start_attempted = True
            if claim_confirmation is not None and not claim_confirmation():
                raise RuntimeError("Research confirmation was already claimed or is unavailable")
            phase = "start"
            start_output = await start_deep_research_with_recovery(
                client,
                plan,
                chat,
                on_late=checkpoint_late,
                account_matches=can_continue,
            )
            if getattr(start_output, "timeout_during_start", False):
                return DeepResearchStart(
                    chat,
                    plan,
                    start_output,
                    timed_out=research_timed_out_result(
                        operation=operation,
                        operation_id=operation_id,
                        plan=plan,
                        chat=chat,
                        start_output=start_output,
                    ),
                    start_attempted=start_attempted,
                    failure_phase=phase,
                )
    except asyncio.TimeoutError:
        return DeepResearchStart(
            safe_chat(),
            plan,
            start_output,
            timed_out=research_timed_out_result(
                operation=operation,
                operation_id=operation_id,
                plan=plan,
                chat=safe_chat(),
                start_output=start_output,
            ),
            start_attempted=start_attempted,
            failure_phase=phase,
        )
    except Exception as error:
        # The SDK may receive a completed research document on the plan turn,
        # then raise because no plan was present. Preserve that exact output;
        # do not synthesize a plan or submit a confirmation.
        output = getattr(chat, "last_output", None) if chat is not None else None
        if (phase == "plan" and _safe_research_failure_reason(error) in {"plan_missing", "research_no_output", "no_output"}
                and _has_ready_research_document(output)):
            try:
                if checkpoint is not None:
                    checkpointed_chat_id = checkpoint(None, chat, output)
                elif not research_chat_id(plan=None, chat=chat, response=output):
                    raise RuntimeError("Ready research document has no recoverable chat ID")
                return DeepResearchStart(chat, None, output, start_attempted=False)
            except Exception as checkpoint_error:
                return DeepResearchStart(chat, None, output, error=checkpoint_error, start_attempted=True,
                                         failure_phase="checkpoint")
        return DeepResearchStart(safe_chat(), plan, start_output, error=error, start_attempted=start_attempted,
                                 failure_phase=phase)
    finally:
        active = False
        # Backstop any ID first seen after the pre-confirmation checkpoint.
        chat_id = research_chat_id(plan=plan, chat=safe_chat(), response=start_output)
        if chat_id is not None and chat_id != checkpointed_chat_id:
            try:
                if checkpoint is not None:
                    # Guard the newly observed CID before making its cleanup
                    # visible to any process. Never enqueue an unguarded chat.
                    checkpoint(plan, safe_chat(), start_output)
                else:
                    schedule_chat_cleanup(
                        chat_id,
                        retain_chat=retain_chat,
                        delete_after_seconds=(
                            delete_after_seconds if retain_chat else
                            max(RESEARCH_DEFERRED_CLEANUP_SECONDS, delete_after_seconds or 0)
                        ),
                        source=cleanup_source,
                    )
            except Exception:
                logger.exception("Research cleanup backstop could not be registered")
    return DeepResearchStart(chat, plan, start_output, start_attempted=start_attempted)


def _has_ready_research_document(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", None)
    return getattr(document, "ready", False) is True and isinstance(content, str) and bool(content.strip())


def research_thinking_scope(
    client: Any,
    research_model: Any,
    resolved_model: str,
    thinking_level: str,
) -> Any:
    """Resolve the thinking scope for one Deep Research start request."""
    if is_default_deep_research_transport(research_model):
        return null_scope()
    thinking_scope = getattr(client, "thinking_scope", None)
    if thinking_scope is None:
        return null_scope()
    return thinking_scope(resolved_model, thinking_level)


def has_native_research_api(client: Any) -> bool:
    """Report whether the client exposes the native plan/start/wait API.

    ``wait_for_deep_research`` is required even though the asynchronous
    ``gemini_research`` service never waits for the final report: this probe
    is shared with the compatibility ``gemini_deep_research`` tool, whose
    wait-for-completion mode polls that same API, so both surfaces gate on
    one identical capability contract.
    """
    return all(
        hasattr(client, attr)
        for attr in (
            "create_deep_research_plan",
            "start_deep_research",
            "wait_for_deep_research",
        )
    )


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


def upstream_state(value: Any) -> str | None:
    if value is None:
        return None
    state = getattr(value, "state", value)
    if isinstance(state, OperationState):
        return state.value
    if isinstance(state, str) and state.strip():
        return state.strip().lower()
    return None


def operation_state_from_upstream(value: Any) -> OperationState:
    state = upstream_state(value)
    if state in {"accepted", "pending", "queued", "scheduled"}:
        return OperationState.QUEUED
    if state in {"complete", "completed", "done", "success", "succeeded"}:
        return OperationState.COMPLETED
    if state in {"timed_out", "timeout"}:
        return OperationState.TIMED_OUT
    if state in {"cancelled", "canceled"}:
        return OperationState.CANCELLED
    if state in {"failed", "error"}:
        return OperationState.FAILED
    if state in {"running", "processing", "in_progress"}:
        return OperationState.RUNNING
    return OperationState.ACCEPTED


def research_operation_data(
    state: OperationState,
    *,
    operation: str = "gemini_deep_research",
    operation_id: str | None = None,
    plan: Any = None,
    chat: Any = None,
    response: Any = None,
    upstream_result: Any = None,
    latest_upstream_state: str | None = None,
    poll_count: int | None = None,
) -> LongOperationData:
    if plan is None:
        plan = getattr(upstream_result, "plan", None)
    if response is None:
        response = getattr(upstream_result, "start_output", None)
    statuses = list(getattr(upstream_result, "statuses", []) or [])
    if latest_upstream_state is None and statuses:
        latest_upstream_state = upstream_state(statuses[-1])
    if poll_count is None:
        poll_count = getattr(upstream_result, "poll_count", None)
    if not isinstance(poll_count, int):
        poll_count = len(statuses)

    upstream_operation_id = nonempty_identifier(getattr(plan, "research_id", None))
    chat_id = research_chat_id(plan=plan, chat=chat, response=response)
    final_output = getattr(upstream_result, "final_output", None)
    if final_output is None and state is OperationState.COMPLETED:
        final_output = response
    document = getattr(final_output, "deep_research_document", None) if final_output else None
    report_text = getattr(document, "content", "") if document else ""
    report_available = (
        state is OperationState.COMPLETED
        and getattr(document, "ready", False) is True
        and isinstance(report_text, str)
        and bool(report_text.strip())
    )
    return LongOperationData(
        operation=operation,
        state=state,
        operation_id=operation_id,
        upstream_operation_id=upstream_operation_id,
        upstream_chat_id=chat_id,
        title=nonempty_identifier(getattr(plan, "title", None)),
        latest_upstream_state=latest_upstream_state,
        continuation_possible=bool(chat_id),
        report_available=report_available,
        poll_count=max(0, poll_count),
    )


def research_start_outcome_unknown(start: DeepResearchStart) -> bool:
    if isinstance(start.error, _NativeResearchOutcomeUnknown) or (start.error is not None and start.start_attempted):
        return True
    return bool(
        start.error is not None
        and not isinstance(start.error, _ResearchPlanRejectedError)
        and (start.failure_phase == "plan" or isinstance(start.error, ResearchCleanupPreconditionError))
        and research_chat_id(plan=start.plan, chat=start.chat, response=start.start_output)
    )


def research_unknown_result(operation: str, operation_id: str, plan: Any, chat: Any) -> DomainResult[LongOperationData]:
    data = research_operation_data(OperationState.PARTIAL, operation=operation, operation_id=operation_id,
                                   plan=plan, chat=chat)
    return DomainResult.success(
        data, operation_state=OperationState.PARTIAL, verification_status="start_outcome_unverified",
        warnings=(DomainWarning(
            code="research_outcome_unknown",
            message="The research request was sent, but its outcome could not be verified; do not start it again.",
            suggested_action="Inspect the same operation handle later; do not start duplicate research.",
        ),),
    )


def research_domain_result(
    data: LongOperationData,
    *,
    message: str = "",
) -> DomainResult[LongOperationData]:
    details = {
        "service": "research",
        "operation_handle_issued": bool(data.operation_id),
        "upstream_operation_id_observed": bool(data.upstream_operation_id),
        "upstream_chat_id_observed": bool(data.upstream_chat_id),
        "continuation_possible": data.continuation_possible,
        "poll_count": data.poll_count,
    }
    if data.state is OperationState.TIMED_OUT:
        return DomainResult.failure(
            DomainErrorCode.TIMED_OUT,
            message or "Deep Research completion was not observed after a transport timeout.",
            data=data,
            retryable=True,
            suggested_action="Use the original operation handle or upstream chat ID to inspect progress.",
            operation_state=OperationState.TIMED_OUT,
            verification_status="completion_not_observed",
            details=details,
        )
    if data.state in {
        OperationState.FAILED,
        OperationState.CANCELLED,
        OperationState.UNAVAILABLE,
    }:
        error_code = (
            DomainErrorCode.CANCELLED
            if data.state is OperationState.CANCELLED
            else DomainErrorCode.INTERNAL_ERROR
        )
        return DomainResult.failure(
            error_code,
            message or "Deep Research failed before completion.",
            data=data,
            retryable=data.state is not OperationState.CANCELLED,
            suggested_action="Inspect server diagnostics and retry.",
            operation_state=data.state,
            verification_status="operation_failed",
            details=details,
        )
    verification_status = {
        OperationState.COMPLETED: (
            "report_observed" if data.report_available else "upstream_completed_report_not_observed"
        ),
        OperationState.QUEUED: "upstream_queued",
        OperationState.RUNNING: "upstream_running",
        OperationState.ACCEPTED: "start_outcome_unverified",
        OperationState.PARTIAL: "report_not_observed",
    }.get(data.state, "upstream_state_observed")
    return DomainResult.success(
        data,
        operation_state=data.state,
        verification_status=verification_status,
        details=details,
    )


def research_timed_out_result(
    *,
    operation: str = "gemini_deep_research",
    operation_id: str | None = None,
    plan: Any = None,
    chat: Any = None,
    start_output: Any = None,
) -> DomainResult[LongOperationData]:
    """Build the typed TIMED_OUT result for a research transport timeout."""
    data = research_operation_data(
        OperationState.TIMED_OUT,
        operation=operation,
        operation_id=operation_id,
        plan=plan,
        chat=chat,
        response=start_output,
        latest_upstream_state=upstream_state(start_output),
    )
    return research_domain_result(data)


async def read_existing_research_plan(client: Any, cid: str):
    """Read a complete original plan with the evidence-backed RPC contract."""
    contract = get_contract("research.chat_plan")
    response = await execute_contract(client, contract.key, chat_id=cid)
    if getattr(response, "status_code", None) != 200:
        return None
    envelope = parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
    if envelope.reject_code is not None or not envelope.parsed or not envelope.bodies:
        return None
    parsed = parse_contract_body(contract, envelope.bodies[0], chat_id=cid)
    if parsed.status == "rejected" and isinstance(parsed.value, dict):
        metadata = parsed.value.get("metadata")
        if isinstance(metadata, list) and len(metadata) == 3 and all(isinstance(item, str) and item for item in metadata):
            return _ResearchPlanRejection(tuple(metadata))
    if parsed.status != "success" or not isinstance(parsed.value, dict):
        return None
    from gemini_webapi.types import DeepResearchPlan
    payload = dict(parsed.value["plan"])
    payload["metadata"] = parsed.value["metadata"]
    payload["cid"] = cid
    return DeepResearchPlan(**payload)


async def create_deep_research_plan(client: Any, query: str, chat: Any, model: Any, *,
                                    can_continue: Callable[[], bool] = lambda: True):
    if not can_continue():
        raise ResearchCleanupPreconditionError("Research scope changed before plan submission")
    try:
        return await client.create_deep_research_plan(query, chat=chat, model=model)
    except Exception as e:
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed during plan submission") from None
        cid = research_chat_id(chat=chat)
        last_output = getattr(chat, "last_output", None)
        last_text = getattr(last_output, "text", None)
        if is_research_refusal_reply(last_text):
            raise _ResearchPlanRejectedError(cid=cid, message=str(last_text)) from None
        err_text = str(e)
        if err_text.startswith("Gemini did not return a deep research plan. Preview: "):
            preview = err_text.split("Preview: ", 1)[1].strip()
            if (len(preview) >= 2 and preview[0] == preview[-1] and preview[0] in ("'", '"')):
                preview = preview[1:-1]
            if is_research_refusal_reply(preview):
                raise _ResearchPlanRejectedError(cid=cid, message=preview) from None
        if (cid and _safe_research_failure_reason(e) in {"plan_missing", "no_output", "research_no_output"}
                and not _has_ready_research_document(last_output)):
            try:
                recovered = await read_existing_research_plan(client, cid)
                if not can_continue():
                    raise ResearchCleanupPreconditionError("Research scope changed during plan recovery")
                if isinstance(recovered, _ResearchPlanRejection):
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    raise _ResearchPlanRejectedError(cid=cid) from None
                if recovered is not None:
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    return recovered
            except (_ResearchPlanRejectedError, ResearchCleanupPreconditionError):
                raise
            except Exception:
                logger.warning("Research plan readback could not be verified")
        if not is_capability_probe_false_negative(e) or not all(
            hasattr(client, attr)
            for attr in ("_deep_research_preflight", "_collect_research_output")
        ):
            raise

        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed before capability fallback")
        logger.warning("Deep Research capability probe failed; trying direct research request")
        await client._deep_research_preflight()
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed before direct plan submission")
        output = await client._collect_research_output(chat, query)
        if not can_continue():
            raise ResearchCleanupPreconditionError("Research scope changed during direct plan submission")
        plan = getattr(output, "deep_research_plan", None)
        if not plan:
            raise
        plan.metadata = list(getattr(chat, "metadata", []) or [])
        plan.cid = getattr(chat, "cid", "") or getattr(plan, "cid", "")
        if not getattr(plan, "confirm_prompt", ""):
            plan.confirm_prompt = "Start research"
        if not getattr(plan, "response_text", ""):
            plan.response_text = getattr(output, "text", "")
        return plan


def start_fresh_research_chat(client: Any, model: Any):
    """Create a chat that is not polluted by gemini_webapi's shared default metadata."""
    chat = client.start_chat(model=model)
    for attr in ("cid", "rid", "rcid"):
        try:
            setattr(chat, attr, "")
        except Exception:
            logger.debug("Could not clear fresh research chat %s", attr)
    return chat


async def start_deep_research_with_recovery(
    client: Any, plan: Any, chat: Any,
    on_late: Callable[[asyncio.Future[Any]], None] | None = None,
    account_matches: Callable[[], bool] = lambda: True,
):
    if not account_matches():
        raise ResearchCleanupPreconditionError("Operation account changed before research confirmation")
    try:
        return await await_before_deadline(
            client.start_deep_research(plan, chat=chat),
            timeout=None,
            on_late=on_late,
        )
    except asyncio.TimeoutError:
        logger.warning("Deep Research start response was lost; reading the original chat")
        latest = None
        cid = getattr(chat, "cid", None) or getattr(plan, "cid", None)
        if not account_matches():
            raise ResearchCleanupPreconditionError("Operation account changed after research confirmation")
        if cid and hasattr(client, "fetch_latest_chat_response"):
            latest = await client.fetch_latest_chat_response(cid)
        if not account_matches():
            raise ResearchCleanupPreconditionError("Operation account changed during research readback")
        if latest is not None and cid and not research_response_matches_chat(latest, cid):
            latest = None
        return latest or SimpleNamespace(text="", timeout_during_start=True)


def is_capability_probe_false_negative(error: Exception) -> bool:
    text = str(error)
    return "appears not eligible for deep research" in text and "Failed: []" in text


def is_default_deep_research_transport(model: Any) -> bool:
    return getattr(model, "model_name", None) == "unspecified" or model == "unspecified"


def resolve_deep_research_transport_model(requested_model: str, client: Any = None) -> tuple[Any, str]:
    """Preserve the requested family; the client rejects unavailable models."""
    if requested_model in {"", None}:
        requested_model = "flash"
    normalized = str(requested_model).strip().lower()
    resolved = resolve_model_name(normalized)

    # The SDK's fuzzy fallback may pick Flash-Lite for Flash. Accept only a
    # descriptor actually present in the runtime registry and in the exact
    # requested family; never infer the selected model from default transport.
    families = {
        "flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "fast": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "thinking": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-3-flash-thinking": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-3-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "helium": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "4 helium": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-helium": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-4-helium": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "氦": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-氦": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "hydrogen": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "4 hydrogen": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-hydrogen": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-4-hydrogen": ("helium", {"gemini-4-helium", "gemini-helium", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "gemini-pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "gemini-3-pro": ("gemini-3-pro", {"gemini-3-pro", "gemini-pro"}),
        "neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "4 neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "gemini-neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "gemini-4-neon": ("neon", {"gemini-neon", "gemini-4-neon"}),
        "carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "4 carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "gemini-carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "gemini-4-carbon": ("carbon", {"gemini-carbon", "gemini-4-carbon"}),
        "argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "4 argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "gemini-argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "gemini-4-argon": ("gemini-argon", {"gemini-argon", "gemini-4-argon"}),
        "auto": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "gemini-auto": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "gemini-自动": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "自动": ("auto", {"auto", "gemini-auto", "gemini-自动", "自动"}),
        "flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "gemini-flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
        "gemini-3-flash-lite": ("flash-lite", {"gemini-flash-lite", "gemini-3-flash-lite"}),
    }
    family = families.get(normalized)
    registry = getattr(client, "_model_registry", None)
    resolver = getattr(client, "_resolve_model_by_name", None)
    if family and isinstance(registry, dict) and callable(resolver):
        try:
            selected = resolver(family[0])
        except ValueError:
            selected = None
        if selected is not None and any(selected is item for item in registry.values()):
            name = getattr(selected, "model_name", "")
            if isinstance(name, str) and name.lower() in family[1]:
                return selected, f"discovered model {name}"

    # Never let the account's implicit default replace an explicit Pro/Argon
    # choice. The shared client boundary must still discover this exact family
    # before it can dispatch the named request.
    return resolved, resolved


def format_research_query(query: str, requested_model: str, model_note: str) -> str:
    return (
        f"{query}\n\n"
        "Deep Research request metadata:\n"
        f"- Requested MCP model alias: {requested_model}\n"
        f"- Transport model selection: {model_note}\n"
        "The client enforces this model selection; report capability limits "
        "rather than claiming that this text selected a different model."
    )


class null_scope:
    """Context manager fallback for test doubles and older clients."""

    def __enter__(self):
        return None

    def __exit__(self, exc_type, exc_value, traceback):
        return False


def _input_rejected(message: str) -> DomainResult[LongOperationData]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
        details={"service": "research"},
    )


def _capability_unavailable(request: ResearchRequest) -> DomainResult[LongOperationData]:
    return DomainResult.failure(
        DomainErrorCode.CAPABILITY_UNAVAILABLE,
        "The Gemini Web client does not expose the native Deep Research start API.",
        data=LongOperationData(operation=request.operation, state=OperationState.UNAVAILABLE),
        suggested_action="Update gemini-webapi, or use the compatibility gemini_deep_research tool.",
        operation_state=OperationState.UNAVAILABLE,
        verification_status="capability_not_available",
        details={"service": "research"},
    )


def _failure_from_exception(
    error: BaseException,
    request: ResearchRequest,
    *,
    operation_id: str | None = None,
    plan: Any = None,
    chat: Any = None,
    failure_phase: str | None = None,
) -> DomainResult[LongOperationData]:
    details = {"service": "research", "exception_type": type(error).__name__,
               "failure_phase": failure_phase or "unknown", "failure_reason": _safe_research_failure_reason(error)}
    if isinstance(error, _ResearchPlanRejectedError):
        data = research_operation_data(
            OperationState.FAILED, operation=request.operation, operation_id=operation_id, plan=plan, chat=chat,
        )
        return DomainResult.failure(
            DomainErrorCode.UPSTREAM_REJECTED,
            str(error) or "The original research request was rejected.",
            data=data, operation_state=OperationState.FAILED, verification_status="plan_rejected",
            retryable=False, details=details,
        )
    if isinstance(error, ResearchCleanupPreconditionError):
        data = research_operation_data(
            OperationState.FAILED, operation=request.operation, operation_id=operation_id, plan=plan, chat=chat,
        )
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "Research confirmation was not sent because a chat ID or durable cleanup policy was unavailable.",
            data=data, operation_state=OperationState.FAILED, verification_status="start_not_attempted",
            details=details,
        )
    classified = result_from_exception(error, logger=_safe_failure_logger, operation=request.operation)
    failure = classified.error
    assert failure is not None
    data = research_operation_data(
        classified.meta.operation_state,
        operation=request.operation,
        operation_id=operation_id,
        plan=plan,
        chat=chat,
    )
    return DomainResult.failure(
        failure.code,
        failure.message,
        data=data,
        retryable=failure.retryable,
        suggested_action=failure.suggested_action,
        operation_state=classified.meta.operation_state,
        request_id=classified.meta.request_id,
        diagnostic_id=classified.meta.diagnostic_id,
        verification_status=classified.meta.verification_status,
        details=details,
    )


def _safe_research_failure_reason(error: BaseException) -> str:
    """Classify known SDK errors without returning previews, identifiers, or exception text."""
    text = str(error)
    prefixes = (
        ("Gemini did not return a deep research plan.", "plan_missing"),
        ("Failed to generate contents. No output data found in response.", "no_output"),
        ("Gemini returned no usable output for deep research.", "research_no_output"),
        ("Permission denied. Account status:", "account_restricted"),
        ("The connection to Gemini was lost while generating the response, and recovery timed out.",
         "generation_recovery_timeout"),
        ("Cannot poll deep research: the plan carries no chat id.", "research_chat_id_missing"),
    )
    for prefix, code in prefixes:
        if text.startswith(prefix):
            return code
    if " is not available for use. Account status:" in text:
        return "model_unavailable"
    return "unknown"
