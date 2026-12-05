"""会话、笔记本、定时任务、账号和 Gem 管理 MCP 工具门面。"""

from __future__ import annotations

from ..adapters.mcp_sdk import MCPServer
from ..client_wrapper import (
    get_gemini_client as get_gemini_client,
    initialize_client as initialize_client,
)
from ..infrastructure.account_identity import current_account_key as current_account_key
from ..infrastructure.rpc_parsers import (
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
from ..services.gems import (
    _find_gem_by_id as _find_gem_by_id,
    _gem_field as _gem_field,
    iter_gem_values as _iter_gem_values,
    read_custom_gems as read_custom_gems,
)
from ..services.history import (
    conversation_history_payload as _conversation_history_payload,
)
from ..services.manifest import (
    format_tool_manifest_markdown as _format_tool_manifest_markdown,
    format_web_capabilities_markdown as _format_web_capabilities_markdown,
    resolve_manage_tool_names,
    tool_manifest_payload as _tool_manifest_payload,
    web_capabilities_payload as _web_capabilities_payload,
)
from ..services.notebooks import (
    find_notebook as _find_notebook,
    move_chat_to_notebook_payload as _move_chat_to_notebook_payload,
    native_notebooks_payload as _native_notebooks_payload,
    notebook_chats_payload as _notebook_chats_payload,
)
from ..services.scheduled import (
    scheduled_daily_payload as _scheduled_daily_payload,
)
from .manage_account import (
    _register_account_inventory_tools,
    _register_account_probe_tools,
    _register_gem_tools as _register_gem_tools,
    _register_manifest_tools,
    _register_model_tools,
    _register_tool_mode_tools,
)
from .manage_cleanup import (
    _cleanup_test_artifacts_payload as _cleanup_test_artifacts_payload,
    _format_cleanup_markdown as _format_cleanup_markdown,
    _marker_hits as _marker_hits,
    _register_cleanup_tools,
    _split_cleanup_markers as _split_cleanup_markers,
)
from .manage_conversations import (
    _collect_notebook_chat_sources as _collect_notebook_chat_sources,
    _conversation_metadata_payload as _conversation_metadata_payload,
    _crawl_paginated_rpc_source as _crawl_paginated_rpc_source,
    _fetch_conversation_metadata_source as _fetch_conversation_metadata_source,
    _fetch_conversation_metadata_sources as _fetch_conversation_metadata_sources,
    _fetch_recent_conversation_metadata as _fetch_recent_conversation_metadata,
    _fetch_remy_goal_conversation_refs as _fetch_remy_goal_conversation_refs,
    _merge_conversation_source_items as _merge_conversation_source_items,
    _register_history_facade_tools,
    _register_history_read_tools,
    _register_history_scan_tools,
)
from .manage_notebooks import (
    _fetch_native_notebooks as _fetch_native_notebooks,
    _fetch_notebook_chats as _fetch_notebook_chats,
    _register_notebook_tools,
)
from .manage_schedules import (
    _fetch_scheduled_registry as _fetch_scheduled_registry,
    _fetch_scheduled_task_by_id as _fetch_scheduled_task_by_id,
    _get_scheduled_task_entry_from_body as _get_scheduled_task_entry_from_body,
    _register_scheduled_tools,
)
from .manage_types import (
    CONVERSATION_HISTORY_FILTERS as CONVERSATION_HISTORY_FILTERS,
    AccountInventorySurface as AccountInventorySurface,
    CleanupTarget as CleanupTarget,
    DoctorStatus as DoctorStatus,
    FeatureSurface as FeatureSurface,
    HistoryAction as HistoryAction,
    HistoryResponseFormat as HistoryResponseFormat,
    ManifestScope as ManifestScope,
    NotebookAction as NotebookAction,
    NotebookSource as NotebookSource,
    ResponseFormat as ResponseFormat,
    ScheduledScope as ScheduledScope,
    ToolFunctionsMap,
    UsageScope as UsageScope,
    _auth_failure_response as _auth_failure_response,
    _client_rpc_context_diagnostic as _client_rpc_context_diagnostic,
    _conditional_tool_decorator as _conditional_tool_decorator,
    _ensure_manage_client as _ensure_manage_client,
    _execute_observed_rpc as _execute_observed_rpc,
    _get_probe as _get_probe,
    _invalid_arg_response as _invalid_arg_response,
    _json_or_markdown as _json_or_markdown,
    _json_response as _json_response,
    _logged_manage_error as _logged_manage_error,
    _prepare_fenced_manage_client as _prepare_fenced_manage_client,
    _prepare_manage_client as _prepare_manage_client,
    _text_response as _text_response,
)
from .manifest_data import WEB_FEATURE_PROBES as WEB_FEATURE_PROBES

# Compatibility parser/probe bindings retained on src.tools.manage for tests and callers.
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


def register_history_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None, *, compact: bool = False) -> None:
    """注册历史相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: ToolFunctionsMap = {}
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
    tool_functions: ToolFunctionsMap = {}
    _register_account_probe_tools(mcp, enabled_tool_names, tool_functions)
    _register_manifest_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_inventory_tools(mcp, enabled_tool_names, tool_functions)
    _register_tool_mode_tools(mcp, enabled_tool_names, tool_functions)
    _register_model_tools(mcp, enabled_tool_names, tool_functions)
    _register_notebook_tools(mcp, set(), tool_functions)
    _register_scheduled_tools(mcp, set(), tool_functions)


def register_scheduled_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None) -> None:
    """注册定时任务工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: ToolFunctionsMap = {}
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
    tool_functions: ToolFunctionsMap = {}
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions, default_source=default_source)


