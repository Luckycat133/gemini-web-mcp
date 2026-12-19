"""Helper functions and recovery utilities for the Deep Research service."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .research import ResearchRequest

from gemini_web_core.constants import is_research_refusal_reply, resolve_model_name
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.services.deadlines import await_before_deadline

from ..domain import (
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    LongOperationData,
    OperationState,
    result_from_exception,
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


class _ResearchPlanRejection:
    """Typed marker for a rejected Deep Research plan returned by RPC."""

    def __init__(self, metadata: tuple[str, str, str]) -> None:
        self.metadata = metadata


class _ResearchPlanRejectedError(RuntimeError):
    """Raised when Gemini rejects a Deep Research plan."""

    def __init__(self, cid: str | None = None, message: str = "") -> None:
        super().__init__(message)
        self.cid = cid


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


def _research_mod():
    import sys
    return sys.modules.get("src.services.research")


def _resolve_patch(name: str, fallback: Any) -> Any:
    mod = _research_mod()
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback

def _has_ready_research_document(response: Any) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", None)
    return bool(getattr(document, "ready", False)) and isinstance(content, str) and bool(content.strip())


def research_thinking_scope(
    client: Any,
    research_model: Any,
    resolved_model: str,
    thinking_level: str,
) -> Any:
    """Resolve the thinking scope for one Deep Research start request."""
    if is_default_deep_research_transport(research_model):
        return _resolve_patch("null_scope", null_scope)()
    thinking_scope = getattr(client, "thinking_scope", None)
    if thinking_scope is None:
        return _resolve_patch("null_scope", null_scope)()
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
    contract = _resolve_patch("get_contract", get_contract)("research.chat_plan")
    response = await _resolve_patch("execute_contract", execute_contract)(client, contract.key, chat_id=cid)
    if getattr(response, "status_code", None) != 200:
        return None
    envelope = _resolve_patch("parse_rpc_envelope", parse_rpc_envelope)(getattr(response, "text", "") or "", contract.rpc_id)
    if envelope.reject_code is not None or not envelope.parsed or not envelope.bodies:
        return None
    parsed = _resolve_patch("parse_contract_body", parse_contract_body)(contract, envelope.bodies[0], chat_id=cid)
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
                and not _has_ready_research_document(last_output)):
            try:
                recovered = await _resolve_patch("read_existing_research_plan", read_existing_research_plan)(client, cid)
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
        return await _resolve_patch("await_before_deadline", await_before_deadline)(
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
    resolved = _resolve_patch("resolve_model_name", resolve_model_name)(normalized)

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
