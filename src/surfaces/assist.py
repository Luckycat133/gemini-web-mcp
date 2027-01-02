"""Focused ``gemini_assist_mcp`` surface for task-first Gemini assistance.

This is the dedicated assistance server from the focused-product topology.
It exposes a small, deterministic catalog and delegates every request to the
shared ChatService/SearchService/UnderstandService/ResearchService instead of
keeping a second copy of request construction, parsing, or persistence.
"""

import logging
from dataclasses import replace
from typing import Annotated, Any, Literal, Optional

from pydantic import Field

from .. import __version__
from ..verification import reject_unsupported_verification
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
from gemini_web_core.client_wrapper import (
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
from gemini_web_core.constants import normalize_model_alias, resolve_model_name
from gemini_web_core.infrastructure.account_identity import current_account_key
from ..domain import DomainErrorCode, DomainResult, DomainWarning, LongOperationData, OperationState, result_from_exception
from ..services.attachment_observation import AttachmentObservation, attachments_match
from ..services.search import invalid_reply_result, response_evidence, source_warnings
from ..adapters.source_text import source_block, source_footer
from ..adapters.understanding_text import render_understanding_inputs
from ..services.understanding import (
    PreparedUnderstandInputs, SessionInputProjection, UnderstandingOutcome, input_detail_label,
    input_id_label, normalize_understand_inputs as _normalize_understand_inputs, prepare_understand_inputs,
    project_session_inputs, project_session_rejection,
)
from ..services.understanding_evidence import is_utf8_text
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
    UnderstandOperationData,
    UnderstandRequest,
    UnderstandService,
    observed_backend_from_response,
)
from ..tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE
from ..tools.utils import parse_response

logger = logging.getLogger(__name__)

SERVER_NAME = "gemini_assist_mcp"

mcp = MCPServer(
    lifespan=server_lifespan,
    name=SERVER_NAME,
    version=__version__,
    instructions=f"""
# gemini-assist (v{__version__})

Focused assistance surface: extend an agent with Gemini second opinions,
critique, code/design review, grounded web search, visual or mixed-input
understanding, and asynchronous Deep Research starts. It deliberately exposes
no history, Cookie, Scheduled, Gem, Prompt, or cleanup tools.

## Tools
- **gemini_ask**: ask naturally, including requests to use an available app such as Google Maps
- **gemini_search**: grounded web search with observed source evidence;
  grounding_state is grounded only when observed source evidence supports the selected answer
- **gemini_understand_image**: understand one image from a local path or
  image URI, with the input image keeping a stable artifact identity
- **gemini_understand**: typed mixed-input understanding over text, image
  path/URI, file path/URI, and URL inputs (max 16); each input keeps its id
  and a per-input outcome (accepted, analyzed, skipped, or failed), where
  analyzed means completed analysis acknowledged the input; remote locators also
  require matching observed source evidence, not merely a reference in prose
- **gemini_research**: start one Deep Research run asynchronously and return
  an opaque operation handle with the upstream operation/chat IDs preserved;
  unfinished work gets a finite cleanup grace period; report retrieval cleans
  the chat unless the caller explicitly selected retain_chat=true

## Models
- flash (default), argon for writing or especially difficult reasoning, pro when explicitly needed
- All models support image understanding and reasoning; start search and multimodal work with Flash
- flash-lite is runtime-gated to fresh, same-account basic Flash quota exhaustion; it has no selectable thinking level
- thinking_level: low, medium or high (standard/extended remain low/high aliases)
""",
)


def _build_chat_service() -> ChatService:
    """Bind the shared chat service to the shared client/session seams."""
    return ChatService(
        ChatServiceDependencies(
            client_provider=lambda: get_gemini_client(),
            client_initializer=lambda: initialize_client(),
            cleanup_due_remote_chats=lambda client: cleanup_due_remote_chats(client),
            create_session=lambda *args, **kwargs: create_session(*args, **kwargs),
            lookup_session=lambda session_id: lookup_session(session_id),
            send_session_message=lambda *args, **kwargs: send_session_message(*args, **kwargs),
            send_session_message_stream=lambda *args, **kwargs: send_session_message_stream(*args, **kwargs),
            schedule_response_cleanup=lambda *args, **kwargs: schedule_remote_chat_cleanup_from_response(
                *args,
                **kwargs,
            ),
            schedule_chat_cleanup=lambda *args, **kwargs: schedule_remote_chat_cleanup(*args, **kwargs),
            normalize_model=lambda model: normalize_model_alias(model),
            resolve_model=lambda model: resolve_model_name(model),
            finalize_response_cleanup=lambda response, *, retain_chat, delete_after_seconds, source, expected_account: (
                finalize_remote_chat_cleanup_from_response(
                    response, retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
                    source=source, client=get_gemini_client(), expected_account=expected_account,
                )
            ),
        )
    )


