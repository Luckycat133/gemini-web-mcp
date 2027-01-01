"""Tool handlers and response formatting for skill_server."""

from functools import wraps
import inspect as _inspect
import logging
from typing import Any, Literal, Optional

from gemini_web_core.client_wrapper import finalize_remote_chat_cleanup
from gemini_web_core.constants import resolve_model_name as resolve_model_name

from .adapters import (
    append_artifact_block,
    attach_domain_result as attach_domain_result,
    domain_failure_text as domain_failure_text,
    domain_text,
    exception_text,
)
from .adapters.artifacts import omit_saved_preview
from .adapters.mcp_sdk import TextContent
from .domain import (
    DomainErrorCode as DomainErrorCode,
    DomainResult as DomainResult,
)
from .services import (
    CleanupStrategy as CleanupStrategy,
    SessionMessageRequest as SessionMessageRequest,
    StartSessionRequest as StartSessionRequest,
    response_image_items,
)
from .skill_server_account import (  # noqa: F401
    Awaitable as Awaitable,
    Callable as Callable,
    ChatRequest as ChatRequest,
    WEB_FEATURE_PROBES as WEB_FEATURE_PROBES,
    _ACCOUNT_AUTH_FREE_ACTIONS as _ACCOUNT_AUTH_FREE_ACTIONS,
    _ACCOUNT_CLIENT_ACTIONS as _ACCOUNT_CLIENT_ACTIONS,
    _RawRPCData as _RawRPCData,
    _account_capabilities as _account_capabilities,
    _account_features as _account_features,
    _account_library as _account_library,
    _account_links as _account_links,
    _account_manifest as _account_manifest,
    _account_models as _account_models,
    _account_modes as _account_modes,
    _account_notebooks as _account_notebooks,
    _account_scheduled as _account_scheduled,
    _account_status as _account_status,
    _account_usage as _account_usage,
    _history_delete_text as _history_delete_text,
    _history_dispatch as _history_dispatch,
    _history_export_text as _history_export_text,
    _history_list_text as _history_list_text,
    _history_read_text as _history_read_text,
    _history_search_text as _history_search_text,
    _scheduled_create as _scheduled_create,
    _scheduled_delete as _scheduled_delete,
    _scheduled_get as _scheduled_get,
    _scheduled_list as _scheduled_list,
    account as account,
    chat as chat,
    history as history,
    scheduled as scheduled,
)
from .skill_server_admin import (  # noqa: F401
    cleanup as cleanup,
    cookie as cookie,
    doctor as doctor,
)
from .skill_server_helpers import (
    _active_skill_server,
    _error_text,
    _invalid_argument_result,
    _normalize_model as _normalize_model,
    _s,
    _session_not_found_result as _session_not_found_result,
    _tool_if,
)
from .skill_server_media import (  # noqa: F401
    Artifact as Artifact,
    ArtifactKind as ArtifactKind,
    ArtifactResultData as ArtifactResultData,
    ArtifactState as ArtifactState,
    ImageResolution as ImageResolution,
    MediaGenerationProgress as MediaGenerationProgress,
    MediaOutputFormat as MediaOutputFormat,
    MusicDuration as MusicDuration,
    MusicGenre as MusicGenre,
    MusicVocals as MusicVocals,
    SimpleNamespace as SimpleNamespace,
    _MediaSaveOutcome as _MediaSaveOutcome,
    _skill_input_artifacts as _skill_input_artifacts,
    _skill_media_result as _skill_media_result,
    _valid_media_filename as _valid_media_filename,
    add_media_cleanup_evidence as add_media_cleanup_evidence,
    artifact_exception_result as artifact_exception_result,
    artifact_from_local_path as artifact_from_local_path,
    artifact_result as artifact_result,
    compose_media_prompt as compose_media_prompt,
    create as create,
    edit as edit,
    extract_response_artifacts as extract_response_artifacts,
    image_workflow_options_error as image_workflow_options_error,
    is_response_queued as is_response_queued,
    merge_artifacts as merge_artifacts,
    music_option_arguments as music_option_arguments,
    music_options_error as music_options_error,
    music_response_identity as music_response_identity,
    observed_backend_from_response as observed_backend_from_response,
    replace as replace,
    response_chat_id as response_chat_id,
    video_options_error as video_options_error,
)
from .skill_server_session import (  # noqa: F401
    _session_create as _session_create,
    _session_list as _session_list,
    _session_reset as _session_reset,
    _session_send as _session_send,
)
from .tools.annotations import DESTRUCTIVE_LOCAL, DESTRUCTIVE_REMOTE, MUTATES_REMOTE, READS_PRIVATE_REMOTE

