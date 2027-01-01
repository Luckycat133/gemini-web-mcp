"""Session lifecycle action helpers for skill_server."""

from typing import Optional

from gemini_web_core.constants import resolve_model_name

from .adapters import attach_domain_result, domain_failure_text, domain_text
from .adapters.mcp_sdk import TextContent
from .domain import DomainErrorCode, DomainResult
from .services import (
    CleanupStrategy,
    SessionMessageRequest,
    StartSessionRequest,
)
from .skill_server_helpers import (
    _invalid_argument_result,
    _normalize_model,
    _s,
    _session_not_found_result,
)


async def _session_create(
    model: str,
    thinking_level: str,
    learning_mode: Optional[str],
) -> list[TextContent]:
    result = await _s()._chat_service.start_session(
        StartSessionRequest(
            model=model,
            thinking_level=thinking_level,
            learning_mode=learning_mode,
            include_gem_argument=False,
        )
    )
    if not result.ok or result.data is None:
        return domain_text(result, domain_failure_text(result))
    sid = result.data.session_id if result.data is not None else ""
    normalized_model = result.data.normalized_model if result.data is not None else _normalize_model(model)
    effective_model = (
        result.data.effective_model if result.data is not None else resolve_model_name(normalized_model)
    )
    return domain_text(
        result,
        f"Session created: {sid}",
        data={
            "session_id": sid,
            "model": normalized_model,
            "resolved_model": effective_model,
            "lifecycle": (
                result.data.lifecycle if result.data is not None else None
            ),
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
    if not session_id:
        return domain_text(
            _session_not_found_result(),
            f"SESSION_NOT_FOUND: Invalid session: {session_id}",
        )
    result = await _s()._chat_service.send_session(
        SessionMessageRequest(
            session_id=session_id,
            message=message or "",
            files=(safe_image_path,) if safe_image_path else (),
            learning_mode=learning_mode,
            thinking_level=thinking_level,
            prepare_client=True,
            include_temporary=False,
            fallback_empty_thinking_level=True,
            cleanup_strategy=CleanupStrategy.RESPONSE_THEN_SESSION,
            cleanup_source="skill_session:send",
        )
    )
    if not result.ok or result.data is None:
        return domain_text(
            result,
            (
                f"SESSION_NOT_FOUND: Invalid session: {session_id}"
                if result.error and result.error.code is DomainErrorCode.SESSION_NOT_FOUND
                else domain_failure_text(result)
            ),
        )
    return attach_domain_result(
        _s()._format_response(result.data.response),
        result,
        data={
            "session_id": session_id,
            "model": result.data.requested_model,
            "lifecycle": result.data.lifecycle,
        },
    )


def _session_list() -> list[TextContent]:
    sessions = _s().list_sessions()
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
    if not items:
        return domain_text(result, "No active sessions", use_result_data=True)
    return domain_text(result, "\n".join(items), use_result_data=True)


async def _session_reset(session_id: Optional[str], *, reset_all: bool = False) -> list[TextContent]:
    if reset_all:
        reset_result = await _s().reset_client_async()
        if isinstance(reset_result, DomainResult):
            return domain_text(
                reset_result,
                "All sessions reset",
                use_result_data=True,
            )
        return domain_text(
            DomainResult.success({"scope": "all"}),
            "All sessions reset",
            use_result_data=True,
        )
    if not session_id:
        message = "session_id is required; use action='reset_all'"
        return domain_text(
            _invalid_argument_result(message),
            f"INVALID_ARGUMENT: {message}",
        )
    result = await _s().reset_session(session_id)
    if not result.ok:
        return domain_text(
            result,
            (
                f"SESSION_NOT_FOUND: Invalid session: {session_id}"
                if result.error_code == DomainErrorCode.SESSION_NOT_FOUND
                else domain_failure_text(result)
            ),
        )
    return domain_text(
        result,
        f"Session deleted: {session_id}",
        data={
            "session_id": session_id,
            "lifecycle": result.meta.details.get("lifecycle"),
        },
    )