_chat_service = _build_chat_service()
_search_service = SearchService(_chat_service)
_understand_service = UnderstandService(_chat_service)


def _build_research_service() -> ResearchService:
    """Bind the shared research service to the shared client/session seams."""
    return ResearchService(
        ResearchServiceDependencies(
            client_provider=lambda: get_gemini_client(),
            client_initializer=lambda: initialize_client(),
            cleanup_due_remote_chats=lambda client: cleanup_due_remote_chats(client),
            schedule_chat_cleanup=lambda *args, **kwargs: schedule_remote_chat_cleanup(*args, **kwargs),
            resolve_model=lambda model: resolve_model_name(model),
            finalize_chat_cleanup=lambda *args, **kwargs: finalize_remote_chat_cleanup(*args, **kwargs),
        )
    )


_research_service = _build_research_service()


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


def _with_session_input_projection(
    result: DomainResult[ChatOperationData], projection: SessionInputProjection,
) -> DomainResult[ChatOperationData]:
    warnings = (*result.warnings, *projection.warnings)
    meta = replace(result.meta, details={**result.meta.details, "input_outcomes": projection.counts})
    if result.ok and projection.files_changed:
        if not any(warning.code == "input_local_changed" for warning in warnings):
            warnings = (*warnings, DomainWarning(
                code="input_local_changed", message="A local attachment changed; the reply may not describe the current file.",
            ))
        meta = replace(meta, operation_state=OperationState.PARTIAL, verification_status="input_file_identity_changed")
    return replace(result, warnings=warnings, meta=meta)


def _render_ask_response(
    result: DomainResult[ChatOperationData], model: str, *, session_id: str | None = None,
    show_session_id: bool = False, compact: bool = False,
    prepared_inputs: PreparedUnderstandInputs | None = None,
    input_analysis_complete: bool | None = None,
) -> list[TextContent]:
    if result.ok and result.data is not None and result.data.reply is None:
        result = invalid_reply_result(result)
    if not result.ok:
        if session_id is None and prepared_inputs is None:
            return domain_text(result, domain_failure_text(result), use_result_data=True)
        data: dict[str, Any] = ({"session_id": session_id} if session_id is not None else
                                dict(result.to_dict().get("data") or {}))
        if result.data is not None:
            data["lifecycle"] = result.data.lifecycle
        text = domain_failure_text(result)
        if show_session_id:
            text += f"\nSession handle: {session_id}"
        if prepared_inputs is not None:
            projected = project_session_inputs(prepared_inputs, evidence=None,
                                               requested_model=result.data.requested_model if result.data else None)
            result = _with_session_input_projection(result, projected)
            data["inputs"] = projected.outcomes
            if block := render_understanding_inputs(projected.outcomes, warnings=projected.warnings):
                text += "\n\n" + block
        return domain_text(result, text, data=data)
    chat_data = result.data
    assert chat_data is not None
    reply = chat_data.reply
    assert reply is not None
    evidence = response_evidence(chat_data.reply_frames, reply,
                                 answer_override=chat_data.answer_text, observed_at=result.meta.observed_at,
                                 strip_followups=compact)
    if prepared_inputs is not None and not is_utf8_text(evidence.answer):
        return _render_ask_response(invalid_reply_result(result), model, session_id=session_id,
                                    show_session_id=show_session_id, compact=compact,
                                    prepared_inputs=prepared_inputs)
    display_text = evidence.answer
    data = {
        "requested_model": chat_data.requested_model,
        "effective_model": chat_data.effective_model,
        "observed_backend": observed_backend_from_response(reply),
        "lifecycle": chat_data.lifecycle,
        "grounding_state": evidence.grounding_state,
        "sources": evidence.sources,
        "observed_source_count": evidence.observed_source_count,
        "observed_retrieved_only_count": evidence.observed_retrieved_only_count,
        "observed_at": evidence.observed_at,
        "model_selection": chat_data.model_selection,
    }
    if session_id is not None:
        data["session_id"] = session_id
    if not compact:
        data["answer"] = evidence.answer
    display_text += source_footer(evidence.sources)
    if prepared_inputs is not None:
        projected = project_session_inputs(
            prepared_inputs, evidence=evidence,
            complete=input_analysis_complete if input_analysis_complete is not None else result.meta.operation_state is OperationState.COMPLETED,
            requested_model=chat_data.requested_model,
        )
        result = _with_session_input_projection(result, projected)
        data["inputs"] = projected.outcomes
        if block := render_understanding_inputs(projected.outcomes, sources=evidence.sources, warnings=projected.warnings):
            display_text += "\n\n" + block
    if any(warning.code == "input_local_changed" for warning in result.warnings):
        display_text += "\n\nLocal attachment changed; the reply may not describe the current file."
    result = replace(result, warnings=(*result.warnings, *source_warnings(evidence.sources)))
    content = parse_response(
        reply, model, text_override=display_text,
        show_remote_chat_id=not compact or chat_data.lifecycle.retain_chat,
    )
    if show_session_id:
        handle = f"Session handle: {session_id}"
        if compact:
            content[0] = content[0].model_copy(update={"text": f"{content[0].text}\n\n{handle}".lstrip()})
        else:
            content.append(TextContent(type="text", text=handle))
    return attach_domain_result(content, result, data=data)


