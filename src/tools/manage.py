"""
会话和 Gem 管理 MCP 工具
"""

import json
import inspect
from functools import wraps
from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, Optional, TypeVar, cast
import logging

from gemini_web_core.client_manager import ClientAuthenticationRequired, ClientRateLimited
from gemini_web_core.client_wrapper import (
    get_gemini_client,
    initialize_client,
)
from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,
    get_contract,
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
    scheduled_task_state as registered_scheduled_task_state,
    parse_tool_mode_entry as parse_registered_tool_mode,
    parse_usage_entry as parse_registered_usage,
    summarize_rpc_response as summarize_registered_rpc_response,
)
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
from gemini_web_core.services.history import (
    account_read_scope, check_account_read,
    conversation_history_payload as registered_conversation_history_payload,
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
from .annotations import (
    DESTRUCTIVE_REMOTE,
)
from .manifest_data import WEB_FEATURE_PROBES

# TypeVar for the @_tool decorator: preserves the wrapped function's declared
# signature so in-process callers retain the annotated return type.
_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)


async def _ensure_manage_client(operation: str) -> Optional[list[TextContent]]:
    """Initialize the client for manage tools, turning auth/rate-limit bounds into structured errors."""
    try:
        await initialize_client()
    except (ClientAuthenticationRequired, ClientRateLimited) as error:
        return exception_text(error, logger=logger, operation=operation)
    return None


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
HistoryAction = Literal["list", "scan", "search", "read", "export"]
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

def _json_response(payload: Any) -> list[TextContent]:
    """Serialize payload as a single JSON TextContent (for response_format='json')."""
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))]

