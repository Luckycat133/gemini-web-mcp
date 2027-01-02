"""
会话和 Gem 管理 MCP 工具
"""

from collections.abc import Coroutine
import logging
from typing import Any, Callable, Literal

from gemini_web_core.client_manager import (
    ClientAuthenticationRequired as ClientAuthenticationRequired,
    ClientRateLimited as ClientRateLimited,
)
from gemini_web_core.client_wrapper import (
    get_gemini_client as get_gemini_client,
    initialize_client as initialize_client,
)
from gemini_web_core.infrastructure.account_identity import current_account_key as current_account_key
from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,  # noqa: F401
    get_contract as get_contract,
)
from gemini_web_core.infrastructure.rpc_parsers import (
    extract_rpc_bodies as extract_registered_rpc_bodies,
    parse_conversation_metadata as parse_registered_conversation_metadata,
    parse_library_capability as parse_registered_library_capability,
    parse_native_notebook as parse_registered_native_notebook,
    parse_notebook_category as parse_registered_notebook_category,
    parse_public_link_entry as parse_registered_public_link_entry,
    parse_remy_goal_entry as parse_registered_remy_goal,
    parse_scheduled_action_create_body as parse_registered_scheduled_create,
    parse_scheduled_action_task_entry as parse_registered_scheduled_task,
    parse_tool_mode_entry as parse_registered_tool_mode,
    parse_usage_entry as parse_registered_usage,
    scheduled_task_state as registered_scheduled_task_state,
    summarize_rpc_response as summarize_registered_rpc_response,
)
from gemini_web_core.services.history import (
    account_read_scope as account_read_scope,
    check_account_read as check_account_read,
    conversation_history_payload as registered_conversation_history_payload,
)

from ..adapters import domain_text as domain_text, exception_text as exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import DomainErrorCode as DomainErrorCode, DomainResult as DomainResult
from ..services.cleanup import (
    cleanup_test_artifacts_payload as cleanup_test_artifacts_payload_service,
    format_cleanup_markdown,
    marker_hits,
    split_cleanup_markers,
)
from ..services.gems import (
    _find_gem_by_id as registered_find_gem_by_id,
    _gem_field as registered_gem_field,
    iter_gem_values as registered_iter_gems,
)
from ..services.manifest import (
    format_tool_manifest_markdown as format_registered_tool_manifest,
    format_web_capabilities_markdown as format_registered_web_capabilities,
    resolve_manage_tool_names,
    tool_manifest_payload as registered_tool_manifest_payload,
    web_capabilities_payload as registered_web_capabilities_payload,
)
from ..services.notebooks import (
    fetch_native_notebooks as fetch_native_notebooks_service,
    move_chat_to_notebook_payload as registered_move_chat_payload,
    native_notebooks_payload as registered_notebooks_payload,
    notebook_chats_payload as registered_notebook_chats_payload,
)
from ..services.scheduled import (
    scheduled_daily_payload as registered_scheduled_daily_payload,
)
from .annotations import DESTRUCTIVE_REMOTE as DESTRUCTIVE_REMOTE
from .manage_runtime import (  # noqa: F401
    _SCOPED_ACCOUNT_READ_TOOLS as _SCOPED_ACCOUNT_READ_TOOLS,
    _conditional_tool_decorator as _conditional_tool_decorator,
    _ensure_manage_client as _ensure_manage_client,
    _execute_observed_rpc as _execute_observed_rpc,
    _fetch_scheduled_registry as _fetch_scheduled_registry,
    _fetch_scheduled_task_by_id as _fetch_scheduled_task_by_id,
    _get_probe as _get_probe,
    _get_scheduled_task_entry_from_body as _get_scheduled_task_entry_from_body,
    _json_response as _json_response,
    _register_cleanup_tools as _register_cleanup_tools,
)
from .manifest_data import WEB_FEATURE_PROBES as WEB_FEATURE_PROBES

logger = logging.getLogger(__name__)

