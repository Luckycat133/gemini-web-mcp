"""Session, chat, and response-formatting bridge for the compact skill MCP server."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import functools
import inspect
import logging
import sys
from typing import Any, Literal, Optional, cast

from .adapters import attach_domain_result, domain_failure_text, domain_text, exception_text
from .adapters.mcp_sdk import TextContent
from .client_wrapper import (
    cleanup_due_remote_chats,
    create_session,
    finalize_remote_chat_cleanup,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client,
    initialize_client,
    list_sessions,
    lookup_session,
    reset_client_async,
    reset_session,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
    send_session_message,
    send_session_message_stream,
)
from .constants import resolve_model_name
from .domain import (
    CleanupObservation,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    SessionLifecycleState,
)
from .infrastructure.account_identity import current_account_key
from .services import (
    ChatRequest,
    ChatService,
    ChatServiceDependencies,
    CleanupStrategy,
    SessionMessageRequest,
    StartSessionRequest,
    response_image_items,
)
from .tools.utils import extract_remote_chat_id, validate_optional_image_path

logger = logging.getLogger("src.skill_server")

_invalid_argument_result = DomainResult[None].input_rejected


_ACTIVE_SKILL_FACADE: ContextVar[Any] = ContextVar("_ACTIVE_SKILL_FACADE", default=None)


@contextmanager
def _bind_skill_facade(facade: Any) -> Iterator[None]:
    token = _ACTIVE_SKILL_FACADE.set(facade)
    try:
        yield
    finally:
        _ACTIVE_SKILL_FACADE.reset(token)


def _wrap_facade_callable(facade: Any, fn: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async_wrapped(*args: Any, **kwargs: Any) -> Any:
            with _bind_skill_facade(facade):
                return await fn(*args, **kwargs)

        return _async_wrapped

    @functools.wraps(fn)
    def _sync_wrapped(*args: Any, **kwargs: Any) -> Any:
        with _bind_skill_facade(facade):
            return fn(*args, **kwargs)

    return _sync_wrapped


def _skill_sym(name: str, default: Any) -> Any:
    """Resolve attributes via the active ``skill_server`` module instance (reload-safe)."""
    facade = _ACTIVE_SKILL_FACADE.get()
    if facade is None:
        facade = sys.modules.get("src.skill_server")
    if facade is not None and hasattr(facade, name):
        return getattr(facade, name)
    return default


def _active_account_key() -> str | None:
    fn = _skill_sym("current_account_key", current_account_key)
    value = fn()
    return str(value) if isinstance(value, str) and value else None


def _truncate_text(text: Any, max_chars: int = 2000) -> str:
    value = str(text or "")
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n...[truncated]"


def _error_text(e: Exception, tool_name: str) -> list[TextContent]:
    """统一的工具错误返回：记录日志并返回给 agent 简短错误文本。"""
    logger.error(f"{tool_name} error: {e}")
    return [TextContent(type="text", text=f"Error: {e}")]


def _validate_skill_image_input(image_path: Optional[str]) -> tuple[Optional[str], Optional[list[TextContent]]]:
    validator = _skill_sym("validate_optional_image_path", validate_optional_image_path)
    valid_image, safe_image_path, image_error = validator(image_path)
    if not valid_image:
        return None, domain_text(
            _invalid_argument_result(image_error or "Invalid image path."),
            f"Error: {image_error}",
        )
    return safe_image_path, None


def _session_not_found_result() -> DomainResult[None]:
    return DomainResult.failure(
        DomainErrorCode.SESSION_NOT_FOUND,
        "The requested session does not exist.",
        suggested_action="Create a session and use the returned ID.",
        verification_status="local_state_absent",
        details={
            "lifecycle": ConversationLifecycleMetadata(
                session_state=SessionLifecycleState.ABSENT,
            )
        },
    )


def _session_failure_text(result: DomainResult[Any], session_id: Optional[str]) -> list[TextContent]:
    is_not_found = (
        (result.error is not None and result.error.code is DomainErrorCode.SESSION_NOT_FOUND)
        or result.error_code == DomainErrorCode.SESSION_NOT_FOUND
    )
    return domain_text(
        result,
        f"SESSION_NOT_FOUND: Invalid session: {session_id}" if is_not_found else domain_failure_text(result),
    )


def _account_changed_skill_text() -> list[TextContent]:
    message = "Gemini account changed or is unavailable."
    return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, message), message)


def _schedule_skill_response_cleanup(response: Any, source: str, session: Any = None) -> None:
    """Mirror the primary MCP server's default remote-chat cleanup behavior."""
    sched_resp_fn = _skill_sym("schedule_remote_chat_cleanup_from_response", schedule_remote_chat_cleanup_from_response)
    sched_chat_fn = _skill_sym("schedule_remote_chat_cleanup", schedule_remote_chat_cleanup)
    cid = sched_resp_fn(response, source=source)
    if not cid and session is not None:
        sched_chat_fn(getattr(session, "cid", None), source=source)