@mcp.tool(annotations=MUTATES_REMOTE)
@domain_error_boundary("gemini_ask", logger)
async def gemini_ask(
    prompt: str,
    context: Optional[str] = None,
    model: str = "flash",
    thinking_level: str = "standard",
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    gem_id: str | None = None,
    learning_mode: str | None = None,
) -> list[TextContent]:
    """Ask Gemini Chat for answers, writing, web research, or direct app requests.

    Name the app in the prompt. Use observed sources for grounding and verify
    app effects independently. Thinking accepts low/medium/high or standard/extended.
    Supports optional gem_id (from `gemini-web-cli gems list`) and guided
    learning_mode (guided_learning/guided, canvas, interactive_quiz/quiz,
    flashcards, practice_test, study_guide).
    """
    return await _ask_text(
        prompt, context=context, model=model, thinking_level=thinking_level, retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds, gem_id=gem_id, learning_mode=learning_mode,
    )


async def _ask_text(
    prompt: str, *, model: str, thinking_level: str, retain_chat: bool,
    context: str | None = None, delete_after_seconds: int | None = None,
    gem_id: str | None = None, learning_mode: str | None = None, compact: bool = False,
) -> list[TextContent]:
    if not prompt.strip():
        return domain_text(
            _invalid_argument("prompt must not be blank."),
            "Error: prompt must not be blank.",
        )
    if gem_id is not None and not gem_id.strip():
        return domain_text(
            _invalid_argument("gem_id must not be blank when provided."),
            "Error: gem_id must not be blank when provided.",
        )
    cleaned_gem = gem_id.strip() if gem_id is not None else None

    result = await _chat_service.generate_stream(
        ChatRequest(
            message=_compose_ask_message(prompt, context),
            model=model,
            thinking_level=thinking_level,
            learning_mode=learning_mode,
            gem_id=cleaned_gem,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            cleanup_source="gemini_ask",
            include_gem_argument=bool(cleaned_gem),
            include_temporary_argument=False,
        )
    )
    return _render_ask_response(result, model, compact=compact)


