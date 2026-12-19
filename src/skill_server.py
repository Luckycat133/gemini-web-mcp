#!/usr/bin/env python3
"""
Gemini Skill - Optimized MCP Server
Low-token, production-ready.
"""

import logging
import os
import sys
from pathlib import Path

try:
    from src.adapters.mcp_sdk import MCPServer, TextContent as TextContent
except ImportError:
    print('Error: MCP SDK v2 required. Install with: pip install "mcp>=2,<3"')
    exit(1)

from . import __version__
from gemini_web_core.client_wrapper import (
    init_startup_infrastructure,
    server_lifespan,
)
from .resources import default_prompts_resource

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

CONFIG_DIR = Path(os.environ.get("GEMINI_CONFIG_DIR", ".gemini"))
PROMPTS_FILE = CONFIG_DIR / "prompts.json"
DEFAULT_PROMPTS_FILE = default_prompts_resource()
_prompt_manager = None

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
# cookie、doctor、cleanup 下沉到服务器后台自动化，不在技能服务器暴露


from .skill_server_helpers import (  # noqa: E402
    _init_default_prompts,
)


def main() -> None:
    """Run the server."""
    _init_default_prompts()

    # ── 基础设施自动化（AI 不可见）──────────────────────────────
    init_startup_infrastructure()

    mcp.run()


if __name__ == "__main__":
    main()

from .skill_server_helpers import (  # noqa: E402
    Any as Any,
    ChatService as ChatService,
    ChatServiceDependencies as ChatServiceDependencies,
    CleanupObservation as CleanupObservation,
    ConversationLifecycleMetadata as ConversationLifecycleMetadata,
    DomainErrorCode as DomainErrorCode,
    DomainResult as DomainResult,
    Optional as Optional,
    PromptManager as PromptManager,
    SessionLifecycleState as SessionLifecycleState,
    _build_chat_service as _build_chat_service,
    _chat_service as _chat_service,
    _ensure_config_dir as _ensure_config_dir,
    _error_text as _error_text,
    _invalid_argument_result as _invalid_argument_result,
    _normalize_media_type as _normalize_media_type,
    _normalize_model as _normalize_model,
    _prompt_manager_lock as _prompt_manager_lock,
    _schedule_compact_chat_cleanup as _schedule_compact_chat_cleanup,
    _schedule_compact_response_cleanup as _schedule_compact_response_cleanup,
    _schedule_skill_response_cleanup as _schedule_skill_response_cleanup,
    _session_not_found_result as _session_not_found_result,
    _tool_if as _tool_if,
    _truncate_text as _truncate_text,
    get_prompts as get_prompts,
)

from .skill_server_handlers import (  # noqa: E402
    Artifact as Artifact,
    ArtifactKind as ArtifactKind,
    ArtifactResultData as ArtifactResultData,
    ArtifactState as ArtifactState,
    Awaitable as Awaitable,
    Callable as Callable,
    ChatRequest as ChatRequest,
    CleanupStrategy as CleanupStrategy,
    DESTRUCTIVE_LOCAL as DESTRUCTIVE_LOCAL,
    DESTRUCTIVE_REMOTE as DESTRUCTIVE_REMOTE,
    ImageResolution as ImageResolution,
    Literal as Literal,
    MUTATES_REMOTE as MUTATES_REMOTE,
    MediaGenerationProgress as MediaGenerationProgress,
    MediaOutputFormat as MediaOutputFormat,
    MusicDuration as MusicDuration,
    MusicGenre as MusicGenre,
    MusicVocals as MusicVocals,
    READS_PRIVATE_REMOTE as READS_PRIVATE_REMOTE,
    SessionMessageRequest as SessionMessageRequest,
    SimpleNamespace as SimpleNamespace,
    StartSessionRequest as StartSessionRequest,
    WEB_FEATURE_PROBES as WEB_FEATURE_PROBES,
    _MediaSaveOutcome as _MediaSaveOutcome,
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
    _format_response as _format_response,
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
    _session_create as _session_create,
    _session_list as _session_list,
    _session_reset as _session_reset,
    _session_send as _session_send,
    _skill_input_artifacts as _skill_input_artifacts,
    _skill_media_result as _skill_media_result,
    _valid_media_filename as _valid_media_filename,
    account as account,
    add_media_cleanup_evidence as add_media_cleanup_evidence,
    append_artifact_block as append_artifact_block,
    artifact_exception_result as artifact_exception_result,
    artifact_from_local_path as artifact_from_local_path,
    artifact_result as artifact_result,
    attach_domain_result as attach_domain_result,
    chat as chat,
    cleanup as cleanup,
    compose_media_prompt as compose_media_prompt,
    cookie as cookie,
    create as create,
    doctor as doctor,
    domain_failure_text as domain_failure_text,
    domain_text as domain_text,
    edit as edit,
    exception_text as exception_text,
    extract_response_artifacts as extract_response_artifacts,
    finalize_remote_chat_cleanup as finalize_remote_chat_cleanup,
    history as history,
    image_workflow_options_error as image_workflow_options_error,
    is_response_queued as is_response_queued,
    merge_artifacts as merge_artifacts,
    music_option_arguments as music_option_arguments,
    music_options_error as music_options_error,
    music_response_identity as music_response_identity,
    observed_backend_from_response as observed_backend_from_response,
    omit_saved_preview as omit_saved_preview,
    prompts as prompts,
    replace as replace,
    response_chat_id as response_chat_id,
    response_image_items as response_image_items,
    scheduled as scheduled,
    session as session,
    video_options_error as video_options_error,
)

