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

from gemini_web_core.constants import (
    gemini_4_model_family,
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
)
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.rpc_contracts import execute_contract as execute_contract, get_contract as get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body as parse_contract_body, parse_rpc_envelope as parse_rpc_envelope
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.deadlines import await_before_deadline, consume_finished_task as consume_finished_task
from gemini_web_core.services.model_policy import model_policy_scope

from .research_helpers import (
    _safe_failure_logger as _safe_failure_logger,
    is_capability_probe_false_negative as is_capability_probe_false_negative,
    is_research_refusal_reply as is_research_refusal_reply,
    null_scope as null_scope,
    resolve_model_name as resolve_model_name,
    result_from_exception as result_from_exception,
    DeepResearchStart,
    ResearchCleanupPreconditionError,
    _NativeResearchOutcomeUnknown,
    _ResearchPlanRejectedError,
    _ResearchPlanRejection,
    _capability_unavailable,
    _failure_from_exception,
    _has_ready_research_document,
    _input_rejected,
    _safe_research_failure_reason,
    create_deep_research_plan,
    format_research_query,
    has_native_research_api,
    is_default_deep_research_transport,
    nonempty_identifier,
    operation_state_from_upstream,
    read_existing_research_plan,
    research_chat_id,
    research_domain_result,
    research_operation_data,
    research_start_outcome_unknown,
    research_thinking_scope,
    research_timed_out_result,
    research_unknown_result,
    resolve_deep_research_transport_model,
    start_deep_research_with_recovery,
    start_fresh_research_chat,
    upstream_state,
)

logger = logging.getLogger(__name__)



class _SafeResearchLogger(logging.Logger):
    """Keep the shared error classifier from logging upstream response previews."""

    def error(self, msg: object, *args: Any, **kwargs: Any) -> None:
        if len(args) >= 4:
            logger.error("Research failed request_id=%s diagnostic_id=%s error_type=%s",
                         args[1], args[2], args[3])
        else:
            logger.error("Research failed")



