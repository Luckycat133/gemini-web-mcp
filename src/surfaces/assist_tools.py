"""Tool registration and research/session helpers for gemini_assist_mcp."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Optional
from urllib.parse import urlsplit

from pydantic import Field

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
from ..adapters.artifacts import omit_saved_preview
from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    create_session,
    finalize_remote_chat_cleanup,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client,
    initialize_client,
    lookup_session,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
    send_session_message,
    send_session_message_stream,
)
from gemini_web_core.constants import normalize_model_alias, resolve_model_name
from ..domain import DomainErrorCode, DomainResult, LongOperationData, OperationState, result_from_exception
from ..services import (
    DEFAULT_MAX_RESULTS,
    MAX_UNDERSTAND_INPUTS,
    ChatOperationData,
    ChatRequest,
    ResearchRequest,
    SearchRequest,
    SessionMessageRequest,
    StartSessionRequest,
    UnderstandImageRequest,
    UnderstandInput,
    UnderstandInputKind,
    UnderstandOperationData,
    UnderstandRequest,
    observed_backend_from_response,
)
from ..services.search import response_evidence
from ..tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE
from ..tools.utils import parse_response

logger = logging.getLogger(__name__)

_LEAN_MODEL = "flash"
_LEAN_THINKING = "low"
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif"})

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
        opened = await _chat_service.start_session(StartSessionRequest(
            model=model, thinking_level=thinking_level, learning_mode=learning_mode,
            gem_id=cleaned_gem, retain_chat=bool(retain_chat),
            delete_after_seconds=delete_after_seconds, include_gem_argument=bool(cleaned_gem),
        ))
        if not opened.ok:
            return domain_text(opened, domain_failure_text(opened), use_result_data=True)
        assert opened.data is not None and opened.data.session_id is not None
        session_id = opened.data.session_id
    try:
        result = await _chat_service.send_session_stream(SessionMessageRequest(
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
    return _render_ask_response(result, display_model, session_id=session_id, show_session_id=created, compact=compact)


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


_LEAN_MODEL = Literal["helium", "neon", "carbon", "auto"]
_LEAN_THINKING = Literal["low", "medium", "high"]
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".avif", ".svg"})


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
        await report_tool_progress(ctx, 0.0, 1.0, "Sending ask-gemini request...")

        if in_session:
            from ..tools.utils import MAX_IMAGE_ATTACHMENT_BYTES, validate_local_file_path

            session_message = prompt
            session_files: list[str] = []
            if cleaned_inputs:
                normalized = _normalize_understand_inputs(cleaned_inputs)
                extra_text: list[str] = []
                for item in normalized:
                    if item.kind == UnderstandInputKind.URL:
                        return _reject_ask("URL inputs require single-turn ask-gemini; omit start_session and session_id.")
                    if item.kind in {UnderstandInputKind.IMAGE, UnderstandInputKind.FILE}:
                        if not item.path:
                            return _reject_ask(f"Input {item.id} requires a local file path in multi-turn sessions.")
                        valid, resolved_or_err = validate_local_file_path(item.path, max_bytes=MAX_IMAGE_ATTACHMENT_BYTES)
                        if not valid:
                            return _reject_ask(resolved_or_err)
                        session_files.append(resolved_or_err)
                    elif item.text:
                        extra_text.append(f"[{item.id}] {item.text}")
                if extra_text:
                    session_message = f"{prompt.rstrip()}\n\n" + "\n".join(extra_text)
            response = await _ask_session(
                session_message,
                session_id=session_id,
                model=resolved_model,
                thinking_level=resolved_thinking,
                retain_chat=retain_chat,
                delete_after_seconds=None,
                recover_only=False,
                files=tuple(session_files), compact=True,
            )
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            return response

        if cleaned_inputs:
            understand_result = await _understand_service.understand(
                UnderstandRequest(
                    task=prompt,
                    inputs=_normalize_understand_inputs(cleaned_inputs),
                    model=resolved_model,
                    thinking_level=resolved_thinking,
                    cleanup_source="gemini_understand",
                    retain_chat=bool(retain_chat),
                )
            )
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            return _render_understand_response(understand_result, compact=True)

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
        await report_tool_progress(ctx, 1.0, 1.0, "Completed")
        return response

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