logger = logging.getLogger(__name__)


@_tool_if("session", annotations=DESTRUCTIVE_REMOTE)
async def session(
    action: Literal["create", "send", "list", "reset", "reset_one", "reset_all", "operation_status", "operation_result"],
    session_id: Optional[str] = None,
    message: Optional[str] = None,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    image_path: Optional[str] = None,
    include_text: bool = True,
) -> list[TextContent]:
    """Manage sessions and background operations.

    For operation_status or operation_result, pass the operation handle as
    session_id. For operation_result, include_text=false returns the verified
    file without the preview. reset/reset_one need a session ID.
    """
    try:
        if action in {"operation_status", "operation_result"}:
            if not session_id or not session_id.strip():
                return domain_text(
                    _invalid_argument_result("session_id must contain an operation handle."),
                    "An operation handle is required.",
                )
            from gemini_web_core.infrastructure.operation_store import OperationStore
            from .services.operations import OperationService

            service = OperationService(
                OperationStore(),
                _s().get_gemini_client,
                _s().initialize_client,
                finalize_remote_chat_cleanup,
            )
            result = await (
                service.get_status(session_id)
                if action == "operation_status"
                else service.get_result(session_id)
            )
            if result.data is not None and result.data.operation == "gemini_run_task":
                from .tools.operations import _present

                return _present(result, include_text=include_text)
            omitted = False
            if action == "operation_result" and not include_text:
                result, omitted = omit_saved_preview(result)
            data = result.data
            text = f"Operation {data.operation_id}: {data.state.value}." if result.ok and data else "Operation lookup failed."
            if data and data.report:
                text += f"\n\n{data.report}"
            elif omitted:
                text += "\nFull result in verified local artifact."
            content = domain_text(result, text, use_result_data=True)
            return append_artifact_block(content, data.artifacts) if data and data.artifacts else content
        valid_image, safe_image_path, image_error = _s().validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )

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
        return domain_text(
            _invalid_argument_result(f"Unsupported session action: {action}"),
            "Invalid action",
        )

    except Exception as e:
        return exception_text(
            e,
            logger=logger,
            operation="session",
            preserve_message=True,
        )


@_tool_if("prompts", annotations=DESTRUCTIVE_LOCAL)
async def prompts(
    action: Literal["list", "get", "create", "delete"],
    name: Optional[str] = None,
    content: Optional[str] = None,
    category: Optional[str] = None,
) -> list[TextContent]:
    """Manage saved prompts."""
    try:
        mgr = _s().get_prompts()

        if action == "list":
            items = mgr.list_all()
            if not items:
                return [TextContent(type="text", text="No prompts")]
            lines = [f"{i}. {p['name']}" for i, p in enumerate(items, 1)]
            return [TextContent(type="text", text="\n".join(lines))]

        elif action == "get":
            if not name:
                return [TextContent(type="text", text="Name required")]
            prompt = mgr.get_by_name(name)
            if prompt:
                return [
                    TextContent(
                        type="text",
                        text=f"{prompt['name']}\n---\n{prompt['content']}",
                    )
                ]
            return [TextContent(type="text", text="Not found")]

        elif action == "create":
            if not name or not content:
                return [
                    TextContent(type="text", text="Name and content required")
                ]
            mgr.create(name, content, category or "general")
            return [TextContent(type="text", text=f"Created: {name}")]

        elif action == "delete":
            if not name:
                return [TextContent(type="text", text="Name required")]
            if mgr.delete(name):
                return [TextContent(type="text", text=f"Deleted: {name}")]
            return [TextContent(type="text", text="Not found")]

        return [TextContent(type="text", text="Invalid action")]

    except Exception as e:
        return _error_text(e, "Prompts")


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

    remote_chat_id = _s().extract_remote_chat_id(response)
    if remote_chat_id:
        parts.append(f"\n\nRemote chat ID: {remote_chat_id}")

    return [TextContent(type="text", text="".join(parts))]


