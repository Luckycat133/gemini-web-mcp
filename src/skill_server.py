#!/usr/bin/env python3
"""
Gemini Skill - Optimized MCP Server
Low-token, production-ready thin facade.
"""

import logging
import os
from pathlib import Path
import sys
import threading
from typing import Literal, Optional

try:
    from src.adapters.mcp_sdk import MCPServer, TextContent
except ImportError:
    print('Error: MCP SDK v2 required. Install with: pip install "mcp>=2,<3"')
    exit(1)

from . import __version__
from .client_wrapper import (
    cleanup_due_remote_chats as cleanup_due_remote_chats,
    create_session as create_session,
    finalize_remote_chat_cleanup as finalize_remote_chat_cleanup,
    finalize_remote_chat_cleanup_from_response as finalize_remote_chat_cleanup_from_response,
    get_cookie_from_browser as get_cookie_from_browser,
    get_cookie_status as get_cookie_status,
    get_gemini_client as get_gemini_client,
    init_startup_infrastructure,
    initialize_client as initialize_client,
    list_browser_cookie_profiles as list_browser_cookie_profiles,
    list_sessions as list_sessions,
    lookup_session as lookup_session,
    reset_client_async as reset_client_async,
    reset_session as reset_session,
    schedule_remote_chat_cleanup as schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response as schedule_remote_chat_cleanup_from_response,
    send_session_message as send_session_message,
    send_session_message_stream as send_session_message_stream,
    server_lifespan,
)
from .constants import (
    resolve_media_request as resolve_media_request,
    resolve_model_name as resolve_model_name,
)
from .infrastructure.account_identity import current_account_key as current_account_key
from .infrastructure.rpc_contracts import WEB_FEATURE_PROBES as WEB_FEATURE_PROBES, RawRPCData as _RawRPCData
from .infrastructure.rpc_parsers import extract_rpc_bodies as _extract_rpc_bodies
from .resources import default_prompts_resource
from .services.account import (
    execute_observed_rpc as _execute_observed_rpc,
    get_probe as _get_probe,
    parse_library_capability as _parse_library_capability,
    parse_public_link_entry as _parse_public_link_entry,
    parse_tool_mode_entry as _parse_tool_mode_entry,
    parse_usage_entry as _parse_usage_entry,
    summarize_rpc_response as _summarize_probe_response,
)
from .services.cleanup import (
    cleanup_test_artifacts_payload as _cleanup_test_artifacts_payload,
    format_cleanup_markdown as _format_cleanup_markdown,
)
from .services.doctor import (
    doctor_payload as _doctor_payload,
    format_doctor_markdown as _format_doctor_markdown,
)
from .services.history import delete_chat_result as _delete_chat_result
from .services.manifest import (
    format_tool_manifest_markdown as _format_tool_manifest_markdown,
    format_web_capabilities_markdown as _format_web_capabilities_markdown,
    tool_manifest_payload as _tool_manifest_payload,
    web_capabilities_payload as _web_capabilities_payload,
)
from .services.media_generation import MusicDuration, MusicVocals, generate_media_response as generate_media_response
from .services.media_storage import _save_generated_media as _save_generated_media
from .services.native_media_generation import native_media_enabled as native_media_enabled
from .services.native_media_inline import submit_and_wait_native_media as submit_and_wait_native_media
from .services.music_recovery import fetch_music_media_from_chat as fetch_music_media_from_chat
from .services.notebooks import fetch_native_notebooks as _fetch_native_notebooks
from .services.prompt_store import PromptStore
from .services.scheduled import (
    fetch_scheduled_registry as _fetch_scheduled_registry,
    fetch_scheduled_task_by_id as _fetch_scheduled_task_by_id,
    parse_scheduled_action_create_body as _parse_scheduled_action_create_body,
    parse_scheduled_action_task_entry as _parse_scheduled_action_task_entry,
    scheduled_daily_payload as _scheduled_daily_payload,
)
from .skill_admin_bridge import (
    _account_capabilities,
    _account_features,
    _account_library,
    _account_links,
    _account_manifest,
    _account_models,
    _account_modes,
    _account_notebooks,
    _account_scheduled,
    _account_status,
    _account_usage,
    _history_delete_text,
    _history_dispatch,
    _history_export_text,
    _history_list_text,
    _history_read_text,
    _history_search_text,
    _scheduled_create,
    _scheduled_delete,
    _scheduled_get,
    _scheduled_list,
    account_bridge,
    cleanup_bridge,
    cookie_bridge,
    doctor_bridge,
    history_bridge,
    prompts_bridge,
    scheduled_bridge,
)
from .skill_media_bridge import (
    _execute_sync_skill_media,
    _execute_sync_skill_media_validation_failure,
    _reject_skill_media_option,
    _skill_input_artifacts,
    _skill_media_result,
    create_bridge,
    edit_bridge,
)
from .skill_session_bridge import (
    _account_changed_skill_text,
    _bind_skill_facade,
    _wrap_facade_callable,
    _build_chat_service,
    _dispatch_skill_session_message,
    _error_text,
    _format_response,
    _schedule_compact_chat_cleanup,
    _schedule_compact_response_cleanup,
    _schedule_skill_response_cleanup,
    _session_create,
    _session_failure_text,
    _session_list,
    _session_not_found_result,
    _session_reset,
    _session_send,
    _truncate_text,
    _validate_skill_image_input,
    chat_bridge,
    session_bridge,
)
from .tools.annotations import (
    DESTRUCTIVE_LOCAL,
    DESTRUCTIVE_REMOTE,
    MUTATES_REMOTE,
    READS_PRIVATE_REMOTE,
)
from .tools.utils import (
    extract_remote_chat_id as extract_remote_chat_id,
    validate_optional_image_path as validate_optional_image_path,
)

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