def _render_search_result(data: SearchOperationData) -> list[TextContent]:
    """Present the grounded-search answer without contradicting structured state."""
    sections: list[str] = []
    answer = data.answer.strip()
    if answer:
        sections.append(answer)
    else:
        sections.append("No answer was returned for this search.")
    if data.sources:
        sections.append(source_block(data.sources, numbered=True, show_titles=True,
                                     observed_count=data.observed_source_count,
                                     observed_retrieved_only_count=data.observed_retrieved_only_count))
    elif data.grounding_state == GroundingState.ANSWER_ONLY:
        sections.append("No source evidence was observed for this answer.")
    footer = f"Grounding state: {data.grounding_state.value}"
    if data.observed_at:
        footer += f"\nObserved at: {data.observed_at}"
    sections.append(footer)
    return [TextContent(type="text", text="\n\n".join(sections))]


@mcp.tool(annotations=MUTATES_REMOTE)
@domain_error_boundary("gemini_search", logger)
async def gemini_search(
    query: str,
    recency: Optional[str] = None,
    domains: Optional[list[str]] = None,
    language: Optional[str] = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    model: str = "flash",
) -> list[TextContent]:
    """Search the web with Gemini. Returns an answer, observed sources and timestamp.

    grounding_state is grounded only with observed attribution or citation;
    other states are answer_only, unavailable and failed.
    """
    result = await _search_service.search(
        SearchRequest(
            query=query,
            recency=recency,
            domains=tuple(domains or ()),
            language=language,
            max_results=max_results,
            model=model,
        )
    )
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result), use_result_data=True)
    return attach_domain_result(
        _render_search_result(result.data),
        result,
        use_result_data=True,
    )


def _render_understand_result(
    data: UnderstandOperationData, *, warnings: tuple[DomainWarning, ...] = (),
) -> list[TextContent]:
    """Present the exact selected analysis and its per-input evidence."""
    sections = [data.analysis or "No analysis was returned for this request."]
    if block := source_block(data.sources):
        sections.append(block)
    if inputs := render_understanding_inputs(data.inputs, sources=data.sources, warnings=warnings):
        sections.append(inputs)
    return [TextContent(type="text", text="\n\n".join(sections))]


def _render_understand_response(
    result: DomainResult[UnderstandOperationData], *, compact: bool = False,
) -> list[TextContent]:
    if not result.ok or result.data is None:
        text = domain_failure_text(result)
        if result.data is not None and (block := render_understanding_inputs(
                result.data.inputs, sources=result.data.sources, warnings=result.warnings)):
            text += "\n\n" + block
        return domain_text(result, text, use_result_data=True)
    content = _render_understand_result(result.data, warnings=result.warnings)
    if compact:
        data = result.to_dict()["data"]
        data.pop("analysis", None)
        return attach_domain_result(content, result, data=data)
    return attach_domain_result(content, result, use_result_data=True)


@mcp.tool(annotations=MUTATES_REMOTE)
@domain_error_boundary("gemini_understand_image", logger)
async def gemini_understand_image(
    image: str,
    task: Optional[str] = None,
    model: str = "flash",
    thinking_level: str = "standard",
) -> list[TextContent]:
    """Analyze one screenshot, photo or diagram from a local path or HTTP(S) URL.

    Returns analysis, the input artifact and its outcome, and model evidence.
    """
    result = await _understand_service.understand_image(
        UnderstandImageRequest(
            image=image,
            task=task,
            model=model,
            thinking_level=thinking_level,
        )
    )
    return _render_understand_response(result)


@mcp.tool(annotations=MUTATES_REMOTE)
@domain_error_boundary("gemini_understand", logger)
async def gemini_understand(
    task: str,
    inputs: list[UnderstandInput] = Field(max_length=MAX_UNDERSTAND_INPUTS),
    model: str = "flash",
    thinking_level: str = "standard",
) -> list[TextContent]:
    """Analyze up to 16 mixed inputs with one Gemini request.

    Give each input an id and kind. Text uses text, image/file uses path or
    HTTP(S) uri, and url uses url. Outcomes are accepted, analyzed, skipped
    or failed. Analyzed requires a completed answer for that sole input or
    a reference to its [id] in a multi-input answer; remote inputs additionally
    require matching observed source evidence.
    """
    result = await _understand_service.understand(
        UnderstandRequest(
            task=task,
            inputs=tuple(inputs),
            model=model,
            thinking_level=thinking_level,
        )
    )
    return _render_understand_response(result)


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
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query must not be blank.",
                                    verification_status="input_rejected")
    if background:
        from ..services.background import submit_research

        return await submit_research(request)
    return await _research_service.start(request)


