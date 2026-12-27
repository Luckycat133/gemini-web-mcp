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
from .research_helpers import format_research_query as format_research_query
from .research_helpers import research_chat_id as research_chat_id
from .research_helpers import research_timed_out_result as research_timed_out_result

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
    new_operation_id,
)
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.rpc_contracts import (
    execute_contract as execute_contract,
    get_contract as get_contract,
)
from gemini_web_core.infrastructure.rpc_parsers import (
    parse_contract_body as parse_contract_body,
    parse_rpc_envelope as parse_rpc_envelope,
)
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from gemini_web_core.services.deadlines import consume_finished_task as consume_finished_task
from gemini_web_core.services.model_policy import model_policy_scope

from .research_helpers import (
    _safe_failure_logger as _safe_failure_logger,
    create_deep_research_plan as create_deep_research_plan,
    is_capability_probe_false_negative as is_capability_probe_false_negative,
    is_research_refusal_reply as is_research_refusal_reply,
    null_scope as null_scope,
    resolve_model_name as resolve_model_name,
    result_from_exception as result_from_exception,
    ResearchCleanupPreconditionError,
    _ResearchPlanRejectedError as _ResearchPlanRejectedError,
    _ResearchPlanRejection,
    _capability_unavailable,
    _failure_from_exception,
    _has_ready_research_document,
    _input_rejected,
    has_native_research_api,
    is_default_deep_research_transport,
    operation_state_from_upstream,
    read_existing_research_plan,
    research_domain_result,
    research_operation_data,
    research_start_outcome_unknown,
    research_thinking_scope,
    research_unknown_result,
    resolve_deep_research_transport_model,
    start_deep_research_with_recovery,
    start_fresh_research_chat as start_fresh_research_chat,
    upstream_state,
)
from .research_checkpoints import (
    ResearchCleanupCheckpoints as ResearchCleanupCheckpoints,
    make_research_cleanup_checkpoints as make_research_cleanup_checkpoints,
    research_cleanup_checkpoint as research_cleanup_checkpoint,
    research_late_cleanup_checkpoint as research_late_cleanup_checkpoint,
)
from .research_execution import (
    _native_research_model_label as _native_research_model_label,
    _run_native_research_start as _run_native_research_start,
    native_research_enabled as native_research_enabled,
    run_deep_research_start_phase as run_deep_research_start_phase,
)

logger = logging.getLogger(__name__)


class _SafeResearchLogger(logging.Logger):
    """Keep the shared error classifier from logging upstream response previews."""

    def error(self, msg: object, *args: Any, **kwargs: Any) -> None:
        if len(args) >= 4:
            logger.error("Research failed request_id=%s diagnostic_id=%s error_type=%s", args[1], args[2], args[3])
        else:
            logger.error("Research failed")