_SKILL_TOOL_SPECS: tuple[tuple[str, Any, Any], ...] = (
    ("chat", chat, MUTATES_REMOTE),
    ("history", history, DESTRUCTIVE_REMOTE),
    ("account", account, READS_PRIVATE_REMOTE),
    ("scheduled", scheduled, DESTRUCTIVE_REMOTE),
    ("create", create, MUTATES_REMOTE),
    ("edit", edit, MUTATES_REMOTE),
    ("session", session, DESTRUCTIVE_REMOTE),
    ("prompts", prompts, DESTRUCTIVE_LOCAL),
)


def _bind_owner_module(fn: Any, owner_mod: Any) -> Any:
    if owner_mod is None or not callable(fn):
        return fn
    if _inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def _async_wrapped(*args: Any, **kwargs: Any) -> Any:
            token = _active_skill_server.set(owner_mod)
            try:
                return await fn(*args, **kwargs)
            finally:
                _active_skill_server.reset(token)

        return _async_wrapped

    @wraps(fn)
    def _sync_wrapped(*args: Any, **kwargs: Any) -> Any:
        token = _active_skill_server.set(owner_mod)
        try:
            return fn(*args, **kwargs)
        finally:
            _active_skill_server.reset(token)

    return _sync_wrapped


_OWNER_BOUND_EXPORT_NAMES: tuple[str, ...] = (
    "cookie",
    "doctor",
    "cleanup",
    "_format_response",
    "_account_capabilities",
    "_account_features",
    "_account_library",
    "_account_links",
    "_account_manifest",
    "_account_models",
    "_account_modes",
    "_account_notebooks",
    "_account_scheduled",
    "_account_status",
    "_account_usage",
    "_history_delete_text",
    "_history_dispatch",
    "_history_export_text",
    "_history_list_text",
    "_history_read_text",
    "_history_search_text",
    "_scheduled_create",
    "_scheduled_delete",
    "_scheduled_get",
    "_scheduled_list",
    "_session_create",
    "_session_list",
    "_session_reset",
    "_session_send",
    "_skill_input_artifacts",
    "_skill_media_result",
)


def register_skill_tools(
    mcp_server: Any,
    default_tools: set[str],
    on_demand_tools: set[str],
    skill_mode: str,
    owner_mod: Any = None,
) -> dict[str, Any]:
    """Register enabled skill tools on the active skill_server.mcp instance (safe across module reloads)."""
    from . import skill_server_helpers as _helpers

    bound: dict[str, Any] = {}
    for tool_name, fn, annotations in _SKILL_TOOL_SPECS:
        wrapped = _bind_owner_module(fn, owner_mod)
        bound[tool_name] = wrapped
        should_register = (
            tool_name in default_tools
            or (tool_name in on_demand_tools and skill_mode == "full")
        )
        if should_register:
            existing_tools = getattr(getattr(mcp_server, "_tool_manager", None), "_tools", None)
            if isinstance(existing_tools, dict) and tool_name in existing_tools:
                continue
            mcp_server.tool(annotations=annotations)(wrapped)

    if owner_mod is not None:
        g = globals()
        for name in _OWNER_BOUND_EXPORT_NAMES:
            if name in g:
                bound[name] = _bind_owner_module(g[name], owner_mod)
        for helper_name in (
            "_ensure_config_dir",
            "_init_default_prompts",
            "_normalize_media_type",
            "_normalize_model",
            "_schedule_compact_chat_cleanup",
            "_schedule_compact_response_cleanup",
            "_schedule_skill_response_cleanup",
            "get_prompts",
        ):
            bound[helper_name] = _bind_owner_module(getattr(_helpers, helper_name), owner_mod)

        class _BoundPromptManager(_helpers.PromptManager):
            _default_owner = owner_mod

        bound["PromptManager"] = _BoundPromptManager
        bound["_build_chat_service"] = lambda mod=None: _helpers._build_chat_service(
            owner_mod if mod is None else mod
        )
        bound["_chat_service"] = _helpers._build_chat_service(owner_mod)
    return bound