def register_manage_tools(mcp: MCPServer, layers: list[str] | set[str] | tuple[str, ...] | None = None) -> None:
    enabled_tool_names = resolve_manage_tool_names(layers)
    tool_functions: ToolFunctionsMap = {}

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

__all__ = [
    "AccountInventorySurface",
    "CONVERSATION_HISTORY_FILTERS",
    "CleanupTarget",
    "DoctorStatus",
    "FeatureSurface",
    "HistoryAction",
    "HistoryResponseFormat",
    "ManifestScope",
    "NotebookAction",
    "NotebookSource",
    "ResponseFormat",
    "ScheduledScope",
    "UsageScope",
    "WEB_FEATURE_PROBES",
    "_auth_failure_response",
    "_cleanup_test_artifacts_payload",
    "_client_rpc_context_diagnostic",
    "_collect_notebook_chat_sources",
    "_conditional_tool_decorator",
    "_conversation_history_payload",
    "_conversation_metadata_payload",
    "_crawl_paginated_rpc_source",
    "_ensure_manage_client",
    "_execute_observed_rpc",
    "_extract_rpc_bodies",
    "_fetch_conversation_metadata_source",
    "_fetch_conversation_metadata_sources",
    "_fetch_native_notebooks",
    "_fetch_notebook_chats",
    "_fetch_recent_conversation_metadata",
    "_fetch_remy_goal_conversation_refs",
    "_fetch_scheduled_registry",
    "_fetch_scheduled_task_by_id",
    "_find_gem_by_id",
    "_find_notebook",
    "_format_cleanup_markdown",
    "_format_tool_manifest_markdown",
    "_format_web_capabilities_markdown",
    "_gem_field",
    "_get_probe",
    "_get_scheduled_task_entry_from_body",
    "_invalid_arg_response",
    "_iter_gem_values",
    "_json_or_markdown",
    "_json_response",
    "_logged_manage_error",
    "_marker_hits",
    "_merge_conversation_source_items",
    "_move_chat_to_notebook_payload",
    "_native_notebooks_payload",
    "_notebook_chats_payload",
    "_parse_conversation_metadata",
    "_parse_library_capability",
    "_parse_native_notebook",
    "_parse_notebook_category",
    "_parse_public_link_entry",
    "_parse_remy_goal_entry",
    "_parse_scheduled_action_create_body",
    "_parse_scheduled_action_task_entry",
    "_parse_tool_mode_entry",
    "_parse_usage_entry",
    "_prepare_fenced_manage_client",
    "_prepare_manage_client",
    "_register_gem_tools",
    "_scheduled_daily_payload",
    "_scheduled_task_state",
    "_split_cleanup_markers",
    "_summarize_probe_response",
    "_text_response",
    "_tool_manifest_payload",
    "_web_capabilities_payload",
    "current_account_key",
    "get_gemini_client",
    "initialize_client",
    "read_custom_gems",
    "register_account_tools",
    "register_history_tools",
    "register_manage_tools",
    "register_notebook_tools",
    "register_scheduled_tools",
]