@mcp.tool(annotations=DESTRUCTIVE_REMOTE)
@domain_error_boundary("gemini_research", logger)
async def gemini_research(
    query: str = "",
    model: str = "flash",
    thinking_level: str = "standard",
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    operation_id: Optional[str] = None,
    action: Literal["start", "status", "result"] = "start",
    background: bool = True,
    include_text: bool = True,
) -> list[TextContent]:
    """Start AI Plus Deep Research for a durable report from multiple sources.

    Runs in background by default. Use action=status/result with the original
    operation_id after reconnecting. background=false waits for startup.
    Optionally supply op_ plus 32 random lowercase hex digits before starting.
    For seven days the same database reuses that handle and its saved settings.
    Recovery confirms the original plan at most once. Without an observed chat
    ID, the handle prevents duplicate start but cannot recover the remote plan.
    Do not reuse expired handles. Set retain_chat=true to keep the conversation.
    For result, include_text=false omits a preview when the verified file is available.
    """
    if action in {"status", "result"}:
        result: DomainResult[Any]
        if not operation_id or not operation_id.strip():
            result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "operation_id is required.")
        else:
            from gemini_web_core.infrastructure.operation_store import OperationStore
            from ..services.operations import OperationService
            service = OperationService(OperationStore(), get_gemini_client, initialize_client,
                                       finalize_remote_chat_cleanup)
            result = await (service.get_status(operation_id) if action == "status" else service.get_result(operation_id))
        from ..tools.operations import present_legacy_read

        return present_legacy_read(result, include_text=include_text or action == "status")
    result = await _start_research(ResearchRequest(
        query=query, model=model, thinking_level=thinking_level, retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds, operation_id=operation_id,
    ), background=background)
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result), use_result_data=True)
    return attach_domain_result(
        _render_research_start(result.data),
        result,
        use_result_data=True,
    )


async def _ask_notebook(
    message: str, *, model: str, thinking_level: str, notebook_ids: list[str],
    retain_chat: bool, delete_after_seconds: int | None, operation_id: str | None,
) -> list[TextContent]:
    from ..services.background import submit_notebook_chat

    result = await submit_notebook_chat({
        "prompt": message, "model": model, "thinking_level": thinking_level,
        "notebook_ids": notebook_ids,
        "retain_chat": retain_chat, "delete_after_seconds": delete_after_seconds,
    }, operation_id=operation_id)
    handle = result.data.operation_id if result.ok and result.data else None
    text = f"Notebook chat accepted. Operation handle: {handle}" if result.ok and handle else domain_failure_text(result)
    return domain_text(result, text, use_result_data=True)


def _reject_ask(message: str) -> list[TextContent]:
    invalid = _invalid_argument(message)
    return domain_text(invalid, domain_failure_text(invalid), use_result_data=True)


