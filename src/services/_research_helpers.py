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
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from ..constants import (
    is_research_refusal_reply,
)
from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
)
from ..infrastructure.response_fields import has_ready_research_report
from ..infrastructure.rpc_contracts import get_contract
from .deadlines import await_before_deadline, consume_finished_task as consume_finished_task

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
from ._research_errors import (  # noqa: E402
    is_capability_probe_false_negative as is_capability_probe_false_negative,
    is_default_deep_research_transport as is_default_deep_research_transport,
    resolve_deep_research_transport_model as resolve_deep_research_transport_model,
    format_research_query as format_research_query,
    null_scope as null_scope,
    _input_rejected as _input_rejected,
    _capability_unavailable as _capability_unavailable,
    _failure_from_exception as _failure_from_exception,
    _safe_research_failure_reason as _safe_research_failure_reason,
    research_operation_data as research_operation_data,
    upstream_state as upstream_state,
    operation_state_from_upstream as operation_state_from_upstream,
)

def _research_svc_mod():
    from . import research
    return research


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
    response = await _research_svc_mod().execute_contract(client, contract.key, chat_id=cid)
    if getattr(response, "status_code", None) != 200:
        return None
    envelope = _research_svc_mod().parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
    if envelope.reject_code is not None or not envelope.parsed or not envelope.bodies:
        return None
    parsed = _research_svc_mod().parse_contract_body(contract, envelope.bodies[0], chat_id=cid)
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


async def create_deep_research_plan(client: Any, query: str, chat: Any, model: Any):
    try:
        return await client.create_deep_research_plan(query, chat=chat, model=model)
    except Exception as e:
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
                and not has_ready_research_report(last_output)):
            try:
                recovered = await _research_svc_mod().read_existing_research_plan(client, cid)
                if isinstance(recovered, _ResearchPlanRejection):
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    raise _ResearchPlanRejectedError(cid=cid) from None
                if recovered is not None:
                    chat.metadata = list(recovered.metadata)
                    chat.cid, chat.rid, chat.rcid = recovered.metadata[:3]
                    return recovered
            except _ResearchPlanRejectedError:
                raise
            except Exception:
                logger.warning("Research plan readback could not be verified")
        if not is_capability_probe_false_negative(e) or not all(
            hasattr(client, attr)
            for attr in ("_deep_research_preflight", "_collect_research_output")
        ):
            raise

        logger.warning("Deep Research capability probe failed; trying direct research request")
        await client._deep_research_preflight()
        output = await client._collect_research_output(chat, query)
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
):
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
        if cid and hasattr(client, "fetch_latest_chat_response"):
            latest = await client.fetch_latest_chat_response(cid)
        return latest or SimpleNamespace(text="", timeout_during_start=True)

__all__ = ['logger', 'research_thinking_scope', 'has_native_research_api', 'research_start_outcome_unknown', 'research_unknown_result', 'research_domain_result', 'research_timed_out_result', 'read_existing_research_plan', 'create_deep_research_plan', 'start_fresh_research_chat', 'start_deep_research_with_recovery']