CONFIG_DIR = Path(os.environ.get("GEMINI_CONFIG_DIR", ".gemini"))
PROMPTS_FILE = CONFIG_DIR / "prompts.json"
DEFAULT_PROMPTS_FILE = default_prompts_resource()

MODEL_ALIASES = {
    "l": "flash-lite",
    "f": "flash",
    "t": "thinking",
    "p": "pro",
    "lite": "flash-lite",
    "pro": "pro",
}

MEDIA_TYPES = {"img": "image", "picture": "image", "photo": "image"}

mcp = MCPServer(
    lifespan=server_lifespan,
    name="Gemini",
    version=__version__,
    instructions=f"""
# Gemini Skill (v{__version__})

## Tools
- **chat**: conversation
- **create**: generate media
- **edit**: modify images
- **session**: conversation history
- **history**: remote Gemini chat history
- **account**: account, models, manifest, capabilities, feature probes, links,
  usage, library, native notebooks, scheduled actions, modes
- **scheduled**: list, get by id, create daily, or delete scheduled actions
- **cookie**: authentication helper
- **doctor**: local preflight diagnostics
- **cleanup**: dry-run or delete test artifacts by marker

## Models
- flash (default for search and multimodal work), argon (writing and particularly difficult reasoning), pro (explicit needs)
- flash-lite requires fresh same-account basic Flash quota exhaustion and has no selectable thinking strength
- thinking_level: low, medium or high; standard/extended remain low/high aliases

## Media behavior
- image: Flash-Lite -> Nano Banana 2 Lite; Flash / Pro -> Nano Banana 2
- music: Lyria; upstream responses may not expose the exact version
- video: uses the dedicated Gemini Web video mode; completion requires a verified video file

## Quick
chat(message="hi")
create(prompt="image", type="image")
""",
)

SKILL_MODE = os.environ.get("GEMINI_SKILL_MODE", "default")
DEFAULT_SKILL_TOOLS = {"chat", "create", "edit", "session"}
ON_DEMAND_SKILL_TOOLS = {"history", "account", "scheduled", "prompts"}


def _tool_if(tool_name: str, annotations=None):
    """条件性注册装饰器：仅在默认底座或 full 模式下注册对应工具。"""
    def decorator(func):
        should_register = (
            tool_name in DEFAULT_SKILL_TOOLS
            or (tool_name in ON_DEMAND_SKILL_TOOLS and SKILL_MODE == "full")
        )
        if should_register:
            if annotations is not None:
                return mcp.tool(annotations=annotations)(func)
            return mcp.tool()(func)
        return func
    return decorator