from gemini_web_core.client_wrapper import (get_cookie_from_browser as get_cookie_from_browser, get_cookie_status as get_cookie_status, list_browser_cookie_profiles as list_browser_cookie_profiles, list_sessions as list_sessions, reset_client_async as reset_client_async, reset_session as reset_session, send_session_message_stream as send_session_message_stream)  # noqa: F401, E402
from .services.music_recovery import (fetch_music_media_from_chat as fetch_music_media_from_chat)  # noqa: F401, E402
from .services.media_generation import (generate_media_response as generate_media_response)  # noqa: F401, E402
from .services.native_media_generation import (native_media_enabled as native_media_enabled)  # noqa: F401, E402
from .services.native_media_inline import (submit_and_wait_native_media as submit_and_wait_native_media)  # noqa: F401, E402
from .services.media_storage import (_save_generated_media as _save_generated_media, reconcile_remote_media_types as reconcile_remote_media_types, classify_generated_media as classify_generated_media)  # noqa: F401, E402
from .services.account import (execute_observed_rpc as _execute_observed_rpc, get_probe as _get_probe, parse_library_capability as _parse_library_capability, parse_public_link_entry as _parse_public_link_entry, parse_tool_mode_entry as _parse_tool_mode_entry, parse_usage_entry as _parse_usage_entry, summarize_rpc_response as _summarize_probe_response)  # noqa: F401, E402
from .services.cleanup import (cleanup_test_artifacts_payload as _cleanup_test_artifacts_payload, format_cleanup_markdown as _format_cleanup_markdown)  # noqa: F401, E402
from .services.doctor import (doctor_payload as _doctor_payload, format_doctor_markdown as _format_doctor_markdown)  # noqa: F401, E402
from gemini_web_core.infrastructure.account_identity import (current_account_key as current_account_key)  # noqa: F401, E402
from gemini_web_core.services.history import (account_read_scope as account_read_scope, bind_account_read_client as bind_account_read_client, check_account_read as check_account_read, _format_chat_export_markdown as _format_chat_export_markdown, delete_chat_result as _delete_chat_result, export_chat_result as _export_chat_result, list_chats_result as _list_chats_result, read_chat_result as _read_chat_result, search_chats_result as _search_chats_result)  # noqa: F401, E402
from .services.manifest import (format_tool_manifest_markdown as _format_tool_manifest_markdown, format_web_capabilities_markdown as _format_web_capabilities_markdown, tool_manifest_payload as _tool_manifest_payload, web_capabilities_payload as _web_capabilities_payload)  # noqa: F401, E402
from .services.notebooks import (fetch_native_notebooks as _fetch_native_notebooks)  # noqa: F401, E402
from .services.scheduled import (create_daily_action as _create_daily_action_service, delete_action as _delete_scheduled_action_service, parse_scheduled_action_create_body as _parse_scheduled_action_create_body, parse_scheduled_action_task_entry as _parse_scheduled_action_task_entry)  # noqa: F401, E402
from .tools.utils import (extract_remote_chat_id as extract_remote_chat_id, validate_optional_image_path as validate_optional_image_path)  # noqa: F401, E402

from gemini_web_core.constants import (resolve_media_request as resolve_media_request)  # noqa: F401, E402
from gemini_web_core.infrastructure.rpc_parsers import (extract_rpc_bodies as _extract_rpc_bodies)  # noqa: F401, E402
from .services.scheduled import (fetch_scheduled_registry as _fetch_scheduled_registry, fetch_scheduled_task_by_id as _fetch_scheduled_task_by_id, scheduled_daily_payload as _scheduled_daily_payload)  # noqa: F401, E402

from .skill_server_handlers import register_skill_tools  # noqa: E402
globals().update(register_skill_tools(mcp, DEFAULT_SKILL_TOOLS, ON_DEMAND_SKILL_TOOLS, SKILL_MODE, owner_mod=sys.modules[__name__]))

from gemini_web_core.client_wrapper import (cleanup_due_remote_chats as cleanup_due_remote_chats, create_session as create_session, get_gemini_client as get_gemini_client, initialize_client as initialize_client, finalize_remote_chat_cleanup_from_response as finalize_remote_chat_cleanup_from_response, lookup_session as lookup_session, schedule_remote_chat_cleanup as schedule_remote_chat_cleanup, schedule_remote_chat_cleanup_from_response as schedule_remote_chat_cleanup_from_response, send_session_message as send_session_message)  # noqa: F401, E402

from gemini_web_core.constants import resolve_model_name as resolve_model_name  # noqa: F401, E402
