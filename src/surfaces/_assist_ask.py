"""Ask, search, and multimodal understand handlers for the assist surface."""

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

def _compose_ask_message(prompt: str, context: Optional[str]) -> str:
    """Combine the prompt with optional context for one shared-chat request."""
    message = prompt
    stripped_context = (context or "").strip()
    if stripped_context:
        message = f"{message}\n\n---\n\nContext:\n{stripped_context}"
    return message

def _render_ask_response(
    result: DomainResult[ChatOperationData], model: str, *, session_id: str | None = None,
    show_session_id: bool = False, compact: bool = False,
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
    evidence = response_evidence(result.data.responses, result.data.response,
                                 stream_text=result.data.stream_text, observed_at=result.meta.observed_at)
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
        result.data.response, model, text_override=display_text,
        show_remote_chat_id=not compact or result.data.lifecycle.retain_chat,
    )
    if show_session_id:
        handle = f"Session handle: {session_id}"
        if compact:
            content[0] = content[0].model_copy(update={"text": f"{content[0].text}\n\n{handle}".lstrip()})
        else:
            content.append(TextContent(type="text", text=handle))
    return attach_domain_result(content, result, data=data)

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

    result = await _assist_mod()._chat_service.generate_stream(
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
    return _assist_mod()._render_ask_response(result, model, compact=compact)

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
    result: DomainResult[UnderstandOperationData], *, compact: bool = False,
) -> list[TextContent]:
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result), use_result_data=True)
    content = _render_understand_result(result.data)
    if compact:
        data = result.to_dict()["data"]
        data.pop("analysis", None)
        return attach_domain_result(content, result, data=data)
    return attach_domain_result(content, result, use_result_data=True)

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
) -> list[TextContent]:
    created = session_id is None
    if session_id is None:
        cleaned_gem = gem_id.strip() if gem_id is not None else None
        opened = await _assist_mod()._chat_service.start_session(StartSessionRequest(
            model=model, thinking_level=thinking_level, learning_mode=learning_mode,
            gem_id=cleaned_gem, retain_chat=bool(retain_chat),
            delete_after_seconds=delete_after_seconds, include_gem_argument=bool(cleaned_gem),
        ))
        if not opened.ok:
            return domain_text(opened, domain_failure_text(opened), use_result_data=True)
        assert opened.data is not None and opened.data.session_id is not None
        session_id = opened.data.session_id
    try:
        result = await _assist_mod()._chat_service.send_session_stream(SessionMessageRequest(
            session_id=session_id, message=message, recover_only=recover_only,
            files=files,
            learning_mode=learning_mode if created else None,
            retain_chat=None if created else retain_chat,
            delete_after_seconds=None if created else delete_after_seconds,
            include_temporary=False, cleanup_source="gemini_ask",
        ))
    except Exception as error:
        # The first call already allocated a handle. Preserve it for the
        # caller even if sending fails after creating the session.
        result = result_from_exception(error, logger=logger, operation="gemini_ask")
    display_model = result.data.requested_model if result.data is not None else model
    return _assist_mod()._render_ask_response(result, display_model, session_id=session_id, show_session_id=created, compact=compact)

def _normalize_understand_inputs(items: list[str | UnderstandInput]) -> tuple[UnderstandInput, ...]:
    normalized: list[UnderstandInput] = []
    for idx, item in enumerate(items, 1):
        if isinstance(item, UnderstandInput):
            normalized.append(item)
            continue
        raw = item.strip()
        input_id = f"input_{idx}"
        if raw.startswith(("http://", "https://")):
            suffix = Path(urlsplit(raw).path).suffix.lower()
            kind = UnderstandInputKind.IMAGE if suffix in _IMAGE_EXTS else UnderstandInputKind.URL
            normalized.append(UnderstandInput(id=input_id, kind=kind, url=raw))
        elif raw:
            suffix = Path(raw).suffix.lower()
            if suffix in _IMAGE_EXTS:
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.IMAGE, path=raw))
            elif "/" in raw or "\\" in raw or raw.startswith(("~", ".")) or Path(raw).expanduser().exists():
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.FILE, path=raw))
            else:
                normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.TEXT, text=raw))
        else:
            normalized.append(UnderstandInput(id=input_id, kind=UnderstandInputKind.TEXT, text=""))
    return tuple(normalized)

__all__ = ['_compose_ask_message', '_render_ask_response', '_ask_text', '_render_search_result', '_render_understand_result', '_render_understand_response', '_ask_notebook', '_reject_ask', '_ask_session', '_normalize_understand_inputs']
