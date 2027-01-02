"""Split manage tools: manage_history.py."""

from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, TypeVar
import logging

from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.services.history import (
    delete_chat_result,
)
from .annotations import (
    DESTRUCTIVE_REMOTE,
    READS_PRIVATE_REMOTE,
)
from .manage_common import _ensure_client, _m
from .manage_extended import handle_remote_search_conversations
from .manage_history_read import (
    _fetch_recent_conversation_metadata as _fetch_recent_conversation_metadata,
    _register_history_read_tools as _register_history_read_tools,
    _register_history_scan_tools as _register_history_scan_tools,
)
from .manage_history_scan import (
    _collect_notebook_chat_sources as _collect_notebook_chat_sources,
    _conversation_metadata_payload as _conversation_metadata_payload,
    _fetch_conversation_metadata_source as _fetch_conversation_metadata_source,
    _fetch_conversation_metadata_sources as _fetch_conversation_metadata_sources,
    _fetch_notebook_chats as _fetch_notebook_chats,
    _fetch_remy_goal_conversation_refs as _fetch_remy_goal_conversation_refs,
    _format_scan_history_markdown as _format_scan_history_markdown,
    _merge_conversation_source_items as _merge_conversation_source_items,
    _summarize_scan_sources as _summarize_scan_sources,
)

# TypeVar for the @_tool decorator: preserves the wrapped function's declared
# signature so in-process callers retain the annotated return type.
_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)


ResponseFormat = Literal["markdown", "json"]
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
HistoryAction = Literal["list", "scan", "search", "remote_search", "read", "export"]
NotebookAction = Literal["list", "chats"]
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
CleanupTarget = Literal["all", "chats", "scheduled"]

HistoryResponseFormat = Literal["compact", "markdown", "json"]

CONVERSATION_HISTORY_FILTERS: tuple[dict[str, Any], ...] = (
    {
        "name": "ui_recent",
        "filter": [False, None, True],
        "description": "Main Gemini Web recent conversation history bucket.",
    },
    {
        "name": "ui_pinned",
        "filter": [True, None, True],
        "description": "Main Gemini Web pinned conversation history bucket.",
    },
    {
        "name": "recent_p3_true",
        "filter": [False, None, True, None, True],
        "description": "Recent bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "pinned_p3_true",
        "filter": [True, None, True, None, True],
        "description": "Pinned bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "recent_p3_false",
        "filter": [False, None, True, None, False],
        "description": "Recent bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "pinned_p3_false",
        "filter": [True, None, True, None, False],
        "description": "Pinned bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "recent_field3_false_p3_true",
        "filter": [False, None, False, None, True],
        "description": "Recent bucket with the frontend field-3 boolean disabled and P3 set true.",
    },
)



def _register_history_facade_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
    *,
    default_response_format: HistoryResponseFormat = "markdown",
    default_max_chars_per_turn: int = 4000,
) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_history", READS_PRIVATE_REMOTE)
    async def gemini_history(
        action: HistoryAction = "list",
        chat_id: str = "",
        query: str = "",
        limit: int = 10,
        offset: int = 0,
        page_token: str = "",
        scan_turns: bool = False,
        turns_per_chat: int = 20,
        max_chars_per_turn: int = default_max_chars_per_turn,
        max_items_per_source: int = 5000,
        page_size: int = 100,
        max_pages_per_source: int = 50,
        include_notebook_chats: bool = True,
        include_remy_goals: bool = True,
        include_metadata: bool = True,
        response_format: HistoryResponseFormat = default_response_format,
    ) -> list[TextContent]:
        """
        Read, scan, search, or export Gemini Web chat history through action=list/scan/search/remote_search/read/export.

        This read-only entrypoint never deletes or moves chats. Use it for narrow history agents.
        compact preserves identities and pagination with concise JSON; read full text only when requested.
        """
        from ..adapters.history import compact_history_content

        transport_format = "json" if response_format == "compact" else response_format

        def present(content: list[TextContent]) -> list[TextContent]:
            return compact_history_content(action, content) if response_format == "compact" else content

        if action == "remote_search":
            return present(
                await handle_remote_search_conversations(
                    query=query,
                    limit=limit,
                    page_token=page_token,
                    response_format=transport_format,
                )
            )

        if action == "list":
            return present(
                await tool_functions["gemini_list_chats"](limit=limit, offset=offset, response_format=transport_format)
            )
        if action == "scan":
            return present(
                await tool_functions["gemini_scan_chat_history_sources"](
                    limit=limit,
                    offset=offset,
                    max_items_per_source=max_items_per_source,
                    page_size=page_size,
                    max_pages_per_source=max_pages_per_source,
                    include_notebook_chats=include_notebook_chats,
                    include_remy_goals=include_remy_goals,
                    response_format=transport_format,
                )
            )
        if action == "search":
            return present(
                await tool_functions["gemini_search_chats"](
                    query=query,
                    limit=limit,
                    offset=offset,
                    scan_turns=scan_turns,
                    turns_per_chat=turns_per_chat,
                    max_chars_per_turn=max_chars_per_turn,
                    response_format=transport_format,
                )
            )
        if action == "read":
            return present(
                await tool_functions["gemini_read_chat"](
                    chat_id=chat_id,
                    limit=limit,
                    response_format=transport_format,
                    max_chars_per_turn=max_chars_per_turn,
                )
            )
        if action == "export":
            return present(
                await tool_functions["gemini_export_chat"](
                    chat_id=chat_id,
                    response_format=transport_format,
                    limit=limit,
                    max_chars_per_turn=max_chars_per_turn,
                    include_metadata=include_metadata,
                )
            )
        return [TextContent(type="text", text=f"❌ 不支持的 history action: {action}")]

    @_tool("gemini_delete_chat", DESTRUCTIVE_REMOTE)
    async def gemini_delete_chat(chat_id: str) -> list[TextContent]:
        """删除指定 Gemini 历史对话。该操作会修改远端聊天记录。"""
        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _ensure_client("gemini_delete_chat")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(
                DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                "Gemini account changed or is unavailable.",
            )
        owner = current_owner

        try:
            result = await delete_chat_result(client, chat_id, expected_account=owner, reconcile_owned_cleanup=True)
            if not result.ok:
                if result.error_code == "AUTH_REQUIRED":
                    return domain_text(result, "Gemini account changed or is unavailable.")
                if result.error_code == "INVALID_ARGUMENT":
                    return domain_text(result, "❌ 删除聊天需要提供 chat_id。")
                if result.error_code == "CAPABILITY_UNAVAILABLE":
                    return domain_text(result, "❌ 当前 gemini-webapi 不支持 delete_chat。")
                assert result.data is not None
                status = result.data["verification"]["status"]
                if status == "still_present":
                    text = f"删除未验证：聊天 {result.data['chat_id']} 仍可读取。"
                else:
                    text = f"已请求删除聊天 {result.data['chat_id']}，但回读验证失败。"
                return domain_text(result, text, use_result_data=True)
            assert result.data is not None
            if result.data["deleted"] is True:
                text = f"已删除并回读确认聊天不存在: {result.data['chat_id']}"
            else:
                text = f"已请求删除聊天 {result.data['chat_id']}；当前客户端无法独立回读验证。"
            return domain_text(result, text, use_result_data=True)
        except Exception as e:
            if _m().current_account_key() != owner:
                return domain_text(
                    DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                    "Gemini account changed or is unavailable.",
                )
            return exception_text(
                e,
                logger=logger,
                operation="gemini_delete_chat",
                prefix="❌ 删除失败",
                preserve_message=True,
            )

