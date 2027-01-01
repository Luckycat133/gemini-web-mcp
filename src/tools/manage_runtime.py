"""Runtime RPC helpers, account-read fencing decorator, and cleanup tool for src.tools.manage."""

from __future__ import annotations

from functools import wraps
import inspect
import json
import logging
from typing import Any, Callable, Literal, Optional, TypeVar, cast

from gemini_web_core.client_manager import ClientAuthenticationRequired, ClientRateLimited
from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,
    get_contract,
)

from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import DomainErrorCode, DomainResult
from .annotations import DESTRUCTIVE_REMOTE
from .manage_common import _m

# TypeVar for the @_tool decorator: preserves the wrapped function's declared
# signature so in-process callers retain the annotated return type.
_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)

ResponseFormat = Literal["markdown", "json"]
CleanupTarget = Literal["all", "chats", "scheduled"]


async def _ensure_manage_client(operation: str) -> Optional[list[TextContent]]:
    """Initialize the client for manage tools, turning auth/rate-limit bounds into structured errors."""
    try:
        await _m().initialize_client()
    except (ClientAuthenticationRequired, ClientRateLimited) as error:
        return exception_text(error, logger=logger, operation=operation)
    return None


def _json_response(payload: Any) -> list[TextContent]:
    """Serialize payload as a single JSON TextContent (for response_format='json')."""
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))]


def _get_probe(surface: str, name: str) -> dict[str, str]:
    for probe in _m().WEB_FEATURE_PROBES:
        if probe["surface"] == surface and probe["name"] == name:
            return cast(dict[str, str], probe)
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def _execute_observed_rpc(client: Any, probe: dict[str, str]) -> Any:
    return await client._batch_execute(
        [_RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )


async def _fetch_scheduled_registry(client: Any, max_chars: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    facade = _m()
    probe = facade._get_probe("scheduled", "scheduled_actions_registry")
    response = await facade._execute_observed_rpc(client, probe)
    bodies = facade._extract_rpc_bodies(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    entries = [facade._parse_scheduled_action_task_entry(item, max_chars) for item in raw_entries]
    diagnostic: dict[str, Any] = {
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
    client: Any,
    action_id: str,
    max_chars: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    facade = _m()
    contract = get_contract("scheduled.get")
    response = await client._batch_execute(
        [_RawRPCData(contract.rpc_id, contract.build_payload(action_id=action_id))],
        source_path=contract.source_path,
        close_on_error=False,
    )
    bodies = facade._extract_rpc_bodies(response.text, contract.rpc_id)
    body = bodies[0] if bodies else []
    raw_entry = _get_scheduled_task_entry_from_body(body)
    entry = facade._parse_scheduled_action_task_entry(raw_entry, max_chars) if raw_entry is not None else None
    matched_task = bool(entry and entry.get("id") == action_id)
    diagnostic: dict[str, Any] = {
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


_SCOPED_ACCOUNT_READ_TOOLS = {
    "gemini_history",
    "gemini_list_chats",
    "gemini_scan_chat_history_sources",
    "gemini_read_chat",
    "gemini_search_chats",
    "gemini_export_chat",
    "gemini_notebooks",
    "gemini_list_notebooks",
    "gemini_list_notebook_chats",
}


def _conditional_tool_decorator(mcp: MCPServer, enabled_tool_names: set[str]) -> Callable[..., Any]:
    """Register selected tools; fence history/Notebook reads to the starting account."""

    def _tool(tool_name: str, annotations: Any) -> Callable[[_F], _F]:
        def decorator(func: _F) -> _F:
            registered: Any = func
            if tool_name in _SCOPED_ACCOUNT_READ_TOOLS:

                @wraps(func)
                async def scoped(*args: Any, **kwargs: Any) -> Any:
                    facade = _m()
                    bound = inspect.signature(func).bind_partial(*args, **kwargs)
                    bound.apply_defaults()
                    inputs = bound.arguments
                    if tool_name == "gemini_notebooks" and inputs.get("source") == "notebooklm":
                        # Its service validates inputs before initialization and owns its account fence.
                        return await func(*args, **kwargs)
                    action = inputs.get("action")
                    if (
                        tool_name in {"gemini_read_chat", "gemini_export_chat"}
                        or (tool_name == "gemini_history" and action in {"read", "export"})
                    ) and not str(inputs.get("chat_id") or "").strip():
                        result: DomainResult[Any] = DomainResult.failure(
                            DomainErrorCode.INVALID_ARGUMENT,
                            "chat_id is required.",
                        )
                        text = "❌ 导出聊天需要提供 chat_id。" if tool_name == "gemini_export_chat" else "❌ 读取聊天需要提供 chat_id。"
                        return domain_text(result, text)
                    if (
                        tool_name == "gemini_search_chats"
                        or (tool_name == "gemini_history" and action == "search")
                    ) and not str(inputs.get("query") or "").strip():
                        result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query is required.")
                        return domain_text(result, "query is required.")
                    original = facade.current_account_key()
                    try:
                        await facade.initialize_client()
                    except ClientRateLimited as e:
                        return exception_text(e, logger=logger, operation=tool_name)
                    except PermissionError:
                        result = DomainResult.failure(
                            DomainErrorCode.AUTH_REQUIRED,
                            "Gemini authentication is required.",
                        )
                        return domain_text(result, "Gemini authentication is required.")
                    owner = facade.current_account_key()
                    if not owner or (original and owner != original):
                        result = DomainResult.failure(
                            DomainErrorCode.AUTH_REQUIRED,
                            "Gemini account changed or is unavailable.",
                        )
                        return domain_text(result, "Gemini account changed or is unavailable.")
                    try:
                        with facade.account_read_scope(owner):
                            output = await func(*args, **kwargs)
                            facade.check_account_read()
                            return output
                    except PermissionError:
                        result = DomainResult.failure(
                            DomainErrorCode.AUTH_REQUIRED,
                            "Gemini account changed or is unavailable.",
                        )
                        return domain_text(result, "Gemini account changed or is unavailable.")
                    except Exception:
                        if facade.current_account_key() != owner:
                            result = DomainResult.failure(
                                DomainErrorCode.AUTH_REQUIRED,
                                "Gemini account changed or is unavailable.",
                            )
                            return domain_text(result, "Gemini account changed or is unavailable.")
                        raise

                registered = scoped
            if tool_name in enabled_tool_names:
                mcp.tool(annotations=annotations)(registered)
            return cast(_F, registered)

        return decorator

    return _tool


def _register_cleanup_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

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
        facade = _m()
        if (init_err := await facade._ensure_manage_client("gemini_cleanup_test_artifacts")) is not None:
            return cast(list[TextContent], init_err)
        client = facade.get_gemini_client()
        payload = await facade._cleanup_test_artifacts_payload(
            client,
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )
        if response_format == "json":
            return cast(list[TextContent], facade._json_response(payload))
        return [TextContent(type="text", text=facade._format_cleanup_markdown(payload))]