RESEARCH_CLEANUP_SOURCE = "gemini_research"
RESEARCH_DEFERRED_CLEANUP_SECONDS = 1800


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

    async def start(
        self, request: ResearchRequest, *, worker_token: str | None = None
    ) -> DomainResult[LongOperationData]:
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
                if (
                    record is None
                    or record.operation != request.operation
                    or not store.is_worker_owner(operation_id, worker_token)
                ):
                    return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Worker ownership was not verified.")
                created = record.phase == "created"
            else:
                record, created = store.create_or_get(
                    operation_id,
                    request.operation,
                    retain_chat=request.retain_chat,
                    delete_after_seconds=request.delete_after_seconds,
                    requested_model=request.model,
                    thinking_level=request.thinking_level,
                )
        except Exception:
            logger.exception("Unable to persist research operation metadata")
            return DomainResult.failure(
                DomainErrorCode.INTERNAL_ERROR,
                "Unable to persist research operation metadata; research was not started.",
                verification_status="operation_not_persisted",
            )
        if not operation_account_matches(record):
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            )
        if not created:
            recoverable_plan = bool(
                record.phase == "plan_outcome_unverified"
                and record.upstream_chat_id
                and record.cleanup_protected
                and record.requested_model
                and record.thinking_level
            )
            if store.clock() - record.created_at >= RETENTION_SECONDS and not recoverable_plan:
                return DomainResult.failure(
                    DomainErrorCode.INVALID_ARGUMENT,
                    "The operation handle has expired.",
                    verification_status="operation_expired",
                )
            if record.operation != request.operation:
                return _input_rejected("operation_id is already used by a different operation.")
            if recoverable_plan:
                return await self._resume_existing_plan(store, record)
            data = LongOperationData(
                operation=record.operation,
                state=OperationState(record.state),
                operation_id=record.operation_id,
                upstream_chat_id=record.upstream_chat_id,
                upstream_operation_id=record.upstream_operation_id,
                continuation_possible=bool(record.upstream_chat_id),
                report_available=False,
            )
            existing = research_domain_result(data)
            return replace(
                existing,
                meta=replace(existing.meta, verification_status=record.verification_status),
                warnings=(
                    *existing.warnings,
                    DomainWarning(
                        code="operation_already_exists",
                        message="The handle was already claimed; no new research was started.",
                    ),
                ),
            )

        try:
            client = await self._prepare_client(record)
        except Exception as error:
            result = _failure_from_exception(error, request, operation_id=operation_id, failure_phase="initialization")
            store.update(
                operation_id,
                state=result.meta.operation_state.value,
                phase="initialization_failed",
                verification_status=result.meta.verification_status,
            )
            if operation_account_matches(record):
                store.release_cleanup(operation_id)
            return result

        if not operation_account_matches(record):
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            )
        if not has_native_research_api(client):
            store.update(
                operation_id,
                state=OperationState.UNAVAILABLE.value,
                phase="capability_unavailable",
                verification_status="capability_not_available",
            )
            store.release_cleanup(operation_id)
            return _capability_unavailable(request)

        research_model, model_note = resolve_deep_research_transport_model(request.model, client)

        checkpoints = make_research_cleanup_checkpoints(
            store,
            record,
            retain_chat=request.retain_chat,
            delete_after_seconds=request.delete_after_seconds,
            source=request.cleanup_source,
            schedule_chat_cleanup=self._dependencies.schedule_chat_cleanup,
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
            claim_confirmation=lambda: (
                operation_account_matches(record)
                and (worker_token is None or store.is_worker_owner(operation_id, worker_token))
                and store.claim_research_confirmation(operation_id, expected_phase="plan_created")
            ),
        )
        if not operation_account_matches(record) or (
            worker_token is not None and not store.is_worker_owner(operation_id, worker_token)
        ):
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            )
        if start.timed_out is not None:
            result = start.timed_out
        elif start.error is not None:
            if research_start_outcome_unknown(start):
                result = research_unknown_result(request.operation, operation_id, start.plan, start.chat)
            else:
                result = _failure_from_exception(
                    start.error,
                    request,
                    operation_id=operation_id,
                    plan=start.plan,
                    chat=start.chat,
                    failure_phase=start.failure_phase,
                )
        else:
            state = (
                OperationState.COMPLETED
                if _has_ready_research_document(start.start_output)
                else operation_state_from_upstream(getattr(start.start_output, "state", None))
            )
            if state is OperationState.COMPLETED:
                document = getattr(start.start_output, "deep_research_document", None)
                content = getattr(document, "content", "")
                if not (getattr(document, "ready", False) and isinstance(content, str) and content.strip()):
                    state = OperationState.PARTIAL
            data = research_operation_data(
                state,
                operation=request.operation,
                operation_id=operation_id,
                plan=start.plan,
                chat=start.chat,
                response=start.start_output,
                latest_upstream_state=upstream_state(getattr(start.start_output, "state", None)),
                poll_count=0,
            )
            result = research_domain_result(data)
        assert result.data is not None
        try:
            store.update(
                operation_id,
                state=result.data.state.value,
                phase=(
                    "plan_outcome_unverified"
                    if start.failure_phase == "plan"
                    and (research_start_outcome_unknown(start) or start.timed_out is not None)
                    else "start_returned"
                ),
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
                return DomainResult.failure(
                    DomainErrorCode.INTERNAL_ERROR, "The original research operation could not be read back."
                )
            saved = await OperationService(
                store,
                self._dependencies.client_provider,
                self._dependencies.client_initializer,
                self._dependencies.finalize_chat_cleanup,
                worker_token=worker_token,
            ).save_report(current, getattr(start.start_output, "deep_research_document", None))
            saved_data = saved.data
            return DomainResult(
                ok=saved.ok,
                data=(
                    replace(
                        result.data,
                        state=saved_data.state,
                        report_available=saved_data.report_available,
                        cleanup=saved_data.cleanup,
                        continuation_possible=not saved_data.report_available,
                    )
                    if saved_data is not None
                    else None
                ),
                error=saved.error,
                warnings=saved.warnings,
                meta=saved.meta,
            )
        definitely_failed = (
            start.error is not None and not start.start_attempted and not research_start_outcome_unknown(start)
        ) or (
            start.error is None
            and start.timed_out is None
            and result.data.state in {OperationState.FAILED, OperationState.CANCELLED}
        )
        if definitely_failed and not request.retain_chat and operation_account_matches(record):
            try:
                store.release_cleanup(operation_id)
                if result.data.upstream_chat_id and self._dependencies.finalize_chat_cleanup is not None:
                    cleanup = await self._dependencies.finalize_chat_cleanup(
                        result.data.upstream_chat_id,
                        retain_chat=False,
                        delete_after_seconds=request.delete_after_seconds,
                        source=request.cleanup_source,
                    )
                    store.update_cleanup(operation_id, cleanup.state.value)
                    result = replace(
                        result,
                        data=replace(
                            result.data,
                            cleanup=cleanup,
                            continuation_possible=cleanup.state.value not in {"completed", "already_completed"},
                        ),
                    )
            except Exception:
                logger.exception("Failed to finalize research cleanup")
                result = replace(
                    result,
                    warnings=(
                        *result.warnings,
                        DomainWarning(
                            code="cleanup_unverified",
                            message="Research chat cleanup was not verified.",
                        ),
                    ),
                )
        return result

    async def _resume_existing_plan(self, store: OperationStore, record: Any) -> DomainResult[LongOperationData]:
        """Confirm an observed original plan once, without submitting its query again."""
        if not operation_account_matches(record):
            return DomainResult.failure(
                DomainErrorCode.CAPABILITY_UNAVAILABLE,
                "Operation account could not be verified.",
                verification_status="account_mismatch_or_unbound",
            )
        original = research_unknown_result(
            record.operation, record.operation_id, None, SimpleNamespace(cid=record.upstream_chat_id)
        )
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
                if (
                    not operation_account_matches(record)
                    or not record.account_key
                    or not store.reject_research_turn(
                        record.operation_id,
                        account_key=record.account_key,
                        chat_id=cid,
                        response_id=rid,
                        candidate_id=rcid,
                    )
                ):
                    return original
                cleanup = None
                if self._dependencies.finalize_chat_cleanup is not None and operation_account_matches(record):
                    try:
                        cleanup = await self._dependencies.finalize_chat_cleanup(
                            cid,
                            retain_chat=record.retain_chat,
                            delete_after_seconds=record.delete_after_seconds,
                            source=record.operation,
                        )
                        if operation_account_matches(record):
                            store.update_cleanup(record.operation_id, cleanup.state.value)
                    except Exception:
                        pass
                data = LongOperationData(
                    operation=record.operation,
                    state=OperationState.FAILED,
                    operation_id=record.operation_id,
                    upstream_chat_id=cid,
                    cleanup=cleanup,
                    error_code="UPSTREAM_REJECTED",
                )
                return DomainResult.failure(
                    DomainErrorCode.UPSTREAM_REJECTED,
                    "The research plan request was rejected.",
                    data=data,
                    operation_state=OperationState.FAILED,
                    verification_status="research_rejection_observed",
                )
            metadata = getattr(plan, "metadata", None)
            if (
                not isinstance(metadata, (list, tuple))
                or len(metadata) < 3
                or metadata[0] != record.upstream_chat_id
                or getattr(plan, "cid", None) != record.upstream_chat_id
                or (record.upstream_response_id and metadata[1] != record.upstream_response_id)
                or (record.upstream_candidate_id and metadata[2] != record.upstream_candidate_id)
            ):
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
                exact = [
                    item for item in registry.values() if str(getattr(item, "model_name", "")).lower() == model.lower()
                ]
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
            with (
                research_thinking_scope(
                    client, model, self._dependencies.resolve_model(record.requested_model), record.thinking_level
                ),
                model_policy_scope("research"),
            ):
                output = await start_deep_research_with_recovery(
                    client,
                    plan,
                    chat,
                )
            if not operation_account_matches(record):
                return original
            state = (
                OperationState.COMPLETED
                if _has_ready_research_document(output)
                else operation_state_from_upstream(getattr(output, "state", None))
            )
            if getattr(output, "timeout_during_start", False):
                state = OperationState.PARTIAL
            data = research_operation_data(
                state,
                operation=record.operation,
                operation_id=record.operation_id,
                plan=plan,
                chat=chat,
                response=output,
            )
            store.update(
                record.operation_id,
                state=data.state.value,
                phase="confirmation_returned",
                upstream_chat_id=data.upstream_chat_id,
                upstream_operation_id=data.upstream_operation_id,
                verification_status="report_observed" if data.report_available else "start_outcome_unverified",
            )
            result = research_domain_result(data)
            return replace(
                result,
                warnings=(
                    *result.warnings,
                    DomainWarning(
                        code="operation_already_exists",
                        message="The saved plan was confirmed; the new query was ignored.",
                    ),
                ),
            )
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