def _normalize_model(model: str) -> str:
    """Normalize model alias to standard name."""
    return MODEL_ALIASES.get(model.lower(), model)


def _normalize_media_type(media_type: str) -> str:
    """Normalize media type alias."""
    return MEDIA_TYPES.get(media_type.lower(), media_type)


def _ensure_config_dir() -> None:
    """Ensure config directory exists."""
    CONFIG_DIR.mkdir(exist_ok=True)


def _init_default_prompts() -> None:
    """Initialize with default prompts if none exist."""
    _ensure_config_dir()
    if not PROMPTS_FILE.exists() and DEFAULT_PROMPTS_FILE.is_file():
        PROMPTS_FILE.write_text(DEFAULT_PROMPTS_FILE.read_text(encoding="utf-8"), encoding="utf-8")
        logger.info("Initialized default prompts")


class PromptManager(PromptStore):
    """Prompt storage manager bound to the skill server config directory."""

    def __init__(self, file_path: Path):
        super().__init__(file_path, ensure_dir=lambda: _ensure_config_dir())


_prompt_manager: Optional[PromptManager] = None
_prompt_manager_lock = threading.Lock()


def get_prompts() -> PromptManager:
    """Get singleton prompt manager."""
    global _prompt_manager
    with _prompt_manager_lock:
        if _prompt_manager is None:
            _prompt_manager = PromptManager(PROMPTS_FILE)
        return _prompt_manager


_SELF_FACADE = sys.modules[__name__]
_chat_service = _build_chat_service()


@_tool_if("chat", annotations=MUTATES_REMOTE)
async def chat(
    message: str,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    image_path: Optional[str] = None,
    session_id: Optional[str] = None,
    retain_chat: Optional[bool] = None,
    delete_after_seconds: Optional[int] = None,
) -> list[TextContent]:
    """Chat with Gemini - supports images and sessions."""
    with _bind_skill_facade(_SELF_FACADE):
        return await chat_bridge(
            message=message,
            model=model,
            thinking_level=thinking_level,
            learning_mode=learning_mode,
            image_path=image_path,
            session_id=session_id,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
        )


@_tool_if("history", annotations=DESTRUCTIVE_REMOTE)
async def history(
    action: Literal["list", "search", "read", "export", "delete"],
    chat_id: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 10,
    offset: int = 0,
    scan_turns: bool = False,
) -> list[TextContent]:
    """Manage remote Gemini Web chat history."""
    with _bind_skill_facade(_SELF_FACADE):
        return await history_bridge(
            action=action,
            chat_id=chat_id,
            query=query,
            limit=limit,
            offset=offset,
            scan_turns=scan_turns,
        )


@_tool_if("account", annotations=READS_PRIVATE_REMOTE)
async def account(
    action: Literal[
        "status",
        "models",
        "manifest",
        "capabilities",
        "features",
        "links",
        "usage",
        "library",
        "notebooks",
        "scheduled",
        "modes",
    ] = "status",
) -> list[TextContent]:
    """Inspect Gemini account status and available models."""
    with _bind_skill_facade(_SELF_FACADE):
        return await account_bridge(action=action)


@_tool_if("scheduled", annotations=DESTRUCTIVE_REMOTE)
async def scheduled(
    action: Literal["list", "get", "create", "delete"] = "list",
    title: str = "",
    instructions: str = "",
    action_id: str = "",
    hour: int = 9,
    timezone_name: str = "Asia/Shanghai",
) -> list[TextContent]:
    """List, get by id, create daily, or delete Gemini Web scheduled actions."""
    with _bind_skill_facade(_SELF_FACADE):
        return await scheduled_bridge(
            action=action,
            title=title,
            instructions=instructions,
            action_id=action_id,
            hour=hour,
            timezone_name=timezone_name,
        )