async def _ask_session(
    message: str, *, session_id: str | None, model: str, thinking_level: str,
    retain_chat: bool | None, delete_after_seconds: int | None, recover_only: bool,
    gem_id: str | None = None, learning_mode: str | None = None,
    files: tuple[str, ...] = (), compact: bool = False,
    attachment_observations: tuple[AttachmentObservation, ...] = (),
    prepared_inputs: PreparedUnderstandInputs | None = None,
) -> list[TextContent]:
    created = session_id is None
    if session_id is None:
        cleaned_gem = gem_id.strip() if gem_id is not None else None
        opened = await _chat_service.start_session(StartSessionRequest(
            model=model, thinking_level=thinking_level, learning_mode=learning_mode,
            gem_id=cleaned_gem, retain_chat=bool(retain_chat),
            delete_after_seconds=delete_after_seconds, include_gem_argument=bool(cleaned_gem),
        ))
        if not opened.ok:
            return _render_ask_response(opened, model, compact=compact, prepared_inputs=prepared_inputs)
        assert opened.data is not None and opened.data.session_id is not None
        session_id = opened.data.session_id
    try:
        result = await _chat_service.send_session_stream(SessionMessageRequest(
            session_id=session_id, message=message, recover_only=recover_only,
            files=files, attachment_observations=attachment_observations,
            learning_mode=learning_mode if created else None,
            retain_chat=None if created else retain_chat,
            delete_after_seconds=None if created else delete_after_seconds,
            include_temporary=False, cleanup_source="gemini_ask",
        ))
    except Exception as error:
        # The first call already allocated a handle. Preserve it for the
        # caller even if sending fails after creating the session.
        result = result_from_exception(error, logger=logger, operation="gemini_ask")
    input_analysis_complete = result.ok and result.meta.operation_state is OperationState.COMPLETED
    if result.ok and not attachments_match(files, attachment_observations):
        result = replace(result, warnings=(*result.warnings, DomainWarning(
            code="input_local_changed", message="A local attachment changed; the reply may not describe the current file.",
        )), meta=replace(result.meta, operation_state=OperationState.PARTIAL,
                        verification_status="input_file_identity_changed"))
    display_model = result.data.requested_model if result.data is not None else model
    return _render_ask_response(result, display_model, session_id=session_id, show_session_id=created, compact=compact,
                                prepared_inputs=prepared_inputs, input_analysis_complete=input_analysis_complete)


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
        artifact_result,
        artifact_save_failure_result,
    )
    from ..services.research_reports import resolve_research_report
    from ..tools.research import _fetch_deep_research_immersive_report
    from ..services.research_derivatives import (
        _create_research_report_artifact,
        _verify_research_derivative,
        _research_report_actions_payload,
    )

    source, unavailable = await resolve_research_report(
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
        try:
            payload = _research_report_actions_payload(source.output, source.chat_id)
        except (ValueError, TypeError, UnicodeError):
            failure: DomainResult[Any] = DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
                "The report content could not be interpreted for local derivatives.")
            return domain_text(failure, domain_failure_text(failure), use_result_data=True)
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
        typed_artifact = _verify_research_derivative(artifact)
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
            f"\nShowing {artifact['sources_shown']} of {artifact['source_count']} observed source links."
            if artifact_domain_result.ok else domain_failure_text(artifact_domain_result))
    content = domain_text(artifact_domain_result, text, use_result_data=True)
    return append_artifact_block(content, data.artifacts, compact=True)


_LEAN_MODEL = Literal["helium", "neon", "carbon", "auto"]
_LEAN_THINKING = Literal["low", "medium", "high"]


