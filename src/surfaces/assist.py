"""Assist MCP surface."""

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

from ._assist_runtime import *  # noqa: F401,F403
from ._assist_ask import *  # noqa: F401,F403
from ._assist_research import *  # noqa: F401,F403
from ._assist_lean import register_lean_assist_tools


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
    a reference to its [id] in a multi-input answer.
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
        if not operation_id or not operation_id.strip():
            invalid_op: DomainResult[Any] = DomainResult.failure(
                DomainErrorCode.INVALID_ARGUMENT, "operation_id is required.",
            )
            return domain_text(invalid_op, domain_failure_text(invalid_op), use_result_data=True)
        from ..tools.operations import read_and_present_operation_result

        return await read_and_present_operation_result(
            operation_id,
            status_only=action == "status",
            include_text=include_text,
            client_provider=get_gemini_client,
            client_initializer=initialize_client,
            cleanup_finalizer=finalize_remote_chat_cleanup,
            omitted_label="report",
        )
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
    init_startup_infrastructure()
    mcp.run()


if __name__ == "__main__":
    main()