@_tool_if("create", annotations=MUTATES_REMOTE)
async def create(
    prompt: str,
    type: Literal["image", "video", "music"] = "image",
    model: str = "flash",
    thinking_level: str = "standard",
    image_path: Optional[str] = None,
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    output_dir: Optional[str] = None,
    filename: Optional[str] = None,
    background: bool = True,
    operation_id: Optional[str] = None,
    duration_seconds: Optional[int] = None,
    aspect_ratio: Literal["16:9", "9:16"] | None = None,
    image_paths: list[str] | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
) -> list[TextContent]:
    """Generate image/video/music in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    Synchronous Web video and music wait on the original job. Use the returned
    handle to recover a result if no verified artifact is available yet.
    Background images accept ordered image_paths and can edit a verified saved
    image by source_operation_id and optional source_artifact_id. The saved
    image is attached before any other references.
    For video, model="gemini-omni-1.2-flash" explicitly uses the paid Gemini API
    with GEMINI_API_KEY and background mode. This route accepts duration_seconds from 3 to 15.
    Web video accepts duration_seconds=10 or 15 and aspect_ratio="16:9" or "9:16".
    Web music accepts music_duration (short, standard) and music_vocals
    (instrumental, vocals, auto).
    """
    with _bind_skill_facade(_SELF_FACADE):
        return await create_bridge(
            prompt=prompt,
            type=type,
            model=model,
            thinking_level=thinking_level,
            image_path=image_path,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            output_dir=output_dir,
            filename=filename,
            background=background,
            operation_id=operation_id,
            duration_seconds=duration_seconds,
            aspect_ratio=aspect_ratio,
            image_paths=image_paths,
            source_operation_id=source_operation_id,
            source_artifact_id=source_artifact_id,
            music_duration=music_duration,
            music_vocals=music_vocals,
        )


@_tool_if("edit", annotations=MUTATES_REMOTE)
async def edit(
    image_path: str,
    prompt: str,
    model: str = "flash",
    thinking_level: str = "standard",
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    output_dir: Optional[str] = None,
    filename: Optional[str] = None,
    background: bool = True,
    operation_id: Optional[str] = None,
) -> list[TextContent]:
    """Edit an image in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    """
    with _bind_skill_facade(_SELF_FACADE):
        return await edit_bridge(
            image_path=image_path,
            prompt=prompt,
            model=model,
            thinking_level=thinking_level,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            output_dir=output_dir,
            filename=filename,
            background=background,
            operation_id=operation_id,
        )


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
    with _bind_skill_facade(_SELF_FACADE):
        return await session_bridge(
            action=action,
            session_id=session_id,
            message=message,
            model=model,
            thinking_level=thinking_level,
            learning_mode=learning_mode,
            image_path=image_path,
            include_text=include_text,
        )


@_tool_if("prompts", annotations=DESTRUCTIVE_LOCAL)
async def prompts(
    action: Literal["list", "get", "create", "delete"],
    name: Optional[str] = None,
    content: Optional[str] = None,
    category: Optional[str] = None,
) -> list[TextContent]:
    """Manage saved prompts."""
    with _bind_skill_facade(_SELF_FACADE):
        return await prompts_bridge(action=action, name=name, content=content, category=category)


async def cookie(
    action: Literal["status", "get", "profiles"],
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    profile: str = "",
) -> list[TextContent]:
    """Manage authentication cookies."""
    with _bind_skill_facade(_SELF_FACADE):
        return await cookie_bridge(action=action, browser=browser, profile=profile)


async def doctor(
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    validate_browser: bool = False,
) -> list[TextContent]:
    """Run local preflight diagnostics without exposing cookie values."""
    with _bind_skill_facade(_SELF_FACADE):
        return await doctor_bridge(browser=browser, validate_browser=validate_browser)


