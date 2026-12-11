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

import logging
from typing import Any

from ..constants import (
    resolve_model_name,
)
from ..domain import (
    DomainErrorCode,
    DomainResult,
    LongOperationData,
    OperationState,
    result_from_exception,
)
from .deadlines import consume_finished_task as consume_finished_task

logger = logging.getLogger(__name__)



from ._research_cleanup import (  # noqa: E402
    _SafeResearchLogger as _SafeResearchLogger,
    _safe_failure_logger as _safe_failure_logger,
    RESEARCH_CLEANUP_SOURCE as RESEARCH_CLEANUP_SOURCE,
    RESEARCH_DEFERRED_CLEANUP_SECONDS as RESEARCH_DEFERRED_CLEANUP_SECONDS,
    ResearchCleanupPreconditionError as ResearchCleanupPreconditionError,
    _NativeResearchOutcomeUnknown as _NativeResearchOutcomeUnknown,
    _ResearchPlanRejection as _ResearchPlanRejection,
    _ResearchPlanRejectedError as _ResearchPlanRejectedError,
    research_cleanup_checkpoint as research_cleanup_checkpoint,
    research_late_cleanup_checkpoint as research_late_cleanup_checkpoint,
    ResearchCleanupCheckpoints as ResearchCleanupCheckpoints,
    make_research_cleanup_checkpoints as make_research_cleanup_checkpoints,
    ResearchServiceDependencies as ResearchServiceDependencies,
    ResearchRequest as ResearchRequest,
    DeepResearchStart as DeepResearchStart,
    nonempty_identifier as nonempty_identifier,
    research_chat_id as research_chat_id,
)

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
        "flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "fast": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "thinking": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash", "gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-3-flash-thinking": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "gemini-3-flash": ("gemini-3-flash", {"gemini-3-flash", "gemini-flash"}),
        "hydrogen": ("hydrogen", {"gemini-4-hydrogen", "gemini-hydrogen"}),
        "4 hydrogen": ("hydrogen", {"gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-hydrogen": ("hydrogen", {"gemini-4-hydrogen", "gemini-hydrogen"}),
        "gemini-4-hydrogen": ("hydrogen", {"gemini-4-hydrogen", "gemini-hydrogen"}),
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
    return DomainResult.input_rejected(message, details={"service": "research"})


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

__all__ = ['logger', 'is_capability_probe_false_negative', 'is_default_deep_research_transport', 'resolve_deep_research_transport_model', 'format_research_query', 'null_scope', '_input_rejected', '_capability_unavailable', '_failure_from_exception', '_safe_research_failure_reason', 'research_operation_data', 'upstream_state', 'operation_state_from_upstream']