def register_lean_assist_tools(server: MCPServer) -> None:
    @server.tool(name="ask-gemini", annotations=MUTATES_REMOTE, structured_output=False)
    @domain_error_boundary("ask-gemini", logger)
    async def ask_gemini(
        prompt: str,
        inputs: Annotated[list[str | UnderstandInput], Field(max_length=MAX_UNDERSTAND_INPUTS)] | None = None,
        notebook_ids: list[str] | None = None,
        model: _LEAN_MODEL | None = None,
        thinking_level: _LEAN_THINKING | None = None,
        start_session: bool = False,
        session_id: str | None = None,
        retain_chat: bool | None = None,
        ctx: Context | None = None,
    ) -> list[TextContent]:
        """Chat, analyze images/files/URLs, run multi-turn sessions, or query Notebooks.

        Defaults to model="helium" and thinking_level="medium". Pass `inputs`
        (up to 16 local file/image paths, URLs, or text snippets) for multimodal
        analysis. Pass `start_session=true` to start a multi-turn session, then
        use `session_id` on follow-ups. Chat waits for Gemini; Notebook Chat returns
        an operation handle. Chats auto-clean unless `retain_chat=true`.
        """
        cleaned_inputs = inputs or None
        in_session = start_session or session_id is not None
        if not prompt.strip():
            return _reject_ask("prompt must not be blank.")
        if notebook_ids and in_session:
            return _reject_ask("Choose only one of notebook_ids or a multi-turn session.")
        if notebook_ids and cleaned_inputs:
            return _reject_ask("inputs cannot be combined with notebook_ids.")
        if start_session and session_id is not None:
            return _reject_ask("Use start_session for a new session or session_id to continue.")
        if session_id is not None and (not session_id.strip() or model is not None or thinking_level is not None):
            return _reject_ask("Provide a nonblank session_id and inherit its model and thinking level.")

        resolved_model = "helium" if model is None else model
        resolved_thinking = "medium" if thinking_level is None else thinking_level
        initial_owner = current_account_key()
        await report_tool_progress(ctx, 0.0, 1.0, "Sending ask-gemini request...")
        from ..services.session_access import session_account_failure
        if current_account_key() != initial_owner:
            failure = session_account_failure()
            return domain_text(failure, domain_failure_text(failure))

        async def complete() -> list[TextContent] | None:
            reply_owner = current_account_key()
            if initial_owner is not None and reply_owner != initial_owner:
                failure = session_account_failure()
                return domain_text(failure, domain_failure_text(failure))
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            if current_account_key() != reply_owner:
                failure = session_account_failure()
                return domain_text(failure, domain_failure_text(failure))
            return None

        if in_session:
            session_message = prompt
            session_files: tuple[str, ...] = ()
            observations: tuple[AttachmentObservation, ...] = ()
            prepared: PreparedUnderstandInputs | None = None
            if cleaned_inputs:
                prepared = prepare_understand_inputs(
                    _normalize_understand_inputs(cleaned_inputs),
                    requested_model=resolved_model if session_id is None else None, local_session=True,
                )
                rejected = next((outcome for outcome in prepared.outcomes if outcome.outcome is UnderstandingOutcome.SKIPPED), None)
                if rejected is not None:
                    projection = project_session_rejection(prepared)
                    failure = _invalid_argument(
                        f"Input [{input_id_label(rejected.id)}] was rejected: {input_detail_label(rejected.detail)}")
                    failure = replace(failure, warnings=projection.warnings, meta=replace(
                        failure.meta, details={**failure.meta.details, "input_outcomes": projection.counts}))
                    return domain_text(failure, domain_failure_text(failure) + "\n\n"
                                       + render_understanding_inputs(projection.outcomes, warnings=projection.warnings),
                                       data={"inputs": projection.outcomes})
                session_message = prepared.message(prompt)
                session_files = prepared.files
                observations = prepared.observations
            response = await _ask_session(
                session_message,
                session_id=session_id,
                model=resolved_model,
                thinking_level=resolved_thinking,
                retain_chat=retain_chat,
                delete_after_seconds=None,
                recover_only=False,
                files=session_files, compact=True, attachment_observations=observations,
                prepared_inputs=prepared,
            )
            completion_failure = await complete()
            return completion_failure if completion_failure is not None else response

        if cleaned_inputs:
            understand_result = await _understand_service.understand(
                UnderstandRequest(
                    task=prompt,
                    inputs=_normalize_understand_inputs(cleaned_inputs),
                    model=resolved_model,
                    thinking_level=resolved_thinking,
                    cleanup_source="gemini_understand",
                    retain_chat=bool(retain_chat),
                    compact_answer=True,
                )
            )
            completion_failure = await complete()
            return completion_failure if completion_failure is not None else _render_understand_response(understand_result, compact=True)

        if notebook_ids:
            response = await _ask_notebook(
                prompt,
                model=resolved_model,
                thinking_level=resolved_thinking,
                notebook_ids=notebook_ids,
                retain_chat=bool(retain_chat),
                delete_after_seconds=None,
                operation_id=None,
            )
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            return response

        response = await _ask_text(
            prompt, model=resolved_model, thinking_level=resolved_thinking, retain_chat=bool(retain_chat),
            compact=True,
        )
        completion_failure = await complete()
        return completion_failure if completion_failure is not None else response

    from ..services.operations import MAX_RESULT_WAIT_SECONDS

    @server.tool(name="run-research", annotations=DESTRUCTIVE_REMOTE, structured_output=False)
    async def run_research(
        query: str = "",
        model: _LEAN_MODEL = "helium",
        thinking_level: _LEAN_THINKING = "medium",
        operation_id: str | None = None,
        report_action: Literal[
            "list_actions", "webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app",
        ] | None = None,
        output_dir: str = "generated_media/research_artifacts",
        wait_seconds: Annotated[int, Field(ge=0, le=MAX_RESULT_WAIT_SECONDS)] = 0,
        retain_chat: bool = False,
        ctx: Context | None = None,
    ) -> list[TextContent]:
        """Start Deep Research and wait for the report (or derive artifacts from operation_id).

        Pass `query` to start Deep Research and get its operation handle.
        Use `wait_seconds` to observe this operation or resume via `get-operation`.
        Pass `operation_id` + `report_action` (with blank query) to list or create derivatives.
        """
        if report_action is not None:
            if query.strip() or retain_chat:
                return _reject_ask(
                    "When report_action is set, pass operation_id of a completed research job and omit query."
                )
            if operation_id is None or not operation_id.strip():
                return _reject_ask("report_action requires the operation_id of a completed research job.")
            return await _handle_research_report_action(
                operation_id=operation_id.strip(),
                report_action=report_action,
                output_dir=output_dir,
            )
        if output_dir != "generated_media/research_artifacts":
            return _reject_ask("output_dir only applies when report_action is set.")
        started = await _start_research(ResearchRequest(
            query=query, model=model, thinking_level=thinking_level, retain_chat=retain_chat,
            operation_id=operation_id,
        ), background=True)
        data = started.data
        handle = data.operation_id if data is not None else None
        if not started.ok or data is None:
            text = domain_failure_text(started)
            if handle and data is not None:
                text += f"\nOperation {handle}: {data.state.value}."
            return domain_text(started, text, use_result_data=True)
        if wait_seconds > 0 and handle:
            from ..tools.operations import _present, _service

            service = _service()
            store = getattr(service, "store", None)
            if store is not None and store.get(handle) is not None:
                progress_cb = make_progress_callback(ctx)
                waited = await (
                    service.get_result(handle, wait_seconds=wait_seconds, on_progress=progress_cb)
                    if progress_cb is not None
                    else service.get_result(handle, wait_seconds=wait_seconds)
                )
                return _present(waited, include_text=True, compact=True)
        text = f"Operation {handle}: {data.state.value}." if handle else f"Deep Research: {data.state.value}."
        return domain_text(started, text, use_result_data=True)


