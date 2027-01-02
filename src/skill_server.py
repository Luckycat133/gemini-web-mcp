#!/usr/bin/env python3
"""
Gemini Skill - Optimized MCP Server
Low-token, production-ready.
"""

import logging
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

try:
    from src.adapters.mcp_sdk import MCPServer, TextContent
except ImportError:
    print('Error: MCP SDK v2 required. Install with: pip install "mcp>=2,<3"')
    exit(1)

from . import __version__
from .verification import reject_unsupported_verification
from .adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text, exception_text
from .adapters.prompt_text import compact_prompt_detail, prompt_label, prompt_summary, prompt_text
from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    create_session,
    get_cookie_from_browser,
    get_cookie_status,
    get_gemini_client,
    init_startup_infrastructure,
    initialize_client,
    finalize_remote_chat_cleanup_from_response,
    finalize_remote_chat_cleanup,
    list_browser_cookie_profiles,
    list_sessions,
    lookup_session,
    reset_client_async,
    reset_session,
    schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response,
    send_session_message,
    send_session_message_stream,
    server_lifespan,
)
from gemini_web_core.constants import resolve_media_request, resolve_model_name
from .domain import (
    Artifact,
    ArtifactKind,
    ArtifactResultData,
    ArtifactState,
    CleanupObservation,
    ConversationLifecycleMetadata,
    DomainErrorCode,
    DomainResult,
    SessionLifecycleState,
)
from .services import (
    ChatRequest,
    ChatService,
    ChatServiceDependencies,
    CleanupStrategy,
    SessionMessageRequest,
    StartSessionRequest,
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    extract_response_artifacts,
    is_response_queued,
    response_image_items,
    observed_backend_from_response,
    response_chat_id,
    merge_artifacts,
)
from .services.search import invalid_reply_result
from .services.browser_profiles import normalize_browser_profiles, selection_label
from .services.prompt_catalog import CompactPromptManager as PromptManager, PromptCatalog, name_equivalence, prompt_error_message
from .services.music_recovery import fetch_music_media_from_chat, music_response_identity
from .services.media_generation import (
    ImageResolution, MediaGenerationProgress, MediaOutputFormat, MusicDuration, MusicGenre, MusicVocals,
    add_media_cleanup_evidence, compose_media_prompt, generate_media_response,
    music_option_arguments, music_options_error, video_options_error,
)
from .services.native_media_generation import native_media_enabled
from .services.native_media_inline import submit_and_wait_native_media
from .services.media_reply_evidence import MediaFrame
from .services.media_storage import (
    _MediaSaveOutcome, _save_generated_media, _valid_media_filename, reconcile_remote_media_types,
    classify_generated_media,
)
from types import SimpleNamespace
from .tools.annotations import (
    DESTRUCTIVE_LOCAL,
    DESTRUCTIVE_REMOTE,
    MUTATES_REMOTE,
    READS_PRIVATE_REMOTE,
)
from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBES, RawRPCData as _RawRPCData  # noqa: F401 (legacy helper exports)
from gemini_web_core.infrastructure.rpc_parsers import extract_rpc_bodies as _extract_rpc_bodies
from .resources import default_prompts_resource
from .services.account import (
    AccountRead, AccountReadError, account_failure, inspect_account_status_compat, inventory_success,
    observe_features, open_account_read, read_inventory_page, read_models, read_scheduled_page, read_usage_inventory,
    execute_observed_rpc as _execute_observed_rpc,  # noqa: F401 (legacy in-process export)
    get_probe as _get_probe,  # noqa: F401 (legacy in-process export)
    parse_library_capability as _parse_library_capability,  # noqa: F401 (legacy in-process export)
    parse_public_link_entry as _parse_public_link_entry,  # noqa: F401 (legacy in-process export)
    parse_tool_mode_entry as _parse_tool_mode_entry,  # noqa: F401 (legacy in-process export)
    parse_usage_entry as _parse_usage_entry,  # noqa: F401 (legacy in-process export)
    summarize_rpc_response as _summarize_probe_response,  # noqa: F401 (legacy in-process export)
)
from .services.cleanup import (
    cleanup_test_artifacts_payload as _cleanup_test_artifacts_payload,
    format_cleanup_markdown as _format_cleanup_markdown,
)
from .services.doctor import (
    doctor_payload as _doctor_payload,
    format_doctor_markdown as _format_doctor_markdown,
)
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.services.history import (
    account_read_scope, bind_account_read_client, check_account_read, clamp_int,
    _format_chat_export_markdown,
    delete_chat_result as _delete_chat_result,
)
from .services.history_catalog import is_history_identity
from .services.history_reads import (
    history_failure, load_history_catalog, verified_export_chat as _export_chat_result,
    verified_list_chats as _list_chats_result, verified_read_chat as _read_chat_result,
    verified_search_chats as _search_chats_result,
)
from .surfaces.profiles import ToolProfile
from .services.manifest import (
    format_tool_manifest_markdown as _format_tool_manifest_markdown,
    format_web_capabilities_markdown as _format_web_capabilities_markdown,
    tool_manifest_payload as _tool_manifest_payload,
    web_capabilities_payload as _web_capabilities_payload,
)
from .services.notebook_evidence import notebook_account_scope
from .services.notebooks import fetch_native_notebooks as _fetch_native_notebooks
from .services.scheduled import (
    create_daily_action as _create_daily_action_service,
    delete_action as _delete_scheduled_action_service,
    fetch_scheduled_registry as _fetch_scheduled_registry,
    fetch_scheduled_task_by_id as _fetch_scheduled_task_by_id,
    parse_scheduled_action_create_body as _parse_scheduled_action_create_body,
    parse_scheduled_action_task_entry as _parse_scheduled_action_task_entry,  # noqa: F401 (legacy in-process export)
    scheduled_daily_payload as _scheduled_daily_payload,
)
from .tools.utils import extract_remote_chat_id, validate_optional_image_path
from .services.media_inputs import image_workflow_options_error

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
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
- hydrogen (default for search and multimodal work), neon (deeper analysis), carbon (coding and complex work), auto (automatic routing)
- flash-lite requires fresh same-account basic Flash quota exhaustion and has no selectable thinking strength
- thinking_level: low, medium or high; standard/extended remain low/high aliases

## Media behavior
- image: Gemini Web image mode (Nano Banana 3); supports aspect_ratio (16:9/9:16/1:1/4:3/3:4), resolution (1K/2K), and output_format (image/gif)
- music: Gemini Web music mode (Lyria 3.5); supports duration, vocals, 18 genres, and photo-to-music (image_path)
- video: Gemini Web video mode (Gemini Omni); supports 10s/15s, 16:9/9:16, output_format (video/gif), up to 5 reference photos (image_paths), and video remix/edit (video_path); completion requires a verified video/GIF artifact

