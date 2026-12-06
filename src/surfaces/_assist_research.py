"""Research start and derivative report handlers for the assist surface."""

import logging

import re

from pathlib import Path

from typing import Annotated, Any, Literal, Optional

from urllib.parse import urlsplit

from pydantic import Field

from .. import __version__

from ..adapters import (
    Context,
    MCPServer,
    TextContent,
    append_artifact_block,
    attach_domain_result,
    domain_error_boundary,
    domain_failure_text,
    domain_text,
    make_progress_callback,
    report_tool_progress,
)

from ..client_wrapper import (
    cleanup_due_remote_chats,
    create_session,
    finalize_remote_chat_cleanup_from_response,
    finalize_remote_chat_cleanup,
    get_gemini_client,
    init_startup_infrastructure,
    initialize_client,
    lookup_session,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
    send_session_message,
    send_session_message_stream,
    server_lifespan,
)

from ..constants import normalize_model_alias, resolve_model_name

from ..domain import DomainErrorCode, DomainResult, LongOperationData, OperationState, result_from_exception

from ..services.search import response_evidence

from ..services import (
    DEFAULT_MAX_RESULTS,
    MAX_UNDERSTAND_INPUTS,
    ChatOperationData,
    ChatRequest,
    ChatService,
    ChatServiceDependencies,
    GroundingState,
    ResearchRequest,
    ResearchService,
    ResearchServiceDependencies,
    SearchOperationData,
    SearchRequest,
    SearchService,
    SessionMessageRequest,
    StartSessionRequest,
    UnderstandImageRequest,
    UnderstandInput,
    UnderstandInputKind,
    UnderstandOperationData,
    UnderstandRequest,
    UnderstandService,
    observed_backend_from_response,
)

from ..tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE

from ..tools.utils import parse_response

logger = logging.getLogger(__name__)

SERVER_NAME = "gemini_assist_mcp"

from ._assist_runtime import *  # noqa: F401,F403

def _assist_mod():
    from . import assist
    return assist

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

async def _start_research(request: ResearchRequest, *, background: bool) -> DomainResult[LongOperationData]:
    if not request.query.strip():
        return DomainResult.input_rejected("query must not be blank.", suggested_action=None)
    if background:
        from ..services.background import submit_research

        return await submit_research(request)
    return await _assist_mod()._research_service.start(request)

async def _handle_research_report_action(
    *,
    operation_id: str,
    report_action: Literal[
        "list_actions", "webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app",
    ],
    output_dir: str,
) -> list[TextContent]:
    from ..domain import ArtifactResultData, ArtifactState
    from ..services import (
        artifact_exception_result,
        artifact_from_local_path,
        artifact_result,
        artifact_save_failure_result,
    )
    from ..services.research_reports import resolve_research_report
    from ..tools.research import (
        _create_research_report_artifact,
        _fetch_deep_research_immersive_report,
        _research_artifact_kind,
        _research_report_actions_payload,
    )

    source, unavailable = await _assist_mod().resolve_research_report(
        chat_id=None,
        operation_id=operation_id,
        client_provider=get_gemini_client,
        client_initializer=initialize_client,
        fetch_report=_fetch_deep_research_immersive_report,
    )
    if source is None:
        assert unavailable is not None
        return domain_text(
            unavailable,
            domain_failure_text(unavailable)
            if not unavailable.ok
            else f"Report unavailable. Use get-operation with operation_id={operation_id}.",
            use_result_data=True,
        )
    if not source.account_matches():
        return domain_text(
            DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
            "Report account changed.",
            use_result_data=True,
        )
    if report_action == "list_actions":
        payload = _research_report_actions_payload(source.output, source.chat_id)
        if source.operation_id:
            payload.update(operation_id=source.operation_id, report_source="verified_local_artifact")
        result = DomainResult.success(payload, verification_status="research_artifact_verified")
        actions = ", ".join(f"`{action['type']}`" for action in payload["actions"])
        return domain_text(result, f"Local report actions for operation_id={operation_id}: {actions}.",
                           use_result_data=True)
    chat_id = source.chat_id
    try:
        artifact = _create_research_report_artifact(
            report_output=source.output,
            artifact_type=report_action,
            chat_id=chat_id,
            output_dir=output_dir,
        )
        if source.operation_id:
            artifact.update(operation_id=source.operation_id, report_source="verified_local_artifact")
    except OSError as error:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            request_model=report_action,
            effective_backend="MCP local renderer",
            observed_backend="filesystem",
            source_chat_id=chat_id,
            media_type="research_report",
        )
        return domain_text(
            artifact_save_failure_result(error, data, logger=logger, operation="gemini_research"),
            "Research report artifact creation failed. Check the output directory and retry.",
            use_result_data=True,
        )
    except Exception as error:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            request_model=report_action,
            effective_backend="MCP local renderer",
            source_chat_id=chat_id,
            media_type="research_report",
        )
        return domain_text(
            artifact_exception_result(error, data, logger=logger, operation="gemini_research"),
            "Research report artifact creation failed.",
            use_result_data=True,
        )
    if not source.account_matches():
        return domain_text(
            DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Report account changed."),
            "Report account changed.",
            use_result_data=True,
        )
    typed_artifact = artifact_from_local_path(
        _research_artifact_kind(artifact["path"]),
        artifact["path"],
        title=artifact["title"],
        source_chat_id=chat_id,
        request_model=report_action,
        effective_backend="MCP local renderer",
        observed_backend="filesystem",
    )
    data = ArtifactResultData(
        state=typed_artifact.state,
        artifacts=(typed_artifact,),
        request_model=report_action,
        effective_backend="MCP local renderer",
        observed_backend="filesystem",
        source_chat_id=chat_id,
        media_type="research_report",
    )
    save_failures = ("post_write_verification",) if typed_artifact.state == ArtifactState.FAILED else ()
    artifact_domain_result = artifact_result(data, save_failures=save_failures)
    text = (f"Saved research {report_action} from operation_id={operation_id}."
            if artifact_domain_result.ok else domain_failure_text(artifact_domain_result))
    content = domain_text(artifact_domain_result, text, use_result_data=True)
    return append_artifact_block(content, data.artifacts, compact=True)

__all__ = ['_render_research_start', '_start_research', '_handle_research_report_action']