def register_assist_tools(server: MCPServer, *, notebook_context: bool = False) -> None:
    """Expose the same five handlers on another thin MCP surface."""
    handlers: tuple[Any, ...]
    if notebook_context:
        @server.tool(name="gemini_ask", annotations=MUTATES_REMOTE)
        @domain_error_boundary("gemini_ask", logger)
        async def ask_with_notebooks(
            prompt: str, context: str | None = None, model: str = "flash", thinking_level: str = "standard",
            notebook_ids: list[str] | None = None,
            retain_chat: bool = False, delete_after_seconds: int | None = None,
            operation_id: str | None = None,
        ) -> list[TextContent]:
            """Ask Gemini Chat for answers, writing, web research or named app requests.

            notebook_ids from gemini_notebooks starts ordinary Chat in background.
            Read the original operation_id for the saved answer and cleanup.
            Without Notebook sources the answer returns inline. Use gemini_run_task
            for delegated ongoing work or browser operation. Thinking accepts
            low/medium/high or the standard/extended aliases.
            """
            if notebook_ids:
                return await _ask_notebook(
                    _compose_ask_message(prompt, context), model=model, thinking_level=thinking_level,
                    notebook_ids=notebook_ids, retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds, operation_id=operation_id,
                )
            if operation_id is not None:
                invalid = _invalid_argument("operation_id requires notebook_ids for a background chat.")
                return domain_text(invalid, domain_failure_text(invalid), use_result_data=True)
            return await gemini_ask(prompt, context, model, thinking_level,
                                    retain_chat=retain_chat, delete_after_seconds=delete_after_seconds)
        handlers = (gemini_search, gemini_understand_image, gemini_understand)
    else:
        handlers = (gemini_ask, gemini_search, gemini_understand_image, gemini_understand)
    for handler in handlers:
        server.tool(annotations=MUTATES_REMOTE)(handler)
    server.tool(annotations=DESTRUCTIVE_REMOTE)(gemini_research)


def main() -> None:
    """Run the gemini_assist_mcp stdio server."""
    logging.basicConfig(level=logging.INFO)
    logger.info("Starting %s (v%s)", SERVER_NAME, __version__)
    reject_unsupported_verification()
    init_startup_infrastructure()
    mcp.run()


if __name__ == "__main__":
    main()