async def cleanup(
    markers: str = "codex-,Cleanup Verification Marker",
    target: Literal["all", "chats", "scheduled"] = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> list[TextContent]:
    """Find or delete test artifacts by explicit marker. Defaults to dry-run."""
    with _bind_skill_facade(_SELF_FACADE):
        return await cleanup_bridge(
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )


for _helper_name in (
    "_account_capabilities", "_account_changed_skill_text", "_account_features",
    "_account_library", "_account_links", "_account_manifest", "_account_models",
    "_account_modes", "_account_notebooks", "_account_scheduled", "_account_status",
    "_account_usage", "_build_chat_service", "_dispatch_skill_session_message",
    "_execute_sync_skill_media", "_execute_sync_skill_media_validation_failure",
    "_format_response", "_history_delete_text", "_history_dispatch",
    "_history_export_text", "_history_list_text", "_history_read_text",
    "_history_search_text", "_reject_skill_media_option",
    "_schedule_compact_chat_cleanup", "_schedule_compact_response_cleanup",
    "_schedule_skill_response_cleanup", "_scheduled_create", "_scheduled_delete",
    "_scheduled_get", "_scheduled_list", "_session_create", "_session_failure_text",
    "_session_list", "_session_not_found_result", "_session_reset", "_session_send",
    "_skill_input_artifacts", "_skill_media_result", "_validate_skill_image_input",
):
    globals()[_helper_name] = _wrap_facade_callable(_SELF_FACADE, globals()[_helper_name])
del _helper_name


def main() -> None:
    """Run the server."""
    _init_default_prompts()
    init_startup_infrastructure()
    mcp.run()


__all__ = [
    "CONFIG_DIR", "DEFAULT_PROMPTS_FILE", "DEFAULT_SKILL_TOOLS", "MEDIA_TYPES", "MODEL_ALIASES",
    "ON_DEMAND_SKILL_TOOLS", "PROMPTS_FILE", "PromptManager", "SKILL_MODE", "WEB_FEATURE_PROBES",
    "_RawRPCData", "_account_capabilities", "_account_changed_skill_text", "_account_features",
    "_account_library", "_account_links", "_account_manifest", "_account_models",
    "_account_modes", "_account_notebooks", "_account_scheduled", "_account_status",
    "_account_usage", "_build_chat_service", "_chat_service", "_cleanup_test_artifacts_payload",
    "_delete_chat_result", "_dispatch_skill_session_message", "_doctor_payload",
    "_ensure_config_dir", "_error_text", "_execute_observed_rpc", "_execute_sync_skill_media",
    "_execute_sync_skill_media_validation_failure", "_extract_rpc_bodies",
    "_fetch_native_notebooks", "_fetch_scheduled_registry", "_fetch_scheduled_task_by_id",
    "_format_cleanup_markdown", "_format_doctor_markdown", "_format_response",
    "_format_tool_manifest_markdown", "_format_web_capabilities_markdown", "_get_probe",
    "_history_delete_text", "_history_dispatch", "_history_export_text", "_history_list_text",
    "_history_read_text", "_history_search_text", "_init_default_prompts",
    "_normalize_media_type", "_normalize_model", "_parse_library_capability",
    "_parse_public_link_entry", "_parse_scheduled_action_create_body",
    "_parse_scheduled_action_task_entry", "_parse_tool_mode_entry", "_parse_usage_entry",
    "_reject_skill_media_option", "_save_generated_media", "_schedule_compact_chat_cleanup",
    "_schedule_compact_response_cleanup", "_schedule_skill_response_cleanup", "_scheduled_create",
    "_scheduled_daily_payload", "_scheduled_delete", "_scheduled_get", "_scheduled_list",
    "_session_create", "_session_failure_text", "_session_list", "_session_not_found_result",
    "_session_reset", "_session_send", "_skill_input_artifacts", "_skill_media_result",
    "_summarize_probe_response", "_tool_if", "_tool_manifest_payload", "_truncate_text",
    "_validate_skill_image_input", "_web_capabilities_payload", "account", "chat", "cleanup",
    "cleanup_due_remote_chats", "cookie", "create", "create_session", "current_account_key",
    "doctor", "edit", "extract_remote_chat_id", "fetch_music_media_from_chat",
    "finalize_remote_chat_cleanup", "finalize_remote_chat_cleanup_from_response",
    "generate_media_response", "get_cookie_from_browser", "get_cookie_status",
    "get_gemini_client", "get_prompts", "history", "initialize_client",
    "list_browser_cookie_profiles", "list_sessions", "lookup_session", "main", "mcp",
    "native_media_enabled", "prompts", "reset_client_async", "reset_session",
    "resolve_media_request", "resolve_model_name", "schedule_remote_chat_cleanup",
    "schedule_remote_chat_cleanup_from_response", "scheduled", "send_session_message",
    "send_session_message_stream", "session", "submit_and_wait_native_media",
    "validate_optional_image_path",
]

if __name__ == "__main__":
    main()
