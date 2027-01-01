"""Response rendering and operation-lookup helpers for gemini_assist_mcp."""

from __future__ import annotations

import re
from typing import Any, Callable, Literal, Optional

from ..adapters import (
    TextContent,
    append_artifact_block,
    attach_domain_result,
    domain_failure_text,
    domain_text,
)
from ..adapters.artifacts import omit_saved_preview
from ..domain import DomainErrorCode, DomainResult, LongOperationData, OperationState
from ..services import (
    ChatOperationData,
    GroundingState,
    SearchOperationData,
    UnderstandOperationData,
    observed_backend_from_response,
)
from ..services.search import response_evidence
from ..tools.utils import parse_response

# Gemini appends these interactive suggestion cards after the visible reply.
_TRAILING_FOLLOW_UPS = re.compile(r'(?:\s*<FollowUp label="[^"]*" query="[^"]*"\s*/>)+\s*$')


def _invalid_argument(message: str) -> DomainResult[None]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
    )


def _compose_ask_message(prompt: str, context: Optional[str]) -> str:
    """Combine the prompt with optional context for one shared-chat request."""
    message = prompt
    stripped_context = (context or "").strip()
    if stripped_context:
        message = f"{message}\n\n---\n\nContext:\n{stripped_context}"
    return message


def _render_ask_response(
    result: DomainResult[ChatOperationData],
    model: str,
    *,
    session_id: str | None = None,
    show_session_id: bool = False,
    compact: bool = False,
) -> list[TextContent]:
    if not result.ok:
        if session_id is None:
            return domain_text(result, domain_failure_text(result), use_result_data=True)
        data: dict[str, Any] = {"session_id": session_id}
        if result.data is not None:
            data["lifecycle"] = result.data.lifecycle
        text = domain_failure_text(result)
        if show_session_id:
            text += f"\nSession handle: {session_id}"
        return domain_text(result, text, data=data)
    assert result.data is not None
    evidence = response_evidence(
        result.data.responses,
        result.data.response,
        stream_text=result.data.stream_text,
        observed_at=result.meta.observed_at,
    )
    final_text = getattr(result.data.response, "text", "")
    display_text = final_text if isinstance(final_text, str) and final_text else result.data.stream_text
    data = {
        "requested_model": result.data.requested_model,
        "effective_model": result.data.effective_model,
        "observed_backend": observed_backend_from_response(result.data.response),
        "lifecycle": result.data.lifecycle,
        "grounding_state": evidence.grounding_state,
        "sources": evidence.sources,
        "observed_source_count": evidence.observed_source_count,
        "observed_at": evidence.observed_at,
        "model_selection": result.data.model_selection,
    }
    if session_id is not None:
        data["session_id"] = session_id
    if not compact:
        data["answer"] = evidence.answer
    if compact:
        display_text = _TRAILING_FOLLOW_UPS.sub("", display_text).rstrip()
        missing_sources = [source.url for source in evidence.sources if source.url not in display_text]
        if missing_sources:
            display_text += "\n\nSources:\n" + "\n".join(f"- {url}" for url in missing_sources)
    content = parse_response(
        result.data.response,
        model,
        text_override=display_text,
        show_remote_chat_id=not compact or result.data.lifecycle.retain_chat,
    )
    if show_session_id:
        handle = f"Session handle: {session_id}"
        if compact:
            content[0] = content[0].model_copy(update={"text": f"{content[0].text}\n\n{handle}".lstrip()})
        else:
            content.append(TextContent(type="text", text=handle))
    return attach_domain_result(content, result, data=data)