## Quick
chat(message="hi")
create(prompt="image", type="image")
""",
)

# ── 技能服务器分层（与 server.py 对齐）──────────────────────────────
SKILL_MODE = os.environ.get("GEMINI_SKILL_MODE", "default")
DEFAULT_SKILL_TOOLS = {"chat", "create", "edit", "session"}
ON_DEMAND_SKILL_TOOLS = {"history", "account", "scheduled", "prompts"}
_SKILL_PROFILE = ToolProfile(
    "compact",
    (SKILL_MODE,),
    frozenset(DEFAULT_SKILL_TOOLS | (ON_DEMAND_SKILL_TOOLS if SKILL_MODE == "full" else set())),
    () if SKILL_MODE in {"default", "full"} else (SKILL_MODE,),
)
# cookie、doctor、cleanup 下沉到服务器后台自动化，不在技能服务器暴露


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
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


def _init_default_prompts() -> None:
    """Initialize with default prompts if none exist."""
    _ensure_config_dir()
    if not PROMPTS_FILE.exists() and DEFAULT_PROMPTS_FILE.is_file():
        raw = DEFAULT_PROMPTS_FILE.read_text(encoding="utf-8").encode("utf-8")
        if PromptCatalog(PROMPTS_FILE, create_parent=True).seed(raw):
            logger.info("Initialized default prompts")


_prompt_manager: Optional[PromptManager] = None
_prompt_manager_lock = threading.Lock()


def get_prompts() -> PromptManager:
    """Get singleton prompt manager."""
    global _prompt_manager
    with _prompt_manager_lock:
        if _prompt_manager is None:
            _prompt_manager = PromptManager(PROMPTS_FILE)
        return _prompt_manager


def _truncate_text(text: Any, max_chars: int = 2000) -> str:
    value = str(text or "")
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n...[truncated]"


def _error_text(e: Exception, tool_name: str) -> list[TextContent]:
    """统一的工具错误返回：记录日志并返回给 agent 简短错误文本。"""
    logger.error(f"{tool_name} error: {e}")
    return [TextContent(type="text", text=f"Error: {e}")]


def _invalid_argument_result(message: str) -> DomainResult[None]:
    return DomainResult.failure(
        DomainErrorCode.INVALID_ARGUMENT,
        message,
        suggested_action="Correct the arguments and retry.",
        verification_status="input_rejected",
    )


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


def _schedule_skill_response_cleanup(response: Any, source: str, session: Any = None) -> None:
    """Mirror the primary MCP server's default remote-chat cleanup behavior."""
    cid = schedule_remote_chat_cleanup_from_response(response, source=source)
    if not cid and session is not None:
        schedule_remote_chat_cleanup(getattr(session, "cid", None), source=source)


def _schedule_compact_response_cleanup(
    response: Any,
    *,
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
) -> str | None:
    """Apply the same retention policy as the primary adapter."""
    return schedule_remote_chat_cleanup_from_response(
        response,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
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
    return schedule_remote_chat_cleanup(
        chat_id,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
        reschedule_pending=reschedule_pending,
        _owner_account=_owner_account,
    )


def _build_chat_service() -> ChatService:
    """Bind compact presentation behavior to the shared chat service."""
    return ChatService(
        ChatServiceDependencies(
            client_provider=lambda: get_gemini_client(),
            client_initializer=lambda: initialize_client(),
            cleanup_due_remote_chats=lambda client: cleanup_due_remote_chats(client),
            create_session=lambda *args, **kwargs: create_session(*args, **kwargs),
            lookup_session=lambda session_id: lookup_session(session_id),
            send_session_message=lambda *args, **kwargs: send_session_message(
                *args,
                **kwargs,
            ),
            send_session_message_stream=lambda *args, **kwargs: send_session_message_stream(
                *args,
                **kwargs,
            ),
            schedule_response_cleanup=_schedule_compact_response_cleanup,
            schedule_chat_cleanup=_schedule_compact_chat_cleanup,
            finalize_response_cleanup=lambda *args, **kwargs: finalize_remote_chat_cleanup_from_response(
                *args, **kwargs
            ),
            normalize_model=lambda model: _normalize_model(model),
            resolve_model=lambda model: resolve_model_name(model),
        )
    )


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
    try:
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )

        files = (safe_image_path,) if safe_image_path else ()

        if session_id:
            result = await _chat_service.send_session(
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
                    cleanup_source="skill_chat:session",
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                )
            )
            if result.ok and result.data is not None and result.data.reply is None:
                result = invalid_reply_result(result)
            if not result.ok or result.data is None:
                return domain_text(
                    result,
                    (f"SESSION_NOT_FOUND: Invalid session: {session_id}"
                     if result.error and result.error.code is DomainErrorCode.SESSION_NOT_FOUND else domain_failure_text(result)),
                )
        else:
            result = await _chat_service.generate(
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

        if result.ok and result.data is not None and result.data.reply is None:
            result = invalid_reply_result(result)
        if not result.ok or result.data is None:
            return domain_text(result, domain_failure_text(result))

        return attach_domain_result(
            _format_response(result.data.reply, text_override=result.data.answer_text),
            result,
            data=(
                {
                    "session_id": session_id,
                    "model": result.data.requested_model,
                    "lifecycle": result.data.lifecycle,
                }
                if session_id
                else {
                    "model": result.data.normalized_model,
                    "resolved_model": result.data.effective_model,
                    "lifecycle": result.data.lifecycle,
                }
            ),
        )

    except Exception as e:
        return exception_text(
            e,
            logger=logger,
            operation="chat",
            preserve_message=True,
        )


async def _history_list_text(client: object, limit: int, offset: int) -> list[TextContent]:
    target = clamp_int(limit, default=10, minimum=1, maximum=50) + clamp_int(offset, default=0, minimum=0, maximum=5000)
    chats, diagnostic = await load_history_catalog(client, target)
    result = _list_chats_result(chats, limit, offset, diagnostic=diagnostic, max_limit=50)
    assert result.data is not None
    page = result.data["items"]
    if not page:
        return domain_text(result, "No chats in current catalog", use_result_data=True)
    lines = []
    for i, item in enumerate(page, result.data["offset"] + 1):
        lines.append(f"{i}. {item['title']} ({item['id']})")
    if result.data["has_more"]:
        lines.append(f"next_offset={result.data['next_offset']}")
    return domain_text(result, "\n".join(lines), use_result_data=True)


async def _history_search_text(
    client: object,
    query: Optional[str],
    limit: int,
    offset: int,
    scan_turns: bool,
) -> list[TextContent]:
    needle = (query or "").strip()
    if not needle or (scan_turns and not hasattr(client, "read_chat")):
        result = await _search_chats_result(
            client,
            [],
            needle,
            limit,
            offset,
            scan_turns=scan_turns,
        )
        fallback = "query required" if not needle else "read_chat unavailable"
        return domain_text(result, fallback)
    target = clamp_int(limit, default=10, minimum=1, maximum=50) + clamp_int(offset, default=0, minimum=0, maximum=5000)
    chats, diagnostic = await load_history_catalog(client, target)
    result = await _search_chats_result(
        client,
        chats,
        needle,
        limit,
        offset,
        scan_turns=scan_turns,
        turns_per_chat=min(max(limit, 1), 20),
        max_chars_per_turn=1000,
        diagnostic=diagnostic,
        max_limit=50,
    )
    assert result.data is not None
    lines = []
    for match in result.data["matches"]:
        lines.append(f"{match['title']} ({match['id']})")
        for snippet in match.get("snippets", [])[:3]:
            if snippet.get("error"):
                lines.append(f"  read error: {snippet['error']}")
            else:
                lines.append(
                    f"  turn {snippet.get('turn_index')} {snippet.get('role')}: "
                    f"{_truncate_text(snippet.get('text', ''), 240)}"
                )
    if result.data["has_more"]:
        lines.append(f"next_offset={result.data['next_offset']}")
    if result.data["diagnostic"].get("turn_scan", {}).get("unverified_count"):
        lines.append("Some chat reads were unverified; search is incomplete.")
    return domain_text(result, "\n".join(lines) if lines else "No matches", use_result_data=True)


async def _history_read_text(client: object, chat_id: Optional[str], limit: int) -> list[TextContent]:
    result = await _read_chat_result(client, chat_id or "", limit, 2000, max_limit=50)
    if not result.ok:
        if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value:
            return domain_text(result, "chat_id required")
        return domain_text(result, "read_chat unavailable")
    assert result.data is not None
    if not result.meta.details.get("found"):
        return domain_text(result, f"Chat not observed: {chat_id}", use_result_data=True)
    if not result.data["turns"]:
        return domain_text(result, "No turns", use_result_data=True)
    lines = [f"{turn['role']}: {turn['text']}" for turn in result.data["turns"]]
    return domain_text(result, "\n\n".join(lines), use_result_data=True)


async def _history_export_text(client: object, chat_id: Optional[str], limit: int) -> list[TextContent]:
    async def _load_export_metadata() -> list[object]:
        chats, _diagnostic = await load_history_catalog(client, 500)
        return list(chats)

    result = await _export_chat_result(
        client,
        chat_id or "",
        limit,
        20000,
        metadata_loader=_load_export_metadata,
        max_limit=200,
    )
    if not result.ok:
        fallback = (
            "chat_id required"
            if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value
            else "read_chat unavailable"
        )
        return domain_text(result, fallback)
    assert result.data is not None
    if not result.meta.details.get("found"):
        return domain_text(result, f"Chat not observed: {chat_id}", use_result_data=True)
    return domain_text(
        result,
        _format_chat_export_markdown(result.data),
        use_result_data=True,
    )


async def _history_delete_text(client: object, chat_id: Optional[str]) -> list[TextContent]:
    result = await _delete_chat_result(client, chat_id or "", reconcile_owned_cleanup=True)
    if not result.ok:
        if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value:
            return domain_text(result, "chat_id required")
        if result.error_code == DomainErrorCode.CAPABILITY_UNAVAILABLE.value:
            return domain_text(result, "delete_chat unavailable")
        if result.data is None:
            return domain_text(result, domain_failure_text(result))
        status = result.data["verification"]["status"]
        if status == "still_present":
            return domain_text(result, f"Delete not verified: {result.data['chat_id']} is still present", use_result_data=True)
        return domain_text(
            result,
            f"Delete requested: {result.data['chat_id']} (read-back verification failed)",
            use_result_data=True,
        )
    assert result.data is not None
    if result.data["deleted"] is True:
        text = f"Deleted and verified absent: {result.data['chat_id']}"
    else:
        text = f"Delete requested: {result.data['chat_id']} (not independently verified)"
    return domain_text(result, text, use_result_data=True)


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
    if ((action in {"read", "export"} and not is_history_identity(chat_id))
            or (action == "delete" and not str(chat_id or "").strip())):
        result: DomainResult[Any] = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "chat_id is required.")
        return domain_text(result, "chat_id required")
    if action == "search" and not str(query or "").strip():
        result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query is required.")
        return domain_text(result, "query required")
    owner = current_account_key()
    try:
        await initialize_client()
        current_owner = current_account_key()
        if not current_owner or (owner and owner != current_owner):
            result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
            return domain_text(result, "Gemini account changed or is unavailable.")
        owner = current_owner
        with account_read_scope(owner):
            if action != "delete":
                check_account_read()
            client = bind_account_read_client(get_gemini_client())
            if action != "delete":
                check_account_read()
            output = await _history_dispatch(client, action, chat_id, query, limit, offset, scan_turns)
            check_account_read()
            return output
    except PermissionError:
        result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
        return domain_text(result, "Gemini account changed or is unavailable.")
    except Exception as e:
        if owner and current_account_key() != owner:
            result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
            return domain_text(result, "Gemini account changed or is unavailable.")
        if action == "delete":
            return _error_text(e, "History")
        return domain_text(history_failure(e, f"history_{action}"), "Error: history evidence could not be verified.")