def _schedule_compact_response_cleanup(
    response: Any,
    *,
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
) -> str | None:
    """Apply the same retention policy as the primary adapter."""
    sched_fn = _skill_sym("schedule_remote_chat_cleanup_from_response", schedule_remote_chat_cleanup_from_response)
    return cast(
        str | None,
        sched_fn(
            response,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=source,
        ),
    )


def _schedule_compact_chat_cleanup(
    chat_id: str | None,
    *,
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
    reschedule_pending: bool = False,
    _owner_account: str | None = None,
) -> CleanupObservation | None:
    """Apply the same retention policy as the primary adapter."""
    sched_fn = _skill_sym("schedule_remote_chat_cleanup", schedule_remote_chat_cleanup)
    return cast(
        CleanupObservation | None,
        sched_fn(
            chat_id,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=source,
            reschedule_pending=reschedule_pending,
            _owner_account=_owner_account,
        ),
    )


def _default_normalize_model(model: str) -> str:
    aliases = {"l": "flash-lite", "f": "flash", "t": "thinking", "p": "pro", "lite": "flash-lite", "pro": "pro"}
    return aliases.get(model.lower(), model)


def _build_chat_service() -> ChatService:
    """Bind compact presentation behavior to the shared chat service."""
    return ChatService(
        ChatServiceDependencies(
            client_provider=lambda: _skill_sym("get_gemini_client", get_gemini_client)(),
            client_initializer=lambda: _skill_sym("initialize_client", initialize_client)(),
            cleanup_due_remote_chats=lambda client: _skill_sym("cleanup_due_remote_chats", cleanup_due_remote_chats)(client),
            create_session=lambda *args, **kwargs: _skill_sym("create_session", create_session)(*args, **kwargs),
            lookup_session=lambda session_id: _skill_sym("lookup_session", lookup_session)(session_id),
            send_session_message=lambda *args, **kwargs: _skill_sym("send_session_message", send_session_message)(*args, **kwargs),
            send_session_message_stream=lambda *args, **kwargs: _skill_sym(
                "send_session_message_stream", send_session_message_stream
            )(*args, **kwargs),
            schedule_response_cleanup=_schedule_compact_response_cleanup,
            schedule_chat_cleanup=_schedule_compact_chat_cleanup,
            finalize_response_cleanup=lambda *args, **kwargs: _skill_sym(
                "finalize_remote_chat_cleanup_from_response", finalize_remote_chat_cleanup_from_response
            )(*args, **kwargs),
            normalize_model=lambda model: _skill_sym("_normalize_model", _default_normalize_model)(model),
            resolve_model=lambda model: _skill_sym("resolve_model_name", resolve_model_name)(model),
        )
    )