RESEARCH_CLEANUP_SOURCE = "gemini_research"
RESEARCH_DEFERRED_CLEANUP_SECONDS = 1800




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
            if recoverable_plan:
                return await self._resume_existing_plan(store, record)
            data = LongOperationData(
                operation=record.operation, state=OperationState(record.state),
                operation_id=record.operation_id, upstream_chat_id=record.upstream_chat_id,
                upstream_operation_id=record.upstream_operation_id,
                continuation_possible=bool(record.upstream_chat_id),
                report_available=False,
            )
            existing = research_domain_result(data)
            return replace(
                existing,
                meta=replace(existing.meta, verification_status=record.verification_status),
                warnings=(*existing.warnings, DomainWarning(
                    code="operation_already_exists",
                    message="The handle was already claimed; no new research was started.",
                )),
            )

        try:
            client = await self._prepare_client(record)
        except Exception as error:
            result = _failure_from_exception(error, request, operation_id=operation_id, failure_phase="initialization")
            store.update(operation_id, state=result.meta.operation_state.value, phase="initialization_failed",
                         verification_status=result.meta.verification_status)
            if operation_account_matches(record):
                store.release_cleanup(operation_id)
            return result

        if not operation_account_matches(record):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        if not has_native_research_api(client):
            store.update(operation_id, state=OperationState.UNAVAILABLE.value, phase="capability_unavailable",
                         verification_status="capability_not_available")
            store.release_cleanup(operation_id)
            return _capability_unavailable(request)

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
            claim_confirmation=lambda: operation_account_matches(record)
                and (worker_token is None or store.is_worker_owner(operation_id, worker_token))
                and store.claim_research_confirmation(operation_id, expected_phase="plan_created"),
        )
        if (not operation_account_matches(record)
                or (worker_token is not None and not store.is_worker_owner(operation_id, worker_token))):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        if start.timed_out is not None:
            result = start.timed_out
        elif start.error is not None:
            if research_start_outcome_unknown(start):
                result = research_unknown_result(request.operation, operation_id, start.plan, start.chat)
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
                operation_id, state=result.data.state.value,
                phase=("plan_outcome_unverified"
                       if start.failure_phase == "plan" and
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
        if definitely_failed and not request.retain_chat and operation_account_matches(record):
            try:
                store.release_cleanup(operation_id)
                if result.data.upstream_chat_id and self._dependencies.finalize_chat_cleanup is not None:
                    cleanup = await self._dependencies.finalize_chat_cleanup(
                        result.data.upstream_chat_id, retain_chat=False,
                        delete_after_seconds=request.delete_after_seconds, source=request.cleanup_source,
                    )
                    store.update_cleanup(operation_id, cleanup.state.value)
                    result = replace(result, data=replace(
                        result.data, cleanup=cleanup,
                        continuation_possible=cleanup.state.value not in {"completed", "already_completed"},
                    ))
            except Exception:
                logger.exception("Failed to finalize research cleanup")
                result = replace(result, warnings=(*result.warnings, DomainWarning(
                    code="cleanup_unverified", message="Research chat cleanup was not verified.",
                )))
        return result

    async def _resume_existing_plan(self, store: OperationStore, record: Any) -> DomainResult[LongOperationData]:
        """Confirm an observed original plan once, without submitting its query again."""
        if not operation_account_matches(record):
            return DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Operation account could not be verified.",
                                        verification_status="account_mismatch_or_unbound")
        original = research_unknown_result(record.operation, record.operation_id, None,
                                           SimpleNamespace(cid=record.upstream_chat_id))
        try:
            async def prepare_and_read() -> tuple[Any, Any]:
                client = await self._prepare_client(record)
                if not operation_account_matches(record):
                    return client, None
                return client, await read_existing_research_plan(client, record.upstream_chat_id)

            client, plan = await prepare_and_read()
            if plan is None:
                return original
            if isinstance(plan, _ResearchPlanRejection):
                cid, rid, rcid = plan.metadata
                if (not operation_account_matches(record) or not record.account_key
                        or not store.reject_research_turn(record.operation_id, account_key=record.account_key,
                                                          chat_id=cid, response_id=rid, candidate_id=rcid)):
                    return original
                cleanup = None
                if self._dependencies.finalize_chat_cleanup is not None and operation_account_matches(record):
                    try:
                        cleanup = await self._dependencies.finalize_chat_cleanup(
                            cid, retain_chat=record.retain_chat, delete_after_seconds=record.delete_after_seconds,
                            source=record.operation,
                        )
                        if operation_account_matches(record):
                            store.update_cleanup(record.operation_id, cleanup.state.value)
                    except Exception:
                        pass
                data = LongOperationData(operation=record.operation, state=OperationState.FAILED,
                                         operation_id=record.operation_id, upstream_chat_id=cid,
                                         cleanup=cleanup, error_code="UPSTREAM_REJECTED")
                return DomainResult.failure(DomainErrorCode.UPSTREAM_REJECTED, "The research plan request was rejected.",
                                            data=data, operation_state=OperationState.FAILED,
                                            verification_status="research_rejection_observed")
            metadata = getattr(plan, "metadata", None)
            if (not isinstance(metadata, (list, tuple)) or len(metadata) < 3
                    or metadata[0] != record.upstream_chat_id
                    or getattr(plan, "cid", None) != record.upstream_chat_id
                    or (record.upstream_response_id and metadata[1] != record.upstream_response_id)
                    or (record.upstream_candidate_id and metadata[2] != record.upstream_candidate_id)):
                return original
            model, _note = resolve_deep_research_transport_model(record.requested_model, client)
            # A fallback unspecified model cannot prove preservation of the
            # original selection, so do not confirm on that basis.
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
        except Exception:
            return original

        # A crash after this commit is intentionally not retried: it may have
        # sent the confirmation even when its response was lost.
        if not operation_account_matches(record):
            return original
        if not store.claim_research_confirmation(record.operation_id, expected_phase="plan_outcome_unverified"):
            return original
        try:
            with research_thinking_scope(client, model, self._dependencies.resolve_model(record.requested_model),
                                         record.thinking_level), model_policy_scope("research"):
                output = await start_deep_research_with_recovery(
                    client, plan, chat,
                )
            if not operation_account_matches(record):
                return original
            state = (OperationState.COMPLETED if _has_ready_research_document(output)
                     else operation_state_from_upstream(getattr(output, "state", None)))
            if getattr(output, "timeout_during_start", False):
                state = OperationState.PARTIAL
            data = research_operation_data(state, operation=record.operation, operation_id=record.operation_id,
                                           plan=plan, chat=chat, response=output)
            store.update(record.operation_id, state=data.state.value, phase="confirmation_returned",
                         upstream_chat_id=data.upstream_chat_id, upstream_operation_id=data.upstream_operation_id,
                         verification_status="report_observed" if data.report_available else "start_outcome_unverified")
            result = research_domain_result(data)
            return replace(result, warnings=(*result.warnings, DomainWarning(
                code="operation_already_exists", message="The saved plan was confirmed; the new query was ignored.",
            )))
        except Exception:
            return original

    async def _prepare_client(self, record: Any) -> Any:
        client = self._dependencies.client_provider()
        await self._dependencies.client_initializer()
        if not operation_account_matches(record):
            raise ResearchCleanupPreconditionError("Operation account changed during initialization")
        await self._dependencies.cleanup_due_remote_chats(client)
        if not operation_account_matches(record):
            raise ResearchCleanupPreconditionError("Operation account changed during initialization")
        return client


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
) -> DeepResearchStart:
    from gemini_web_core.client_manager import get_extra_cookies
    from gemini_web_core.infrastructure.account_identity import current_account_key
    from ..infrastructure.native_research_browser import run_native_research_browser

    expected_account = current_account_key()
    raw_client_cookies = getattr(client, "cookies", None)
    client_cookie_map = dict(raw_client_cookies.items()) if raw_client_cookies is not None and hasattr(raw_client_cookies, "items") else {}
    cookies = {**dict(get_extra_cookies()), **client_cookie_map}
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
        if checkpoint is not None:
            checkpointed_cid = checkpoint(plan_obj, chat_obj, None)
        start_attempted = True
        if claim_confirmation is not None and not claim_confirmation():
            return False
        return True

    obs = await run_native_research_browser(
        query,
        model_label,
        cookies,
        account_matches=lambda: bool(expected_account and current_account_key() == expected_account),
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
        chat = start_fresh_research_chat(client, research_model)
        scope = research_thinking_scope(client, research_model, resolved_model, thinking_level)
        with scope, observe_cleanup_frames(observe_identity), model_policy_scope("research"):
            phase = "plan"
            plan = await await_before_deadline(
                create_deep_research_plan(
                    client,
                    format_research_query(query, requested_model, model_note),
                    chat=chat,
                    model=research_model,
                ),
                timeout=None,
                on_late=checkpoint_late,
            )
            if observed_chat is not None and research_chat_id(plan=plan, chat=chat) != observed_chat.cid:
                raise ResearchCleanupPreconditionError("Research chat identity changed")
            phase = "checkpoint"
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