async def _history_dispatch(client: object, action: str, chat_id: Optional[str], query: Optional[str],
                            limit: int, offset: int, scan_turns: bool) -> list[TextContent]:
        if action == "list":
            return await _history_list_text(client, limit, offset)
        if action == "search":
            return await _history_search_text(client, query, limit, offset, scan_turns)
        if action == "read":
            return await _history_read_text(client, chat_id, limit)
        if action == "export":
            return await _history_export_text(client, chat_id, limit)
        if action == "delete":
            return await _history_delete_text(client, chat_id)

        return [TextContent(type="text", text="Invalid action")]



async def _account_capabilities() -> list[TextContent]:
    return [
        TextContent(
            type="text",
            text=_format_web_capabilities_markdown(_web_capabilities_payload()),
        )
    ]


async def _account_manifest() -> list[TextContent]:
    return [
        TextContent(
            type="text",
            text=_format_tool_manifest_markdown(_tool_manifest_payload(
                "all", profile=_SKILL_PROFILE, observed_names={tool.name for tool in await mcp.list_tools()},
            )),
        )
    ]


def _compact_account_error(error: BaseException, message: str = "Account inventory could not be verified.") -> list[TextContent]:
    result = account_failure(error)
    return domain_text(result, f"{message} {domain_failure_text(result)}")


def _compact_account_result(data: dict[str, Any], text: str, verification: str,
                            *, partial: bool = False) -> list[TextContent]:
    return domain_text(inventory_success(data, verification, partial=partial), text, use_result_data=True)