def _render_search_result(data: SearchOperationData) -> list[TextContent]:
    """Present the grounded-search answer without contradicting structured state."""
    sections: list[str] = []
    answer = data.answer.strip()
    if answer:
        sections.append(answer)
    else:
        sections.append("No answer was returned for this search.")
    if data.sources:
        lines = ["Sources:"]
        for index, source in enumerate(data.sources, 1):
            title = (source.title or "").strip()
            role = " [retrieved; support unverified]" if source.role == "retrieved_only" else ""
            lines.append(f"{index}. {source.url}" + (f" — {title}" if title else "") + role)
        if data.observed_source_count is not None and data.observed_source_count > len(data.sources):
            lines.append(f"({data.observed_source_count - len(data.sources)} more sources observed)")
        sections.append("\n".join(lines))
    elif data.grounding_state == GroundingState.ANSWER_ONLY:
        sections.append("No source evidence was observed for this answer.")
    footer = f"Grounding state: {data.grounding_state.value}"
    if data.observed_at:
        footer += f"\nObserved at: {data.observed_at}"
    sections.append(footer)
    return [TextContent(type="text", text="\n\n".join(sections))]


def _render_understand_result(data: UnderstandOperationData) -> list[TextContent]:
    """Present the understanding analysis and per-input outcomes together."""
    sections: list[str] = []
    analysis = data.analysis.strip()
    sections.append(analysis or "No analysis was returned for this request.")
    if data.inputs:
        lines = ["Inputs:"]
        for outcome in data.inputs:
            line = f"- [{outcome.id or '(missing id)'}] {outcome.kind}: {outcome.outcome.value}"
            if outcome.detail:
                line += f" ({outcome.detail})"
            lines.append(line)
        sections.append("\n".join(lines))
    return [TextContent(type="text", text="\n\n".join(sections))]


def _render_understand_response(
    result: DomainResult[UnderstandOperationData],
    *,
    compact: bool = False,
) -> list[TextContent]:
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result), use_result_data=True)
    content = _render_understand_result(result.data)
    if compact:
        data = result.to_dict()["data"]
        data.pop("analysis", None)
        return attach_domain_result(content, result, data=data)
    return attach_domain_result(content, result, use_result_data=True)


def _render_research_start(data: LongOperationData) -> list[TextContent]:
    """Present the started research handle without contradicting structured state."""
    sections: list[str] = [f"Deep Research is {data.state.value}."]
    if data.title:
        sections.append(f"Title: {data.title}")
    if data.operation_id:
        sections.append(f"Operation handle: {data.operation_id}")
    if data.upstream_operation_id:
        sections.append(f"Upstream research ID: {data.upstream_operation_id}")
    if data.upstream_chat_id:
        sections.append(f"Upstream chat ID: {data.upstream_chat_id}")
    if data.state in {OperationState.QUEUED, OperationState.RUNNING}:
        sections.append("This call returned immediately and did not wait for the final report.")
    elif data.state is OperationState.ACCEPTED:
        sections.append("The task was accepted; upstream progress has not yet been verified.")
    elif data.state is OperationState.PARTIAL:
        sections.append("No ready research report was observed; completion is not verified.")
    elif data.state is OperationState.COMPLETED and not data.report_available:
        sections.append("The upstream run completed, but this start call did not return a report.")
    return [TextContent(type="text", text="\n".join(sections))]


async def _handle_research_operation_lookup(
    *,
    action: Literal["status", "result"],
    operation_id: Optional[str],
    include_text: bool,
    client_provider: Callable[[], Any],
    client_initializer: Callable[[], Any],
    finalize_cleanup: Callable[..., Any],
) -> list[TextContent]:
    result: DomainResult[Any]
    if not operation_id or not operation_id.strip():
        result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "operation_id is required.")
    else:
        from gemini_web_core.infrastructure.operation_store import OperationStore
        from ..services.operations import OperationService

        service = OperationService(
            OperationStore(),
            client_provider,
            client_initializer,
            finalize_cleanup,
        )
        result = await (
            service.get_status(operation_id)
            if action == "status"
            else service.get_result(operation_id)
        )
    omitted = False
    if action == "result" and not include_text:
        result, omitted = omit_saved_preview(result)
    data = result.data
    text = f"Operation {data.operation_id}: {data.state.value}." if result.ok and data else domain_failure_text(result)
    if data and data.report:
        text += f"\n\n{data.report}"
    elif omitted:
        text += "\nFull report in verified local artifact."
    content = domain_text(result, text, use_result_data=True)
    return append_artifact_block(content, data.artifacts) if data and data.artifacts else content