ResponseFormat = Literal["markdown", "json"]
HistoryResponseFormat = Literal["compact", "markdown", "json"]
FeatureSurface = Literal[
    "all",
    "history",
    "library",
    "notebooks",
    "remy",
    "sharing",
    "usage",
    "personalization",
    "import",
    "scheduled",
    "tool_modes",
]
UsageScope = Literal["quota", "model_state", "all"]
ScheduledScope = Literal["active", "inactive", "all"]
HistoryAction = Literal["list", "scan", "search", "remote_search", "read", "export"]
NotebookAction = Literal["list", "chats"]
NotebookSource = Literal["gemini", "notebooklm"]
AccountInventorySurface = Literal[
    "capabilities",
    "status",
    "features",
    "links",
    "usage",
    "library",
    "notebooks",
    "notebook_chats",
    "scheduled",
    "modes",
    "models",
    "devices",
    "storage_quota",
    "custom_mcp_servers",
    "artifact_versions",
    "artifact_version",
]
ManifestScope = Literal[
    "all",
    "chat",
    "core",
    "history",
    "account",
    "notebooks",
    "scheduled",
    "media",
    "files",
    "research",
    "gems",
    "cookie",
    "prompts",
]
DoctorStatus = Literal["ok", "warn", "error", "skip"]
CleanupTarget = Literal["all", "chats", "scheduled"]


async def _fetch_native_notebooks(client: Any, locale: str = "zh-CN") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return await fetch_native_notebooks_service(client, locale)


_split_cleanup_markers = split_cleanup_markers
_marker_hits = marker_hits


async def _cleanup_test_artifacts_payload(
    client: object,
    markers: str = "codex-,Cleanup Verification Marker",
    target: CleanupTarget = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> dict[str, Any]:
    """Compatibility adapter over the shared cleanup service."""
    return await cleanup_test_artifacts_payload_service(
        client,
        markers=markers,
        target=target,
        dry_run=dry_run,
        max_chats=max_chats,
        scan_turns=scan_turns,
        fetch_registry=_fetch_scheduled_registry,
        fetch_by_id=_fetch_scheduled_task_by_id,
        extract_bodies=_extract_rpc_bodies,
    )


_format_cleanup_markdown = format_cleanup_markdown


# Central contract/parser implementations are rebound at the compatibility
# boundary so existing tests and in-process imports retain their historical
# private names while both MCP adapters execute the same pure code.
_summarize_probe_response = summarize_registered_rpc_response  # type: ignore[assignment]
_extract_rpc_bodies = extract_registered_rpc_bodies  # type: ignore[assignment]
_parse_public_link_entry = parse_registered_public_link_entry
_parse_usage_entry = parse_registered_usage
_parse_library_capability = parse_registered_library_capability
_parse_native_notebook = parse_registered_native_notebook
_parse_notebook_category = parse_registered_notebook_category
_parse_conversation_metadata = parse_registered_conversation_metadata
_parse_remy_goal_entry = parse_registered_remy_goal
_parse_scheduled_action_create_body = parse_registered_scheduled_create
_scheduled_task_state = registered_scheduled_task_state
_parse_scheduled_action_task_entry = parse_registered_scheduled_task
_parse_tool_mode_entry = parse_registered_tool_mode
_native_notebooks_payload = registered_notebooks_payload
_conversation_history_payload = registered_conversation_history_payload
_notebook_chats_payload = registered_notebook_chats_payload
_move_chat_to_notebook_payload = registered_move_chat_payload
_scheduled_daily_payload = registered_scheduled_daily_payload
_tool_manifest_payload = registered_tool_manifest_payload
_format_tool_manifest_markdown = format_registered_tool_manifest
_web_capabilities_payload = registered_web_capabilities_payload
_format_web_capabilities_markdown = format_registered_web_capabilities
_iter_gem_values = registered_iter_gems
_find_gem_by_id = registered_find_gem_by_id
_gem_field = registered_gem_field

from .manage_account import (  # noqa: E402
    READ_ONLY_LOCAL as READ_ONLY_LOCAL,
    READ_ONLY_REMOTE as READ_ONLY_REMOTE,
    _register_account_inventory_tools,
    _register_account_probe_tools,
    _register_manifest_tools,
    sanitized_error_code as sanitized_error_code,
    sanitized_error_type as sanitized_error_type,
)
from .manage_gems import (  # noqa: E402
    APIError as APIError,
    GemMutationNotVerified as GemMutationNotVerified,
    _register_gem_tools,
    _register_model_tools,
    _register_tool_mode_tools,
    create_gem_service as create_gem_service,
    delete_gem_service as delete_gem_service,
    update_gem_service as update_gem_service,
)
from .manage_history import (  # noqa: E402
    CONVERSATION_HISTORY_FILTERS as CONVERSATION_HISTORY_FILTERS,
    READS_PRIVATE_REMOTE as READS_PRIVATE_REMOTE,
    _collect_notebook_chat_sources as _collect_notebook_chat_sources,
    _conversation_metadata_payload as _conversation_metadata_payload,
    _fetch_conversation_metadata_source as _fetch_conversation_metadata_source,
    _fetch_conversation_metadata_sources as _fetch_conversation_metadata_sources,
    _fetch_notebook_chats as _fetch_notebook_chats,
    _fetch_recent_conversation_metadata as _fetch_recent_conversation_metadata,
    _fetch_remy_goal_conversation_refs as _fetch_remy_goal_conversation_refs,
    _format_scan_history_markdown as _format_scan_history_markdown,
    _merge_conversation_source_items as _merge_conversation_source_items,
    _register_history_facade_tools,
    _register_history_read_tools,
    _register_history_scan_tools,
    _summarize_scan_sources as _summarize_scan_sources,
    delete_chat_result as delete_chat_result,
)
from .manage_notebooks import (  # noqa: E402
    MUTATES_REMOTE as MUTATES_REMOTE,
    NotebookChatReadError as NotebookChatReadError,
    _register_notebook_tools,
    move_chat_to_notebook_service as move_chat_to_notebook_service,
)
from .manage_schedules import (  # noqa: E402
    _register_scheduled_tools,
    create_daily_action_service as create_daily_action_service,
    delete_action_service as delete_action_service,
)


def register_history_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None, *, compact: bool = False) -> None:
    """注册历史相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_history_scan_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_read_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_facade_tools(
        mcp,
        enabled_tool_names,
        tool_functions,
        default_response_format="compact" if compact else "markdown",
        default_max_chars_per_turn=800 if compact else 4000,
    )


def register_account_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None) -> None:
    """注册账号相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_account_probe_tools(mcp, enabled_tool_names, tool_functions)
    _register_manifest_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_inventory_tools(mcp, enabled_tool_names, tool_functions)
    _register_tool_mode_tools(mcp, enabled_tool_names, tool_functions)
    _register_model_tools(mcp, enabled_tool_names, tool_functions)
    # The account facade delegates to these read-only handlers even when their
    # standalone tool groups are not exposed. Register implementation closures
    # without publishing any additional tools or mutation capabilities.
    _register_notebook_tools(mcp, set(), tool_functions)
    _register_scheduled_tools(mcp, set(), tool_functions)