async def _account_models(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        models = await read_models(account)
        if not models:
            result = account_failure(AccountReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Runtime model registry is unavailable."))
            return domain_text(result, "No models")
        lines = []
        for model in models:
            availability = model["is_available"]
            label = "available" if availability is True else "unavailable" if availability is False else "unknown"
            lines.append(f"{model['display_name']}: {model['model_name']} ({label})")
        account.check()
        return _compact_account_result({"items": models}, "\n".join(lines) + "\nSDK cached registry; live availability is not independently verified.",
                                       "sdk_model_registry_unverified")
    except Exception as error:
        return _compact_account_error(error)


async def _account_features(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        if not callable(getattr(client, "_batch_execute", None)):
            result = account_failure(AccountReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Feature probes unavailable."))
            return domain_text(result, "feature probes unavailable")
        payload = await observe_features(account, "all")
        lines = []
        for row in payload["results"]:
            if row["ok"]:
                status = "ok"
            elif row["reject_code"] is not None:
                status = f"reject={row['reject_code']}"
            else:
                status = row.get("error_type") or row.get("error_code") or row["outcome"]
            lines.append(f"{row['surface']}.{row['name']}: {status}")
        if not payload["complete"]:
            lines.append(f"Only {payload['count']}/{payload['requested_count']} probes observed; remaining probes untested.")
        account.check()
        return _compact_account_result(payload, "\n".join(lines), "account_feature_observation", partial=not payload["complete"])
    except Exception as error:
        return _compact_account_error(error)


async def _account_links(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        payload = await read_inventory_page(account, "links", limit=20)
        lines = [f"{item['title'] or '(untitled)'} ({item['id']}) {item['url']}".strip() for item in payload["items"]]
        if payload["has_more"]:
            lines.append(f"More results in the observed response: next_offset={payload['next_offset']}.")
        account.check()
        return _compact_account_result(payload, "\n".join(lines) or "No public links", "account_page_observed")
    except Exception as error:
        return _compact_account_error(error)


async def _account_usage(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        payload = await read_usage_inventory(account, "all")
        lines = [f"{result['name']}: key={item['key']} limit={item['limit_value']} remaining={item['remaining_value']}"
                 for result in payload["results"] for item in result["entries"]]
        if payload.get("usage_info") is not None:
            from gemini_web_core.services.quota import format_quota_markdown
            lines.extend([f"Compute quota: {payload['usage_info_status']}", format_quota_markdown(payload["usage_info"], compact=True)])
        account.check()
        return _compact_account_result(payload, "\n".join(lines) or "No usage entries", "account_usage_observed")
    except Exception as error:
        return _compact_account_error(error)


async def _account_library(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        payload = await read_inventory_page(account, "library", limit=50)
        lines = [f"{item['name'] or ', '.join(item['aliases'])}: {item['description']}".strip()
                 for item in payload["items"]]
        if payload["has_more"]:
            lines.append(f"More results in the observed response: next_offset={payload['next_offset']}.")
        account.check()
        return _compact_account_result(payload, "\n".join(lines) or "No library capabilities", "account_page_observed")
    except Exception as error:
        return _compact_account_error(error)


async def _account_notebooks(client: Any) -> list[TextContent]:
    notebooks, _diagnostic = await _fetch_native_notebooks(client)
    if not notebooks:
        return [TextContent(type="text", text="No native Gemini notebooks")]
    lines = [
        f"{item.get('title') or '(untitled)'} ({item.get('id', '')}) sources={item.get('source_count') if item.get('source_count') is not None else 'unknown'}".strip()
        for item in notebooks[:30]
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_scheduled(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        payload = await read_scheduled_page(account, "all", limit=20)
        page = payload["results"][0]
        lines = []
        for item in page["items"]:
            label = f" {item['schedule_label']}" if item["schedule_label"] else ""
            lines.append(f"{item['title'] or '(untitled)'} ({item['id']}){label}".strip())
        if page["has_more"]:
            lines.append(f"More results in the observed response: next_offset={page['next_offset']}.")
        account.check()
        # The compact account action lists summaries, not saved instructions
        # or unrelated linked chat metadata; retain only the visible identities.
        summary_page = {**page, "items": [
            {key: item[key] for key in ("id", "title", "schedule_label", "enabled")} for item in page["items"]
        ]}
        return _compact_account_result({**payload, "results": [summary_page]},
                                       "\n".join(lines) or "No scheduled actions", "account_page_observed")
    except Exception as error:
        return _compact_account_error(error)


async def _account_modes(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        payload = await read_inventory_page(account, "modes", limit=100)
        lines = [f"mode_id={item['mode_id']} available={item['available']} quota={item['quota_value']} state={item['state']}"
                 for item in payload["items"]]
        if payload["has_more"]:
            lines.append(f"More results in the observed response: next_offset={payload['next_offset']}.")
        account.check()
        return _compact_account_result(payload, "\n".join(lines) or "No mode status entries", "account_page_observed")
    except Exception as error:
        return _compact_account_error(error)


async def _account_status(client: Any) -> list[TextContent]:
    try:
        account = AccountRead.from_client(client)
        status = await inspect_account_status_compat(client, scope=account)
        if status is None:
            result = account_failure(AccountReadError(DomainErrorCode.CAPABILITY_UNAVAILABLE, "Account inspection unavailable."))
            return domain_text(result, "account inspection unavailable")
        lines = [f"{key}: {value}" for key, value in status["summary"].items()]
        account.check()
        return _compact_account_result(status, "\n".join(lines), status["summary"]["status_evidence"])
    except Exception as error:
        return _compact_account_error(error)


# Auth-free actions (no client initialization needed).
_ACCOUNT_AUTH_FREE_ACTIONS: dict[str, Callable[[], Awaitable[list[TextContent]]]] = {
    "capabilities": _account_capabilities,
    "manifest": _account_manifest,
}

# Client-based actions; unsupported actions do not trigger private reads.
_ACCOUNT_CLIENT_ACTIONS: dict[str, Callable[[Any], Awaitable[list[TextContent]]]] = {
    "models": _account_models,
    "features": _account_features,
    "links": _account_links,
    "usage": _account_usage,
    "library": _account_library,
    "notebooks": _account_notebooks,
    "scheduled": _account_scheduled,
    "modes": _account_modes,
    "status": _account_status,
}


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
    try:
        auth_free_handler = _ACCOUNT_AUTH_FREE_ACTIONS.get(action)
        if auth_free_handler is not None:
            return await auth_free_handler()

        handler = _ACCOUNT_CLIENT_ACTIONS.get(action)
        if handler is None:
            return _compact_account_error(AccountReadError(DomainErrorCode.INVALID_ARGUMENT, "Unknown account inventory action."))
        account_scope = await open_account_read(initialize_client, get_gemini_client)
        with account_read_scope(account_scope.owner):
            account_scope.check()
            if action == "notebooks":
                with notebook_account_scope(account_scope.owner, current_account_key):
                    result = await handler(account_scope.client)
            else:
                result = await handler(account_scope.client)
            account_scope.check()
            return result
    except Exception as error:
        return _compact_account_error(error)


async def _scheduled_list(client: Any) -> list[TextContent]:
    entries, diagnostic = await _fetch_scheduled_registry(client, 500)
    lines: list[str] = []
    for item in entries[:20]:
        label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
        lines.append(f"{item.get('title') or '(untitled)'} ({item.get('id', '')}){label}".strip())
    if not lines and diagnostic.get("empty_hint"):
        lines.append("No scheduled actions")
        lines.append(f"Diagnostic: {diagnostic['empty_hint']}")
    return [TextContent(type="text", text="\n".join(lines) or "No scheduled actions")]


async def _scheduled_get(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    item, diagnostic = await _fetch_scheduled_task_by_id(client, clean_id, 500)
    if not item:
        status = "not_found_or_wrong_account"
        if diagnostic.get("matched_task") is False:
            status = "not_readable_by_id"
        return [TextContent(type="text", text=f"Get: {clean_id} ({status})")]
    enabled = item.get("enabled")
    enabled_text = "enabled" if enabled is True else "disabled" if enabled is False else "unknown"
    state = f" state={item.get('task_state')}" if item.get("task_state") else ""
    title = item.get("title") or "(untitled)"
    label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
    return [TextContent(type="text", text=f"Get: {title} ({item.get('id', clean_id)}) [{enabled_text}{state}]{label}")]


async def _scheduled_create(
    client: Any,
    title: str,
    instructions: str,
    hour: int,
    timezone_name: str,
) -> list[TextContent]:
    clean_title = title.strip()
    clean_instructions = instructions.strip()
    clean_timezone = timezone_name.strip()
    if not clean_title:
        return [TextContent(type="text", text="title required")]
    if not clean_instructions:
        return [TextContent(type="text", text="instructions required")]
    if hour < 0 or hour > 23:
        return [TextContent(type="text", text="hour must be 0..23")]
    result = await _create_daily_action_service(
        client,
        title=clean_title,
        instructions=clean_instructions,
        hour=hour,
        timezone_name=clean_timezone or "Asia/Shanghai",
        locale="zh-CN",
        max_chars=200,
        fetch_registry=_fetch_scheduled_registry,
        fetch_by_id=_fetch_scheduled_task_by_id,
        extract_bodies=_extract_rpc_bodies,
        parse_create=_parse_scheduled_action_create_body,
        payload_builder=_scheduled_daily_payload,
    )
    created_id = result.get("id", "")
    visible = bool(result.get("visible_in_registry"))
    verification_status = result.get("verification_status", "not_attempted")
    suffix = "" if visible else f" ({verification_status}; verify account context)"
    return [TextContent(type="text", text=f"Created: {created_id or clean_title}{suffix}")]


async def _scheduled_delete(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    result = await _delete_scheduled_action_service(
        client,
        action_id=clean_id,
        max_chars=200,
        fetch_registry=_fetch_scheduled_registry,
        fetch_by_id=_fetch_scheduled_task_by_id,
        extract_bodies=_extract_rpc_bodies,
    )
    verification_status = result.get("verification_status", "not_attempted")
    return [TextContent(type="text", text=f"Delete requested: {clean_id} ({verification_status})")]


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
    try:
        client = get_gemini_client()
        await initialize_client()
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="scheduled actions unavailable")]

        if action == "list":
            return await _scheduled_list(client)
        if action == "get":
            return await _scheduled_get(client, action_id)
        if action == "create":
            return await _scheduled_create(client, title, instructions, hour, timezone_name)
        if action == "delete":
            return await _scheduled_delete(client, action_id)
        return [TextContent(type="text", text="Invalid action")]
    except Exception as e:
        return _error_text(e, "Scheduled action")


def _skill_input_artifacts(
    safe_image_path: Optional[str],
    requested_model: str,
    request_model: Optional[str],
    effective_backend: Optional[str],
    *,
    observed_backend: Optional[str] = None,
    source_chat_id: Optional[str] = None,
) -> tuple[Artifact, ...]:
    if not safe_image_path:
        return ()
    return (
        artifact_from_local_path(
            ArtifactKind.IMAGE,
            safe_image_path,
            title=Path(safe_image_path).name,
            requested_backend=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            observed_backend=observed_backend,
            source_chat_id=source_chat_id,
        ),
    )


def _skill_media_result(
    response: Any,
    input_artifacts: tuple[Artifact, ...],
    *,
    requested_model: str,
    request_model: Optional[str],
    effective_backend: Optional[str],
    media_type: str,
    recovered_media: Optional[list] = None,
    saved_media: Optional[_MediaSaveOutcome] = None,
) -> tuple[ArtifactResultData, Any]:
    observed_backend = observed_backend_from_response(response)
    artifacts = extract_response_artifacts(
        response,
        media_type=media_type,
        requested_backend=requested_model,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
    )
    if recovered_media:
        artifacts = merge_artifacts(artifacts, extract_response_artifacts(
            SimpleNamespace(media=recovered_media, metadata=getattr(response, "metadata", [])),
            media_type=media_type, requested_backend=requested_model, request_model=request_model,
            effective_backend=effective_backend, observed_backend=observed_backend,
        ))
    if saved_media:
        artifacts = merge_artifacts(reconcile_remote_media_types(artifacts, saved_media.artifacts), saved_media.artifacts)
    data = ArtifactResultData(
        state=classify_generated_media(response, artifacts, media_type, saved_media.failures if saved_media else ()),
        artifacts=artifacts,
        input_artifacts=input_artifacts,
        requested_model=requested_model,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        source_chat_id=response_chat_id(response),
        media_type=media_type,
    )
    video_empty_action = (
        (
            "Review the cleanup status before retrying. "
            if data.source_chat_id
            else "No upstream chat ID was observed. "
        )
        + "No usable video was returned. Do not duplicate the request until its state is known."
        if media_type == "video" and data.state == ArtifactState.EMPTY
        else None
    )
    return data, artifact_result(
        data,
        save_failures=saved_media.failures if saved_media else (),
        empty_suggested_action=video_empty_action,
        empty_retryable=media_type != "video",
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
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: MediaOutputFormat | None = None,
    image_paths: list[str] | None = None,
    video_path: Optional[str] = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
) -> list[TextContent]:
    """Generate image/video/music in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    Synchronous Web video and music wait on the original job. Use the returned
    handle to recover a result if no verified artifact is available yet.
    Background images accept ordered image_paths and can edit a verified saved
    image by source_operation_id and optional source_artifact_id. The saved
    image is attached before any other references.
    Images accept aspect_ratio (16:9, 9:16, 1:1, 4:3, 3:4), resolution ("1K" or
    "2K" for static images), and output_format="image" or "gif" (GIF disables
    resolution and only allows 16:9/9:16).
    Web video accepts duration_seconds=10 or 15, aspect_ratio="16:9" or "9:16",
    and output_format="video" or "gif" (GIF disables duration_seconds).
    Web music accepts music_duration (short, standard), music_vocals
    (instrumental, vocals, auto), and music_genre.
    """
    if not background and operation_id is not None:
        return domain_text(_invalid_argument_result("operation_id requires background=true."),
                           "operation_id requires background=true.")
    if not prompt.strip():
        return domain_text(_invalid_argument_result("prompt must not be blank."), "Error: prompt must not be blank.")
    if not _valid_media_filename(filename):
        return domain_text(_invalid_argument_result("filename must be a single non-empty file name."),
                           "Error: filename must be a single non-empty file name.")
    requested_model = model
    media_type = _normalize_media_type(type)
    invalid = video_options_error(media_type=media_type, model=model, thinking_level=thinking_level,
                                  duration_seconds=duration_seconds, delete_after_seconds=delete_after_seconds,
                                  background=background, aspect_ratio=aspect_ratio, image_path=image_path,
                                  image_paths=image_paths, video_path=video_path, output_format=output_format,
                                  resolution=resolution)
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    invalid = music_options_error(
        media_type=media_type, music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    invalid = image_workflow_options_error(
        media_type=media_type, image_path=image_path, image_paths=image_paths, background=background,
        source_operation_id=source_operation_id, source_artifact_id=source_artifact_id,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    request_model: str | None = None
    effective_backend: str | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    response = None
    cleanup_finalized = False
    progress = MediaGenerationProgress()
    try:
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )
        from .tools.utils import validate_optional_video_path
        valid_video, safe_video_path, video_error = validate_optional_video_path(video_path)
        if not valid_video:
            return domain_text(
                _invalid_argument_result(video_error or "Invalid video path."),
                f"Error: {video_error}",
            )

        request: dict[str, Any] = {
            "prompt": prompt, "media_type": media_type, "model": model, "thinking_level": thinking_level,
            "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds, "edit": False, "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "image_paths": image_paths, "source_operation_id": source_operation_id,
            "source_artifact_id": source_artifact_id,
            **music_option_arguments(music_duration, music_vocals, music_genre),
        }
        if safe_video_path is not None:
            request["video_path"] = safe_video_path
        if output_format is not None:
            request["output_format"] = output_format
        if resolution is not None:
            request["resolution"] = resolution
        if background:
            from .services.background import submit_media
            submission = await submit_media(request, operation="create", operation_id=operation_id)
            return domain_text(submission, "Media task submitted." if submission.ok else "Media task submission failed.",
                               use_result_data=True)

        client = get_gemini_client()
        if not native_media_enabled(client, media_type):
            await initialize_client()
            client = get_gemini_client()
        if native_media_enabled(client, media_type):
            waited = await submit_and_wait_native_media(request, operation="create")
            inline_data = waited.data
            summary = (f"Media operation {inline_data.operation_id}: {inline_data.state.value}."
                       if inline_data and inline_data.operation_id else "")
            text = summary if waited.ok else f"{domain_failure_text(waited)}\n{summary}".rstrip()
            content = domain_text(waited, text, use_result_data=True)
            return append_artifact_block(content, getattr(inline_data, "artifacts", ()))
        await cleanup_due_remote_chats(client)

        model = _normalize_model(model)
        media_request = resolve_media_request(model, media_type, thinking_level)
        request_model = media_request["request_model"]
        effective_backend = media_request["backend_label"]

        media_prompt = compose_media_prompt(media_type, prompt)
        files = [p for p in (safe_image_path, safe_video_path) if p] or None
        input_artifacts = _skill_input_artifacts(safe_image_path, requested_model, request_model, effective_backend)

        media_kwargs: dict[str, Any] = {
            "arguments": dict(prompt=media_prompt, files=files, model=request_model, thinking_level=thinking_level),
            "schedule_cleanup": schedule_remote_chat_cleanup_from_response,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds,
            "source": f"skill_create:{media_type}",
            "media_type": media_type,
            "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "progress": progress,
            **music_option_arguments(music_duration, music_vocals, music_genre),
        }
        if output_format is not None:
            media_kwargs["output_format"] = output_format
        if resolution is not None:
            media_kwargs["resolution"] = resolution
        response = await generate_media_response(client, **media_kwargs)
        progress.check_response(response)
        presentation = MediaFrame.observe(response).response()
        input_artifacts = _skill_input_artifacts(
            safe_image_path,
            requested_model,
            request_model,
            effective_backend,
            observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
        )
        recovered_media = []
        if media_type == "music" and not getattr(presentation, "media", None):
            cid, rid, rcid = music_response_identity(presentation)
            if rid:
                try:
                    recovered_media = await fetch_music_media_from_chat(client, cid, rid=rid, rcid=rcid)
                except Exception:
                    logger.warning("Music read-back failed")
        if recovered_media:
            recovered_media = MediaFrame.observe(SimpleNamespace(
                metadata=presentation.metadata, rcid=presentation.rcid, media=recovered_media)).response().media
        saved_media = await _save_generated_media(
            presentation, media_type=media_type, output_dir=output_dir, filename=filename, prompt=prompt,
            media_items=recovered_media or None, requested_model=requested_model, request_model=request_model,
            effective_backend=effective_backend, observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(presentation),
            can_publish=lambda: progress.account_matches() and progress.response_matches(response),
        )
        progress.check_response(response)
        data, result = _skill_media_result(
            presentation,
            input_artifacts,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            media_type=media_type,
            recovered_media=recovered_media,
            saved_media=saved_media,
        )
        content = _format_response(
            presentation,
            media_type,
            backend_label=effective_backend,
            backend_note=media_request["note"],
        )
        if data.state == ArtifactState.EMPTY:
            content[0].text += "\n\nArtifact state: empty (no usable media URI was returned)."
            if media_type == "video":
                content[0].text += " Review cleanup status before retrying."
        elif data.state == ArtifactState.QUEUED:
            content[0].text += "\n\nArtifact state: queued (no completed media is available yet)."
        content = append_artifact_block(content, data.artifacts)
        if saved_media.lines:
            content[0].text += "\n\nSaved files:\n" + "\n".join(saved_media.lines)
        deferred = not retain_chat and (data.state == ArtifactState.QUEUED or bool(saved_media.failures))
        cleanup = await progress.finalize(
            finalize_remote_chat_cleanup_from_response, response, retain_chat=retain_chat or deferred,
            delete_after_seconds=delete_after_seconds,
            source=f"skill_create:{media_type}" + (":deferred" if deferred else ""),
        )
        result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
        result = add_media_cleanup_evidence(result, progress, cleanup)
        finalized = attach_domain_result(content, result, use_result_data=True)
        cleanup_finalized = True
        return finalized

    except Exception as e:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            input_artifacts=input_artifacts if progress.account_matches() else (),
            media_type=media_type,
            source_chat_id=progress.public_chat_id,
        )
        result = artifact_exception_result(
            e,
            data,
            logger=logger,
            operation=f"skill_create:{media_type}",
        )
        result = add_media_cleanup_evidence(result, progress)
        return attach_domain_result(
            _error_text(e, "Create"),
            result,
            use_result_data=True,
        )
    finally:
        if response is not None and not cleanup_finalized and progress.account_matches():
            try:
                retained = progress.interrupted_response(response)
                deferred = is_response_queued(retained) and not retain_chat
                schedule_remote_chat_cleanup_from_response(
                    retained, retain_chat=True,
                    delete_after_seconds=delete_after_seconds,
                    source=f"skill_create:{media_type}:interrupted" + (":deferred" if deferred else ""),
                )
            except Exception:
                logger.exception("Could not persist interrupted compact create cleanup")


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
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: Literal["image", "gif"] | None = None,
) -> list[TextContent]:
    """Edit an image in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    """
    if not background and operation_id is not None:
        return domain_text(_invalid_argument_result("operation_id requires background=true."),
                           "operation_id requires background=true.")
    if not prompt.strip():
        return domain_text(_invalid_argument_result("prompt must not be blank."), "Error: prompt must not be blank.")
    if not image_path.strip():
        return domain_text(_invalid_argument_result("image_path must not be blank."), "Error: image_path must not be blank.")
    if not _valid_media_filename(filename):
        return domain_text(_invalid_argument_result("filename must be a single non-empty file name."),
                           "Error: filename must be a single non-empty file name.")
    invalid = video_options_error(
        media_type="image", model=model, thinking_level=thinking_level,
        duration_seconds=None, delete_after_seconds=delete_after_seconds,
        background=background, aspect_ratio=aspect_ratio, output_format=output_format,
        resolution=resolution,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    requested_model = model
    request_model: str | None = None
    effective_backend: str | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    response = None
    cleanup_finalized = False
    progress = MediaGenerationProgress()
    try:
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )

        if background:
            from .services.background import submit_media
            edit_request: dict[str, Any] = {
                "prompt": prompt, "media_type": "image", "model": model, "thinking_level": thinking_level,
                "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
                "retain_chat": retain_chat,
                "delete_after_seconds": delete_after_seconds, "edit": True,
                "aspect_ratio": aspect_ratio,
            }
            if resolution is not None:
                edit_request["resolution"] = resolution
            if output_format is not None:
                edit_request["output_format"] = output_format
            submission = await submit_media(edit_request, operation="edit", operation_id=operation_id)
            return domain_text(submission, "Media edit submitted." if submission.ok else "Media edit submission failed.",
                               use_result_data=True)

        await initialize_client()
        client = get_gemini_client()
        await cleanup_due_remote_chats(client)

        model = _normalize_model(model)
        media_request = resolve_media_request(model, "image", thinking_level)
        request_model = media_request["request_model"]
        effective_backend = media_request["backend_label"]
        input_artifacts = _skill_input_artifacts(
            safe_image_path or image_path,
            requested_model,
            request_model,
            effective_backend,
        )

        edit_media_kwargs: dict[str, Any] = {
            "arguments": dict(prompt=f"Edit this image: {prompt}", files=[safe_image_path], model=request_model,
                              thinking_level=thinking_level),
            "schedule_cleanup": schedule_remote_chat_cleanup_from_response,
            "retain_chat": retain_chat, "delete_after_seconds": delete_after_seconds,
            "source": "skill_edit",
            "media_type": "image",
            "aspect_ratio": aspect_ratio,
            "progress": progress,
        }
        if resolution is not None:
            edit_media_kwargs["resolution"] = resolution
        if output_format is not None:
            edit_media_kwargs["output_format"] = output_format
        response = await generate_media_response(client, **edit_media_kwargs)
        progress.check_response(response)
        presentation = MediaFrame.observe(response).response()
        input_artifacts = _skill_input_artifacts(
            safe_image_path or image_path,
            requested_model,
            request_model,
            effective_backend,
            observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
        )
        saved_media = await _save_generated_media(
            presentation, media_type="image", output_dir=output_dir, filename=filename, prompt=prompt,
            requested_model=requested_model, request_model=request_model, effective_backend=effective_backend,
            observed_backend=observed_backend_from_response(presentation), source_chat_id=response_chat_id(presentation),
            can_publish=lambda: progress.account_matches() and progress.response_matches(response),
        )
        progress.check_response(response)
        data, result = _skill_media_result(
            presentation,
            input_artifacts,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            media_type="image_edit",
            saved_media=saved_media,
        )
        content = _format_response(
            presentation,
            "image",
            backend_label=effective_backend,
            backend_note=media_request["note"],
        )
        content = append_artifact_block(content, data.artifacts)
        if saved_media.lines:
            content[0].text += "\n\nSaved files:\n" + "\n".join(saved_media.lines)
        deferred = not retain_chat and (data.state == ArtifactState.QUEUED or bool(saved_media.failures))
        cleanup = await progress.finalize(
            finalize_remote_chat_cleanup_from_response, response, retain_chat=retain_chat or deferred,
            delete_after_seconds=delete_after_seconds,
            source="skill_edit" + (":deferred" if deferred else ""),
        )
        result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
        result = add_media_cleanup_evidence(result, progress, cleanup)
        finalized = attach_domain_result(content, result, use_result_data=True)
        cleanup_finalized = True
        return finalized

    except Exception as e:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            input_artifacts=input_artifacts if progress.account_matches() else (),
            media_type="image_edit",
            source_chat_id=progress.public_chat_id,
        )
        result = artifact_exception_result(
            e,
            data,
            logger=logger,
            operation="skill_edit",
        )
        result = add_media_cleanup_evidence(result, progress)
        return attach_domain_result(
            _error_text(e, "Edit"),
            result,
            use_result_data=True,
        )
    finally:
        if response is not None and not cleanup_finalized and progress.account_matches():
            try:
                retained = progress.interrupted_response(response)
                deferred = is_response_queued(retained) and not retain_chat
                schedule_remote_chat_cleanup_from_response(
                    retained, retain_chat=True,
                    delete_after_seconds=delete_after_seconds,
                    source="skill_edit:interrupted" + (":deferred" if deferred else ""),
                )
            except Exception:
                logger.exception("Could not persist interrupted compact edit cleanup")


async def _session_create(
    model: str,
    thinking_level: str,
    learning_mode: Optional[str],
) -> list[TextContent]:
    result = await _chat_service.start_session(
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
    result = await _chat_service.send_session(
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
    if result.ok and result.data is not None and result.data.reply is None:
        result = invalid_reply_result(result)
    if not result.ok or result.data is None:
        return domain_text(
            result,
            (f"SESSION_NOT_FOUND: Invalid session: {session_id}"
             if result.error and result.error.code is DomainErrorCode.SESSION_NOT_FOUND else domain_failure_text(result)),
        )
    return attach_domain_result(
        _format_response(result.data.reply, text_override=result.data.answer_text),
        result,
        data={
            "session_id": session_id,
            "model": result.data.requested_model,
            "lifecycle": result.data.lifecycle,
        },
    )


def _session_list() -> list[TextContent]:
    from .services.session_access import read_session_inventory, public_session_items
    inventory, failure = read_session_inventory(list_sessions, lookup_session)
    if failure is not None:
        return domain_text(failure, domain_failure_text(failure))
    assert inventory is not None
    sessions = public_session_items(inventory)
    items = [f"{i}. {data['session_id']} ({data['model']})" for i, data in enumerate(sessions, 1)]
    result = DomainResult.success({"count": len(sessions), "sessions": sessions})
    if not items:
        return domain_text(result, "No active sessions", use_result_data=True)
    return domain_text(result, "\n".join(items), use_result_data=True)


async def _session_reset(session_id: Optional[str], *, reset_all: bool = False) -> list[TextContent]:
    from .services.session_access import read_session_inventory, reset_owned_session, session_account_failure
    if reset_all:
        inventory, failure = read_session_inventory(list_sessions, lookup_session)
        if failure is not None:
            return domain_text(failure, domain_failure_text(failure))
        assert inventory is not None
        if not inventory.all_owned:
            result = session_account_failure()
            return domain_text(result, "Reset all is unavailable while other or unbound accounts have sessions.")
        reset_result = await reset_client_async()
        if current_account_key() != inventory.owner:
            result = session_account_failure()
            return domain_text(result, domain_failure_text(result))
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
    result = await reset_owned_session(session_id, lookup_session, reset_session)
    if not result.ok:
        return domain_text(
            result,
            (f"SESSION_NOT_FOUND: Invalid session: {session_id}"
             if result.error_code == DomainErrorCode.SESSION_NOT_FOUND else domain_failure_text(result)),
        )
    return domain_text(
        result,
        f"Session deleted: {session_id}",
        data={
            "session_id": session_id,
            "lifecycle": result.meta.details.get("lifecycle"),
        },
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
    try:
        if action in {"operation_status", "operation_result"}:
            if not session_id or not session_id.strip():
                return domain_text(_invalid_argument_result("session_id must contain an operation handle."),
                                   "An operation handle is required.")
            from gemini_web_core.infrastructure.operation_store import OperationStore
            from .services.operations import OperationService
            service = OperationService(OperationStore(), get_gemini_client, initialize_client,
                                       finalize_remote_chat_cleanup)
            result = await (service.get_status(session_id) if action == "operation_status"
                            else service.get_result(session_id))
            from .tools.operations import present_legacy_read

            return present_legacy_read(result, include_text=include_text or action == "operation_status",
                                       task_details=True)
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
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
        mgr = get_prompts()

        if action == "list":
            items = mgr.list_all()
            counts: dict[str, int] = {}
            for item in items:
                equivalent = name_equivalence(item["name"])
                counts[equivalent] = counts.get(equivalent, 0) + 1
            summaries = []
            lines = []
            for i, item in enumerate(items, 1):
                ambiguous = counts[name_equivalence(item["name"])] > 1
                label = prompt_label(item["name"])
                if ambiguous:
                    label += f" (ID: {prompt_label(item['id'])}; ambiguous name)"
                lines.append(f"{i}. {label}")
                summaries.append({**prompt_summary(item), "ambiguous_name": ambiguous})
            return [prompt_text("\n".join(lines) if lines else "No prompts",
                                ok=True, action="list", count=len(items), items=summaries)]

        elif action == "get":
            if not name:
                return [TextContent(type="text", text="Name required")]
            prompt = mgr.get_by_name(name)
            if prompt:
                return compact_prompt_detail(prompt)
            return [TextContent(type="text", text="Not found")]

        elif action == "create":
            if not name or not content:
                return [
                    TextContent(type="text", text="Name and content required")
                ]
            saved = mgr.upsert(name, content, category)
            return [prompt_text(f"{saved.outcome.capitalize()}: {prompt_label(saved.name)}",
                                ok=True, action="create", prompt_id=saved.prompt_id, name=saved.name,
                                category=saved.category, outcome=saved.outcome)]

        elif action == "delete":
            if not name:
                return [TextContent(type="text", text="Name required")]
            deleted = mgr.delete_receipt(name)
            if deleted is None:
                return [TextContent(type="text", text="Not found")]
            return [prompt_text(f"Deleted: {prompt_label(deleted.name)}", ok=True, action="delete",
                                prompt_id=deleted.prompt_id, name=deleted.name,
                                category=deleted.category, outcome=deleted.outcome)]

        return [TextContent(type="text", text="Invalid action")]

    except Exception as e:
        logger.error("Prompts error_type=%s", type(e).__name__)
        return [TextContent(type="text", text=f"Error: {prompt_error_message(e)}")]


# cookie 工具下沉到服务器后台自动化，不在技能服务器暴露
async def cookie(
    action: Literal["status", "get", "profiles"],
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    profile: str = "",
) -> list[TextContent]:
    """Manage authentication cookies."""
    try:
        if action == "status":
            status = get_cookie_status()
            return [
                TextContent(
                    type="text",
                    text=f"Cookie: {'OK' if status.get('has_cookie') else 'Missing'}",
                )
            ]

        elif action == "profiles":
            profiles = normalize_browser_profiles(browser, list_browser_cookie_profiles(browser, validate=True))
            lines = []
            for item in profiles:
                if item.get("error"):
                    error_code = f" [{item['error_code']}]" if item.get("error_code") else ""
                    lines.append(f"error: {item['error']}{error_code}")
                    continue
                available = "yes" if item.get("account_available") is True else "no" if item.get("account_available") is False else "unknown"
                selected = selection_label(item)
                detail = ", selection_status=ambiguous" if item.get("selection_status") == "ambiguous" else ""
                lines.append(
                    f"{item.get('profile', 'unknown')}: "
                    f"psid={'yes' if item.get('has_psid') else 'no'}, "
                    f"chrome_selected={selected}, "
                    f"account_available={available}, "
                    f"scheduled_registry_count={item.get('scheduled_registry_count') if item.get('scheduled_registry_count') is not None else 'unvalidated'}{detail}"
                )
            return [TextContent(type="text", text="\n".join(lines) or "No profiles")]

        elif action == "get":
            success = get_cookie_from_browser(browser, profile=profile)
            suffix = f" {profile}" if profile else ""
            return [
                TextContent(
                    type="text",
                    text=f"Cookie{suffix}: {'Loaded' if success else 'Failed'}",
                )
            ]

        return [TextContent(type="text", text="Invalid action")]

    except Exception as e:
        return _error_text(e, "Cookie")


# doctor 工具下沉到服务器后台自动化，不在技能服务器暴露
async def doctor(
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    validate_browser: bool = False,
) -> list[TextContent]:
    """Run local preflight diagnostics without exposing cookie values."""
    try:
        payload = _doctor_payload(browser=browser, validate_browser=validate_browser, profile=_SKILL_PROFILE,
                                  observed_names={tool.name for tool in await mcp.list_tools()})
        return [TextContent(type="text", text=_format_doctor_markdown(payload))]
    except Exception as e:
        return _error_text(e, "Doctor")


# cleanup 工具下沉到服务器后台自动化，不在技能服务器暴露
async def cleanup(
    markers: str = "codex-,Cleanup Verification Marker",
    target: Literal["all", "chats", "scheduled"] = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> list[TextContent]:
    """Find or delete test artifacts by explicit marker. Defaults to dry-run."""
    try:
        client = get_gemini_client()
        await initialize_client()
        payload = await _cleanup_test_artifacts_payload(
            client,
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )
        return [TextContent(type="text", text=_format_cleanup_markdown(payload))]
    except Exception as e:
        return _error_text(e, "Cleanup")


def _format_response(
    response: Any,
    media_type: str = "",
    backend_label: str | None = None,
    backend_note: str | None = None,
    *, text_override: str | None = None,
) -> list[TextContent]:
    """Format Gemini response to TextContent."""
    parts = []

    text = response.text if text_override is None else text_override
    if text:
        parts.append(text)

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

    remote_chat_id = extract_remote_chat_id(response)
    if remote_chat_id:
        parts.append(f"\n\nRemote chat ID: {remote_chat_id}")

    return [TextContent(type="text", text="".join(parts))]


def main() -> None:
    """Run the server."""
    reject_unsupported_verification()
    _init_default_prompts()

    # ── 基础设施自动化（AI 不可见）──────────────────────────────
    init_startup_infrastructure()

    mcp.run()


if __name__ == "__main__":
    main()
