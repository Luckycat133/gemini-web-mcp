"""Tool registration for gemini_assist_mcp and lean assist surfaces."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import Field

from ..adapters import (
    Context,
    MCPServer,
    TextContent,
    domain_error_boundary,
    domain_failure_text,
    domain_text,
    make_progress_callback,
    report_tool_progress,
)
from ..services import (
    MAX_UNDERSTAND_INPUTS,
    ResearchRequest,
    UnderstandInput,
    UnderstandInputKind,
    UnderstandRequest,
)
from ..tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE
from .assist_helpers import (  # noqa: F401
    _IMAGE_EXTS as _IMAGE_EXTS,
    _LEAN_MODEL as _LEAN_MODEL,
    _LEAN_THINKING as _LEAN_THINKING,
    _a as _a,
    _ask_notebook as _ask_notebook,
    _ask_session as _ask_session,
    _handle_research_report_action as _handle_research_report_action,
    _normalize_understand_inputs as _normalize_understand_inputs,
    _reject_ask as _reject_ask,
)

logger = logging.getLogger(__name__)

_LeanModelType: TypeAlias = Literal["helium", "neon", "carbon", "auto"]
_LeanThinkingType: TypeAlias = Literal["low", "medium", "high"]


def register_lean_assist_tools(server: MCPServer) -> None:
    @server.tool(name="ask-gemini", annotations=MUTATES_REMOTE, structured_output=False)
    @domain_error_boundary("ask-gemini", logger)
    async def ask_gemini(
        prompt: str,
        inputs: Annotated[list[str | UnderstandInput], Field(max_length=MAX_UNDERSTAND_INPUTS)] | None = None,
        notebook_ids: list[str] | None = None,
        model: _LeanModelType | None = None,
        thinking_level: _LeanThinkingType | None = None,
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
            response: list[TextContent] = await _a()._ask_session(
                session_message,
                session_id=session_id,
                model=resolved_model,
                thinking_level=resolved_thinking,
                retain_chat=retain_chat,
                delete_after_seconds=None,
                recover_only=False,
                files=tuple(session_files),
                compact=True,
            )
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            return response

        if cleaned_inputs:
            understand_result = await _a()._understand_service.understand(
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
            rendered: list[TextContent] = _a()._render_understand_response(understand_result, compact=True)
            return rendered

        if notebook_ids:
            response = await _a()._ask_notebook(
                prompt,
                model=resolved_model,
                thinking_level=resolved_thinking,
                notebook_ids=notebook_ids,
                retain_chat=bool(retain_chat),
                delete_after_seconds=None,
                operation_id=None,
            )
            await report_tool_progress(ctx, 1.0, 1.0, "Completed")
            return list(response)

        text_response: list[TextContent] = await _a()._ask_text(
            prompt,
            model=resolved_model,
            thinking_level=resolved_thinking,
            retain_chat=bool(retain_chat),
            compact=True,
        )
        await report_tool_progress(ctx, 1.0, 1.0, "Completed")
        return text_response

    @server.tool(name="run-research", annotations=DESTRUCTIVE_REMOTE, structured_output=False)
    async def run_research(
        query: str = "",
        model: _LeanModelType = "helium",
        thinking_level: _LeanThinkingType = "medium",
        operation_id: str | None = None,
        report_action: Literal[
            "list_actions", "webpage", "infographic", "quiz", "flashcards", "audio_overview", "custom_app",
        ] | None = None,
        output_dir: str = "generated_media/research_artifacts",
        wait_seconds: Annotated[int, Field(ge=0, le=300)] = 240,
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
            return cast(
                list[TextContent],
                await _a()._handle_research_report_action(
                    operation_id=operation_id.strip(),
                    report_action=report_action,
                    output_dir=output_dir,
                ),
            )
        if output_dir != "generated_media/research_artifacts":
            return _reject_ask("output_dir only applies when report_action is set.")
        started = await _a()._start_research(
            ResearchRequest(
                query=query,
                model=model,
                thinking_level=thinking_level,
                retain_chat=retain_chat,
                operation_id=operation_id,
            ),
            background=True,
        )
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
            prompt: str,
            context: str | None = None,
            model: str = "flash",
            thinking_level: str = "standard",
            notebook_ids: list[str] | None = None,
            retain_chat: bool = False,
            delete_after_seconds: int | None = None,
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
                    _a()._compose_ask_message(prompt, context),
                    model=model,
                    thinking_level=thinking_level,
                    notebook_ids=notebook_ids,
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                    operation_id=operation_id,
                )
            if operation_id is not None:
                invalid = _a()._invalid_argument("operation_id requires notebook_ids for a background chat.")
                return domain_text(invalid, domain_failure_text(invalid), use_result_data=True)
            rendered: list[TextContent] = await _a().gemini_ask(
                prompt,
                context,
                model,
                thinking_level,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
            )
            return rendered

        handlers = (_a().gemini_search, _a().gemini_understand_image, _a().gemini_understand)
    else:
        handlers = (_a().gemini_ask, _a().gemini_search, _a().gemini_understand_image, _a().gemini_understand)
    for handler in handlers:
        server.tool(annotations=MUTATES_REMOTE)(handler)
    server.tool(annotations=DESTRUCTIVE_REMOTE)(_a().gemini_research)