def _get_probe(surface: str, name: str) -> dict[str, str]:
    for probe in WEB_FEATURE_PROBES:
        if probe["surface"] == surface and probe["name"] == name:
            return probe
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def _execute_observed_rpc(client, probe: dict[str, str]):
    return await client._batch_execute(
        [_RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )





async def _fetch_scheduled_registry(client, max_chars: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    probe = _get_probe("scheduled", "scheduled_actions_registry")
    response = await _execute_observed_rpc(client, probe)
    bodies = extract_registered_rpc_bodies(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    entries = [parse_registered_scheduled_task(item, max_chars) for item in raw_entries]
    diagnostic = {
        "source_rpc": probe["rpcid"],
        "observed": probe["observed"],
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_entry_count": len(raw_entries),
        "client_language": getattr(client, "language", None),
        "client_build_label": getattr(client, "build_label", None),
        "has_session_id": bool(getattr(client, "session_id", None)),
        "account_status": str(getattr(client, "account_status", "")),
    }
    if not entries:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session returned an empty scheduled-actions registry. "
            "If the Gemini Web UI shows scheduled actions, refresh cookies from the same signed-in "
            "Chrome profile or check Google multi-account context."
        )
    return entries, diagnostic


def _get_scheduled_task_entry_from_body(body: Any) -> Any:
    if not isinstance(body, list) or not body:
        return None
    first = body[0]
    if isinstance(first, list) and first and isinstance(first[0], str):
        return first
    if isinstance(first, str):
        return body
    return None


async def _fetch_scheduled_task_by_id(
    client,
    action_id: str,
    max_chars: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    contract = get_contract("scheduled.get")
    response = await client._batch_execute(
        [_RawRPCData(contract.rpc_id, contract.build_payload(action_id=action_id))],
        source_path=contract.source_path,
        close_on_error=False,
    )
    bodies = extract_registered_rpc_bodies(response.text, contract.rpc_id)
    body = bodies[0] if bodies else []
    raw_entry = _get_scheduled_task_entry_from_body(body)
    entry = parse_registered_scheduled_task(raw_entry, max_chars) if raw_entry is not None else None
    matched_task = bool(entry and entry.get("id") == action_id)
    diagnostic = {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_body_type": type(body).__name__,
        "raw_top_level_count": len(body) if isinstance(body, list) else None,
        "matched_task": matched_task,
        "client_language": getattr(client, "language", None),
        "client_build_label": getattr(client, "build_label", None),
        "has_session_id": bool(getattr(client, "session_id", None)),
        "account_status": str(getattr(client, "account_status", "")),
    }
    if entry and not matched_task:
        diagnostic["returned_id"] = entry.get("id", "")
    if not matched_task:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session did not return this scheduled action by id. "
            "Check that the id belongs to the same Gemini account/profile context."
        )
    return (entry if matched_task else None), diagnostic





async def _fetch_native_notebooks(client, locale: str = "zh-CN") -> tuple[list[dict[str, Any]], dict[str, Any]]:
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



_SCOPED_ACCOUNT_READ_TOOLS = {
    "gemini_history", "gemini_list_chats", "gemini_scan_chat_history_sources",
    "gemini_read_chat", "gemini_search_chats", "gemini_export_chat",
    "gemini_notebooks", "gemini_list_notebooks", "gemini_list_notebook_chats",
}

def _conditional_tool_decorator(mcp: MCPServer, enabled_tool_names: set[str]):
    """Register selected tools; fence history/Notebook reads to the starting account."""
    def _tool(tool_name: str, annotations) -> Callable[[_F], _F]:
        def decorator(func: _F) -> _F:
            registered: Any = func
            if tool_name in _SCOPED_ACCOUNT_READ_TOOLS:
                @wraps(func)
                async def scoped(*args: Any, **kwargs: Any) -> Any:
                    bound = inspect.signature(func).bind_partial(*args, **kwargs)
                    bound.apply_defaults()
                    inputs = bound.arguments
                    if tool_name == "gemini_notebooks" and inputs.get("source") == "notebooklm":
                        # Its service validates inputs before initialization and owns its account fence.
                        return await func(*args, **kwargs)
                    action = inputs.get("action")
                    if ((tool_name in {"gemini_read_chat", "gemini_export_chat"} or
                         (tool_name == "gemini_history" and action in {"read", "export"}))
                            and not str(inputs.get("chat_id") or "").strip()):
                        result: DomainResult[Any] = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "chat_id is required.")
                        text = "❌ 导出聊天需要提供 chat_id。" if tool_name == "gemini_export_chat" else "❌ 读取聊天需要提供 chat_id。"
                        return domain_text(result, text)
                    if ((tool_name == "gemini_search_chats" or
                         (tool_name == "gemini_history" and action == "search"))
                            and not str(inputs.get("query") or "").strip()):
                        result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query is required.")
                        return domain_text(result, "query is required.")
                    original = current_account_key()
                    try:
                        await initialize_client()
                    except ClientRateLimited as e:
                        return exception_text(e, logger=logger, operation=tool_name)
                    except PermissionError:
                        result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini authentication is required.")
                        return domain_text(result, "Gemini authentication is required.")
                    owner = current_account_key()
                    if not owner or (original and owner != original):
                        result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
                        return domain_text(result, "Gemini account changed or is unavailable.")
                    try:
                        with account_read_scope(owner):
                            output = await func(*args, **kwargs)
                            check_account_read()
                            return output
                    except PermissionError:
                        result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
                        return domain_text(result, "Gemini account changed or is unavailable.")
                    except Exception:
                        if current_account_key() != owner:
                            result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
                            return domain_text(result, "Gemini account changed or is unavailable.")
                        raise
                registered = scoped
            if tool_name in enabled_tool_names:
                mcp.tool(annotations=annotations)(registered)
            return cast(_F, registered)
        return decorator
    return _tool

def _register_cleanup_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_cleanup_test_artifacts", DESTRUCTIVE_REMOTE)
    async def gemini_cleanup_test_artifacts(
        markers: str = "codex-,Cleanup Verification Marker",
        target: CleanupTarget = "all",
        dry_run: bool = True,
        max_chats: int = 25,
        scan_turns: bool = False,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        查找并可选删除测试产物。

        默认 dry_run=true；只有显式 dry_run=false 才删除命中 marker 的聊天或定时任务。
        scan_turns=true 会读取最近聊天正文，仅在需要清理正文 marker 时使用。
        """
        if (init_err := await _ensure_manage_client("gemini_cleanup_test_artifacts")) is not None:
            return init_err
        client = get_gemini_client()
        payload = await _cleanup_test_artifacts_payload(
            client,
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )
        if response_format == "json":
            return _json_response(payload)
        return [TextContent(type="text", text=_format_cleanup_markdown(payload))]

from .manage_history import (  # noqa: E402
    _register_history_facade_tools,
    _register_history_read_tools,
    _register_history_scan_tools,
)
from .manage_notebooks import _register_notebook_tools  # noqa: E402
from .manage_schedules import _register_scheduled_tools  # noqa: E402
from .manage_account import (  # noqa: E402
    _register_account_inventory_tools,
    _register_account_probe_tools,
    _register_manifest_tools,
)
from .manage_gems import (  # noqa: E402
    _register_gem_tools,
    _register_model_tools,
    _register_tool_mode_tools,
)

def register_history_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None, *, compact: bool = False) -> None:
    """注册历史相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_history_scan_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_read_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_facade_tools(mcp, enabled_tool_names, tool_functions,
                                   default_response_format="compact" if compact else "markdown",
                                   default_max_chars_per_turn=800 if compact else 4000)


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


def register_notebook_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None,
                            *, default_source: NotebookSource = "gemini") -> None:
    """注册笔记本工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions, default_source=default_source)


def register_manage_tools(mcp: MCPServer, layers: list[str] | set[str] | tuple[str, ...] | None = None):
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
    _summarize_scan_sources as _summarize_scan_sources,
    attach_domain_result as attach_domain_result,
    bind_account_read_client as bind_account_read_client,
    chat_to_dict as chat_to_dict,
    clamp_int as clamp_int,
    delete_chat_result as delete_chat_result,
    export_chat_result as export_chat_result,
    fetch_notebook_chats_service as fetch_notebook_chats_service,
    format_chat_export_markdown as format_chat_export_markdown,
    list_chats_result as list_chats_result,
    paginate_items as paginate_items,
    read_chat_result as read_chat_result,
    search_chats_result as search_chats_result,
)

from .manage_account import (  # noqa: E402
    READ_ONLY_LOCAL as READ_ONLY_LOCAL,
    READ_ONLY_REMOTE as READ_ONLY_REMOTE,
    sanitized_error_code as sanitized_error_code,
    sanitized_error_type as sanitized_error_type,
)

from .manage_gems import (  # noqa: E402
    APIError as APIError,
    GemMutationNotVerified as GemMutationNotVerified,
    create_gem_service as create_gem_service,
    delete_gem_service as delete_gem_service,
    update_gem_service as update_gem_service,
)

from .manage_notebooks import (  # noqa: E402
    MUTATES_REMOTE as MUTATES_REMOTE,
    NotebookChatReadError as NotebookChatReadError,
    move_chat_to_notebook_service as move_chat_to_notebook_service,
)

from .manage_schedules import (  # noqa: E402
    create_daily_action_service as create_daily_action_service,
    delete_action_service as delete_action_service,
)

from ..services.account import (inspect_account_status_compat as inspect_account_status_compat)  # noqa: F401, E402
from ..services.gems import (read_custom_gems as read_custom_gems)  # noqa: F401, E402
from ..services.notebooks import (find_notebook as _find_notebook)  # noqa: F401, E402
