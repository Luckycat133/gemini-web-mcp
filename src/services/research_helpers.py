"""Helper functions and result builders for the Deep Research service."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .research import ResearchRequest

from gemini_web_core.constants import (
    is_research_refusal_reply as is_research_refusal_reply,
    resolve_model_name as resolve_model_name,
)
from gemini_web_core.infrastructure.rpc_contracts import (
    execute_contract as execute_contract,
    get_contract as get_contract,
)
from gemini_web_core.infrastructure.rpc_parsers import (
    parse_contract_body as parse_contract_body,
    parse_rpc_envelope as parse_rpc_envelope,
)
from gemini_web_core.services.deadlines import await_before_deadline as await_before_deadline

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
    result_from_exception,
)
from .research_plan_recovery import (
    _ResearchPlanRejectedError as _ResearchPlanRejectedError,
    _ResearchPlanRejection as _ResearchPlanRejection,
    _has_ready_research_document as _has_ready_research_document,
    _research_mod as _research_mod,
    _resolve_patch as _resolve_patch,
    _safe_research_failure_reason as _safe_research_failure_reason,
    create_deep_research_plan as create_deep_research_plan,
    format_research_query as format_research_query,
    is_capability_probe_false_negative as is_capability_probe_false_negative,
    is_default_deep_research_transport as is_default_deep_research_transport,
    nonempty_identifier as nonempty_identifier,
    null_scope as null_scope,
    read_existing_research_plan as read_existing_research_plan,
    research_chat_id as research_chat_id,
    research_thinking_scope as research_thinking_scope,
    resolve_deep_research_transport_model as resolve_deep_research_transport_model,
    start_deep_research_with_recovery as start_deep_research_with_recovery,
    start_fresh_research_chat as start_fresh_research_chat,
)

logger = logging.getLogger(__name__)


class _SafeResearchLogger(logging.Logger):
    """Keep the shared error classifier from logging upstream response previews."""

    def error(self, msg: object, *args: Any, **kwargs: Any) -> None:
        if len(args) >= 4:
            logger.error(
                "Research failed request_id=%s diagnostic_id=%s error_type=%s",
                args[1],
                args[2],
                args[3],
            )
        else:
            logger.error("Research failed")


_safe_failure_logger = _SafeResearchLogger(__name__ + ".safe")


class ResearchCleanupPreconditionError(RuntimeError):
    """A research confirmation cannot proceed without durable cleanup evidence."""


class _NativeResearchOutcomeUnknown(RuntimeError):
    """A native Send may have reached Gemini before browser observation failed."""


@dataclass(frozen=True)
class DeepResearchStart:
    """Outcome of one shared Deep Research plan/start phase run."""

    chat: Any
    plan: Any | None = None
    start_output: Any | None = None
    timed_out: DomainResult[LongOperationData] | None = None
    error: BaseException | None = None
    start_attempted: bool = False
    failure_phase: str | None = None


def has_native_research_api(client: Any) -> bool:
    """Report whether the client exposes the native plan/start/wait API."""
    return all(
        hasattr(client, attr)
        for attr in (
            "create_deep_research_plan",
            "start_deep_research",
            "wait_for_deep_research",
        )
    )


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
        and bool(getattr(document, "ready", False))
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
    if isinstance(start.error, _NativeResearchOutcomeUnknown):
        return True
    return bool(
        start.error is not None
        and not isinstance(start.error, _ResearchPlanRejectedError)
        and start.failure_phase == "plan"
        and research_chat_id(plan=start.plan, chat=start.chat, response=start.start_output)
    )


def research_unknown_result(operation: str, operation_id: str, plan: Any, chat: Any) -> DomainResult[LongOperationData]:
    data = research_operation_data(
        OperationState.PARTIAL, operation=operation, operation_id=operation_id, plan=plan, chat=chat
    )
    return DomainResult.success(
        data,
        operation_state=OperationState.PARTIAL,
        verification_status="start_outcome_unverified",
        warnings=(
            DomainWarning(
                code="research_outcome_unknown",
                message="The research request was sent, but its outcome could not be verified; do not start it again.",
                suggested_action="Inspect the same operation handle later; do not start duplicate research.",
            ),
        ),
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
    details = {
        "service": "research",
        "exception_type": type(error).__name__,
        "failure_phase": failure_phase or "unknown",
        "failure_reason": _safe_research_failure_reason(error),
    }
    if isinstance(error, _ResearchPlanRejectedError):
        data = research_operation_data(
            OperationState.FAILED, operation=request.operation, operation_id=operation_id, plan=plan, chat=chat
        )
        return DomainResult.failure(
            DomainErrorCode.UPSTREAM_REJECTED,
            str(error) or "The original research request was rejected.",
            data=data,
            operation_state=OperationState.FAILED,
            verification_status="plan_rejected",
            retryable=False,
            details=details,
        )
    if isinstance(error, ResearchCleanupPreconditionError):
        data = research_operation_data(
            OperationState.FAILED, operation=request.operation, operation_id=operation_id, plan=plan, chat=chat
        )
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "Research confirmation was not sent because a chat ID or durable cleanup policy was unavailable.",
            data=data,
            operation_state=OperationState.FAILED,
            verification_status="start_not_attempted",
            details=details,
        )
    classified = _resolve_patch("result_from_exception", result_from_exception)(
        error, logger=_resolve_patch("_safe_failure_logger", _safe_failure_logger), operation=request.operation
    )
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