def _format_response(
    response: Any,
    media_type: str = "",
    backend_label: str | None = None,
    backend_note: str | None = None,
) -> list[TextContent]:
    """Format Gemini response to TextContent."""
    parts = []
    if response.text:
        parts.append(response.text)

    images = response_image_items(response, generated_only=media_type == "image")
    if images:
        for i, img in enumerate(images, 1):
            if hasattr(img, "url") and img.url:
                parts.append(f"[Image {i}]: {img.url}")

    if hasattr(response, "videos") and response.videos:
        for i, vid in enumerate(response.videos, 1):
            if hasattr(vid, "url") and vid.url:
                parts.append(f"[Video {i}]: {vid.url}")

    if hasattr(response, "audio_url") and response.audio_url:
        parts.append(f"[Audio]: {response.audio_url}")

    if backend_label:
        prefix = f"Backend: {backend_label}"
        if backend_note:
            prefix += f"\n{backend_note}"
        parts.insert(0, prefix + "\n")

    extract_cid_fn = _skill_sym("extract_remote_chat_id", extract_remote_chat_id)
    remote_chat_id = extract_cid_fn(response)
    if remote_chat_id:
        parts.append(f"\n\nRemote chat ID: {remote_chat_id}")

    return [TextContent(type="text", text="".join(parts))]


async def _dispatch_skill_session_message(
    *,
    session_id: str,
    message: str,
    files: tuple[str, ...],
    learning_mode: Optional[str],
    thinking_level: str,
    cleanup_source: str,
    retain_chat: Optional[bool] = None,
    delete_after_seconds: Optional[int] = None,
) -> list[TextContent]:
    chat_svc = _skill_sym("_chat_service", None) or _build_chat_service()
    format_fn = _skill_sym("_format_response", _format_response)
    result = await chat_svc.send_session(
        SessionMessageRequest(
            session_id=session_id,
            message=message,
            files=files,
            learning_mode=learning_mode,
            thinking_level=thinking_level,
            prepare_client=True,
            include_temporary=False,
            fallback_empty_thinking_level=True,
            cleanup_strategy=CleanupStrategy.RESPONSE_THEN_SESSION,
            cleanup_source=cleanup_source,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
        )
    )
    if not result.ok or result.data is None:
        return _session_failure_text(result, session_id)
    return attach_domain_result(
        format_fn(result.data.response),
        result,
        data={
            "session_id": session_id,
            "model": result.data.requested_model,
            "lifecycle": result.data.lifecycle,
        },
    )


async def chat_bridge(
    *,
    message: str,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    image_path: Optional[str] = None,
    session_id: Optional[str] = None,
    retain_chat: Optional[bool] = None,
    delete_after_seconds: Optional[int] = None,
) -> list[TextContent]:
    try:
        safe_image_path, image_err = _validate_skill_image_input(image_path)
        if image_err is not None:
            return image_err

        files = (safe_image_path,) if safe_image_path else ()
        if session_id:
            return await _dispatch_skill_session_message(
                session_id=session_id,
                message=message,
                files=files,
                learning_mode=learning_mode,
                thinking_level=thinking_level,
                cleanup_source="skill_chat:session",
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
            )

        chat_svc = _skill_sym("_chat_service", None) or _build_chat_service()
        format_fn = _skill_sym("_format_response", _format_response)
        result = await chat_svc.generate(
            ChatRequest(
                message=message,
                model=model,
                thinking_level=thinking_level,
                learning_mode=learning_mode,
                files=files,
                retain_chat=bool(retain_chat),
                delete_after_seconds=delete_after_seconds,
                cleanup_source="skill_chat",
                include_gem_argument=False,
                include_temporary_argument=False,
            )
        )
        if not result.ok or result.data is None:
            return domain_text(result, domain_failure_text(result))
        return attach_domain_result(
            format_fn(result.data.response),
            result,
            data={
                "model": result.data.normalized_model,
                "resolved_model": result.data.effective_model,
                "lifecycle": result.data.lifecycle,
            },
        )
    except Exception as e:
        return exception_text(
            e,
            logger=logger,
            operation="chat",
            preserve_message=True,
        )


async def _session_create(
    model: str,
    thinking_level: str,
    learning_mode: Optional[str],
) -> list[TextContent]:
    chat_svc = _skill_sym("_chat_service", None) or _build_chat_service()
    result = await chat_svc.start_session(
        StartSessionRequest(
            model=model,
            thinking_level=thinking_level,
            learning_mode=learning_mode,
            include_gem_argument=False,
        )
    )
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result))
    sid = result.data.session_id
    return domain_text(
        result,
        f"Session created: {sid}",
        data={
            "session_id": sid,
            "model": result.data.normalized_model,
            "resolved_model": result.data.effective_model,
            "lifecycle": result.data.lifecycle,
        },
    )