def register_scheduled_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None) -> None:
    """注册定时任务工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_scheduled_tools(mcp, enabled_tool_names, tool_functions)


def register_notebook_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str] | None = None,
    *,
    default_source: NotebookSource = "gemini",
) -> None:
    """注册笔记本工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions, default_source=default_source)


def register_manage_tools(mcp: MCPServer, layers: list[str] | set[str] | tuple[str, ...] | None = None) -> None:
    enabled_tool_names = resolve_manage_tool_names(layers)
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]] = {}

    _register_cleanup_tools(mcp, enabled_tool_names)
    _register_history_scan_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_read_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_facade_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_probe_tools(mcp, enabled_tool_names, tool_functions)
    _register_manifest_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_inventory_tools(mcp, enabled_tool_names, tool_functions)
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions)
    _register_scheduled_tools(mcp, enabled_tool_names, tool_functions)
    _register_tool_mode_tools(mcp, enabled_tool_names, tool_functions)
    _register_model_tools(mcp, enabled_tool_names, tool_functions)
    _register_gem_tools(mcp, enabled_tool_names)


from ..adapters.mcp_results import attach_domain_result as attach_domain_result  # noqa: E402
from ..services.account import inspect_account_status_compat as inspect_account_status_compat  # noqa: F401, E402
from ..services.gems import read_custom_gems as read_custom_gems  # noqa: F401, E402
from ..services.notebooks import find_notebook as _find_notebook  # noqa: F401, E402