async def _session_send(
    session_id: Optional[str],
    message: Optional[str],
    thinking_level: str,
    learning_mode: Optional[str],
    safe_image_path: Optional[str],
    model: str,
) -> list[TextContent]:
    del model
    if not session_id:
        return domain_text(
            _session_not_found_result(),
            f"SESSION_NOT_FOUND: Invalid session: {session_id}",
        )
    return await _dispatch_skill_session_message(
        session_id=session_id,
        message=message or "",
        files=(safe_image_path,) if safe_image_path else (),
        learning_mode=learning_mode,
        thinking_level=thinking_level,
        cleanup_source="skill_session:send",
    )


def _session_list() -> list[TextContent]:
    list_fn = _skill_sym("list_sessions", list_sessions)
    sessions = list_fn()
    items = [f"{i}. {sid} ({data['model']})" for i, (sid, data) in enumerate(sessions.items(), 1)]
    result = DomainResult.success(
        {
            "count": len(sessions),
            "sessions": [
                {
                    "session_id": sid,
                    "model": data["model"],
                    "retain_chat": data.get("retain_chat", False),
                    "lifecycle_state": data.get("lifecycle_state", "active"),
                }
                for sid, data in sessions.items()
            ],
        }
    )
    return domain_text(result, "\n".join(items) if items else "No active sessions", use_result_data=True)


async def _session_reset(session_id: Optional[str], *, reset_all: bool = False) -> list[TextContent]:
    if reset_all:
        reset_all_fn = _skill_sym("reset_client_async", reset_client_async)
        reset_result = await reset_all_fn()
        if isinstance(reset_result, DomainResult):
            return domain_text(reset_result, "All sessions reset", use_result_data=True)
        return domain_text(DomainResult.success({"scope": "all"}), "All sessions reset", use_result_data=True)
    if not session_id:
        message = "session_id is required; use action='reset_all'"
        return domain_text(_invalid_argument_result(message), f"INVALID_ARGUMENT: {message}")
    reset_one_fn = _skill_sym("reset_session", reset_session)
    result = await reset_one_fn(session_id)
    if not result.ok:
        return _session_failure_text(result, session_id)
    return domain_text(
        result,
        f"Session deleted: {session_id}",
        data={
            "session_id": session_id,
            "lifecycle": result.meta.details.get("lifecycle"),
        },
    )


async def session_bridge(
    *,
    action: Literal["create", "send", "list", "reset", "reset_one", "reset_all", "operation_status", "operation_result"],
    session_id: Optional[str] = None,
    message: Optional[str] = None,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    image_path: Optional[str] = None,
    include_text: bool = True,
) -> list[TextContent]:
    try:
        if action in {"operation_status", "operation_result"}:
            if not session_id or not session_id.strip():
                return domain_text(
                    _invalid_argument_result("session_id must contain an operation handle."),
                    "An operation handle is required.",
                )
            from .tools.operations import read_and_present_operation_result

            return await read_and_present_operation_result(
                session_id,
                status_only=action == "operation_status",
                include_text=include_text,
                client_provider=_skill_sym("get_gemini_client", get_gemini_client),
                client_initializer=_skill_sym("initialize_client", initialize_client),
                cleanup_finalizer=_skill_sym("finalize_remote_chat_cleanup", finalize_remote_chat_cleanup),
                delegate_task_presentation=True,
                failure_fallback="Operation lookup failed.",
                omitted_label="result",
            )
        safe_image_path, image_err = _validate_skill_image_input(image_path)
        if image_err is not None:
            return image_err

        if action == "create":
            return await _session_create(model, thinking_level, learning_mode)
        if action == "send":
            return await _session_send(session_id, message, thinking_level, learning_mode, safe_image_path, model)
        if action == "list":
            return _session_list()
        if action in {"reset", "reset_one"}:
            return await _session_reset(session_id)
        if action == "reset_all":
            return await _session_reset(None, reset_all=True)
        return domain_text(_invalid_argument_result(f"Unsupported session action: {action}"), "Invalid action")
    except Exception as e:
        return exception_text(
            e,
            logger=logger,
            operation="session",
            preserve_message=True,
        )
