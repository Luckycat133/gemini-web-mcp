"""History read helpers and registration for manage_history."""

from __future__ import annotations  # noqa: E402

import logging  # noqa: E402
from collections.abc import Callable, Coroutine  # noqa: E402
from typing import Any, Literal  # noqa: E402

from gemini_web_core.infrastructure.rpc_contracts import (  # noqa: E402
    get_contract,
)
from gemini_web_core.services.history import (  # noqa: E402
    bind_account_read_client,
    chat_to_dict,
    clamp_int,
    export_chat_result,
    format_chat_export_markdown,
    list_chats_result,
    paginate_items,
    read_chat_result,
    search_chats_result,
)
from ..adapters import MCPServer, TextContent, attach_domain_result, domain_text, exception_text  # noqa: E402
ResponseFormat = Literal["markdown", "json"]
from .annotations import (  # noqa: E402
    READS_PRIVATE_REMOTE,
)
from .manage_common import _ensure_client, _json_reply, _m  # noqa: E402
from .manage_history_scan import (  # noqa: E402
    _collect_notebook_chat_sources,
    _format_scan_history_markdown,
    _merge_conversation_source_items,
    _summarize_scan_sources,
    CONVERSATION_HISTORY_FILTERS,
)

logger = logging.getLogger(__name__)

async def _fetch_recent_conversation_metadata(
    client,
    target_count: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = get_contract("history.page")
    safe_target = clamp_int(target_count, default=50, minimum=1, maximum=5000)
    source_filters = tuple(source for source in CONVERSATION_HISTORY_FILTERS if source["name"] in {"ui_pinned", "ui_recent"})
    sources = await _m()._fetch_conversation_metadata_sources(
        client,
        source_filters,
        max_items_per_source=safe_target,
        page_size=min(max(safe_target, 10), 100),
        max_pages_per_source=100,
    )
    combined, _sources_by_id = _merge_conversation_source_items(sources)
    pinned_diag: dict[str, Any] = next((source["diagnostic"] for source in sources if source["name"] == "ui_pinned"), {})
    recent_diag: dict[str, Any] = next((source["diagnostic"] for source in sources if source["name"] == "ui_recent"), {})
    return combined, {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        "target_count_per_bucket": safe_target,
        "pinned": pinned_diag,
        "recent": recent_diag,
        "has_remote_more": bool(
            pinned_diag.get("next_page_token_present") or recent_diag.get("next_page_token_present")
        ),
    }

def _register_history_scan_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_chats", READS_PRIVATE_REMOTE)
    async def gemini_list_chats(
        limit: int = 10,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini 历史对话记录元数据，支持分页。"""
        if (init_err := await _ensure_client("gemini_list_chats")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())

        try:
            if hasattr(client, "_batch_execute"):
                target_count = clamp_int(limit, default=10, minimum=1, maximum=50) + clamp_int(
                    offset, default=0, minimum=0, maximum=5000
                )
                items, diagnostic = await _m()._fetch_recent_conversation_metadata(client, target_count)
            else:
                chats = client.list_chats() or []
                items = list(chats)
                diagnostic = {"source": "client_cache", "fetched_count": len(items), "has_remote_more": False}
            result = list_chats_result(items, limit, offset, diagnostic=diagnostic, max_limit=50)
            assert result.data is not None
            payload = result.data
            page = payload["items"]
            if not page:
                return domain_text(result, "暂无历史对话。", use_result_data=True)

            if response_format == "json":
                return attach_domain_result(_json_reply(payload), result, use_result_data=True)

            chat_list = [
                "## 📜 历史对话",
                f"共 {payload['total_count']} 条；当前 {payload['offset']}..{payload['offset'] + payload['count'] - 1}",
            ]
            for i, chat in enumerate(page, payload["offset"] + 1):
                pin = " 📌" if chat["is_pinned"] else ""
                time_text = f" · {chat['time']}" if chat["time"] else ""
                chat_list.append(f"{i}. {chat['title']}{pin} (ID: {chat['id']}){time_text}")
            if payload["has_more"]:
                chat_list.append(f"\n下一页: offset={payload['next_offset']}")
            return domain_text(result, "\n".join(chat_list), use_result_data=True)

        except Exception as e:
            return exception_text(
                e,
                logger=logger,
                operation="gemini_list_chats",
                prefix="❌ 获取失败",
                preserve_message=True,
            )

    @_tool("gemini_scan_chat_history_sources", READS_PRIVATE_REMOTE)
    async def gemini_scan_chat_history_sources(
        limit: int = 50,
        offset: int = 0,
        max_items_per_source: int = 5000,
        page_size: int = 100,
        max_pages_per_source: int = 50,
        include_notebook_chats: bool = True,
        include_remy_goals: bool = True,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        深度枚举 Gemini Web 历史对话元数据来源。

        只读：合并前端已观测的 ListConversations 过滤器、原生 notebook 对话列表，
        以及 Remy goals 中携带的 conversationId 引用。不读取 turn 正文，不删除或移动聊天。
        """
        if (init_err := await _ensure_client("gemini_scan_chat_history_sources")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持 Gemini Web RPC 深度扫描。")]

        try:
            safe_max_items = clamp_int(max_items_per_source, default=5000, minimum=1, maximum=10000)
            safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
            safe_max_pages = clamp_int(max_pages_per_source, default=50, minimum=1, maximum=200)
            source_blocks = await _m()._fetch_conversation_metadata_sources(
                client,
                CONVERSATION_HISTORY_FILTERS,
                max_items_per_source=safe_max_items,
                page_size=safe_page_size,
                max_pages_per_source=safe_max_pages,
            )

            notebook_summary: list[dict[str, Any]] = []
            notebook_diagnostic: dict[str, Any] | None = None
            if include_notebook_chats:
                notebook_summary, notebook_diagnostic, notebook_blocks = await _collect_notebook_chat_sources(
                    client,
                    safe_max_items,
                )
                source_blocks.extend(notebook_blocks)

            if include_remy_goals:
                source_blocks.append(
                    await _m()._fetch_remy_goal_conversation_refs(
                        client,
                        max_items=safe_max_items,
                        page_size=safe_page_size,
                        max_pages=safe_max_pages,
                    )
                )

            merged_items, _sources_by_id = _merge_conversation_source_items(source_blocks)
            page, page_info = paginate_items(merged_items, limit, offset, max_limit=500)
            source_diagnostics, coverage_warnings = _summarize_scan_sources(source_blocks)

            payload = {
                "ok": True,
                **page_info,
                "items": page,
                "source_rpc": get_contract("history.page").rpc_id,
                "observed": "2026-07-04 Pro UI / deep conversation history metadata scan",
                "scan_parameters": {
                    "max_items_per_source": safe_max_items,
                    "page_size": safe_page_size,
                    "max_pages_per_source": safe_max_pages,
                    "include_notebook_chats": include_notebook_chats,
                    "include_remy_goals": include_remy_goals,
                },
                "source_counts": {str(block.get("name")): len(block.get("items", [])) for block in source_blocks},
                "source_diagnostics": source_diagnostics,
                "notebooks": {
                    "included": include_notebook_chats,
                    "diagnostic": notebook_diagnostic,
                    "items": notebook_summary,
                },
                "coverage_warnings": coverage_warnings,
                "note": "This is metadata-only and does not read chat turns. Use read/export tools only for selected chat IDs.",
            }
            if response_format == "json":
                return _json_reply(payload)

            return [TextContent(type="text", text=_format_scan_history_markdown(payload, page))]
        except Exception as e:
            logger.error(f"深度扫描聊天历史失败: {e}")
            return [TextContent(type="text", text=f"❌ 深度扫描失败: {str(e)}")]
    tool_functions.update(
        gemini_list_chats=gemini_list_chats,
        gemini_scan_chat_history_sources=gemini_scan_chat_history_sources,
    )

def _register_history_read_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_read_chat", READS_PRIVATE_REMOTE)
    async def gemini_read_chat(
        chat_id: str,
        limit: int = 20,
        response_format: ResponseFormat = "markdown",
        max_chars_per_turn: int = 4000,
    ) -> list[TextContent]:
        """读取指定 Gemini 历史对话内容。会返回私人聊天文本，请只在用户需要时调用。"""
        if (init_err := await _ensure_client("gemini_read_chat")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())

        try:
            safe_chars = min(max(max_chars_per_turn, 200), 20000)
            result = await read_chat_result(client, chat_id, limit, safe_chars, max_limit=100)
            if not result.ok:
                if result.error_code == "INVALID_ARGUMENT":
                    return domain_text(result, "❌ 读取聊天需要提供 chat_id。")
                return domain_text(result, "❌ 当前 gemini-webapi 不支持 read_chat。")
            assert result.data is not None
            payload = result.data
            if not result.meta.details.get("found"):
                return domain_text(result, f"未找到聊天: {chat_id}", use_result_data=True)

            if response_format == "json":
                return attach_domain_result(_json_reply(payload), result, use_result_data=True)

            lines = [f"## 💬 聊天记录: {payload['chat_id']}", f"返回 {payload['count']} 条 turn"]
            for idx, turn in enumerate(payload["turns"], 1):
                lines.extend(["", f"### {idx}. {turn['role']}", turn["text"]])
            return domain_text(result, "\n".join(lines), use_result_data=True)
        except Exception as e:
            return exception_text(
                e,
                logger=logger,
                operation="gemini_read_chat",
                prefix="❌ 读取失败",
                preserve_message=True,
            )

    @_tool("gemini_search_chats", READS_PRIVATE_REMOTE)
    async def gemini_search_chats(
        query: str,
        limit: int = 10,
        offset: int = 0,
        scan_turns: bool = False,
        turns_per_chat: int = 20,
        max_chars_per_turn: int = 1000,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        搜索 Gemini Web 历史对话。

        默认只搜索标题/ID；只有 scan_turns=true 时才读取聊天正文进行内容匹配。
        """
        if (init_err := await _ensure_client("gemini_search_chats")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())

        needle = (query or "").strip()
        if not needle or (scan_turns and not hasattr(client, "read_chat")):
            result = await search_chats_result(
                client,
                [],
                needle,
                limit,
                offset,
                scan_turns=scan_turns,
                turns_per_chat=turns_per_chat,
                max_chars_per_turn=max_chars_per_turn,
            )
            fallback = (
                "❌ 搜索聊天需要提供 query。"
                if not needle
                else "❌ 当前 gemini-webapi 不支持正文搜索需要的 read_chat。"
            )
            return domain_text(result, fallback)

        try:
            safe_limit = clamp_int(limit, default=10, minimum=1, maximum=50)
            safe_offset = clamp_int(offset, default=0, minimum=0, maximum=5000)
            if hasattr(client, "_batch_execute"):
                chats, diagnostic = await _m()._fetch_recent_conversation_metadata(client, safe_limit + safe_offset)
            else:
                chats = [chat_to_dict(chat) for chat in client.list_chats() or []]
                diagnostic = {"source": "client_cache", "fetched_count": len(chats), "has_remote_more": False}
            safe_turn_limit = clamp_int(turns_per_chat, default=20, minimum=1, maximum=50)
            safe_chars = clamp_int(max_chars_per_turn, default=1000, minimum=100, maximum=4000)
            result = await search_chats_result(
                client,
                chats,
                needle,
                safe_limit,
                safe_offset,
                scan_turns=scan_turns,
                turns_per_chat=safe_turn_limit,
                max_chars_per_turn=safe_chars,
                diagnostic=diagnostic,
                max_limit=50,
            )
            assert result.data is not None
            payload = result.data
            matches = payload["matches"]

            if response_format == "json":
                return attach_domain_result(_json_reply(payload), result, use_result_data=True)

            lines = [
                "## Gemini 历史搜索",
                f"Query: {needle}",
                f"Scanned: {payload['scanned_count']}/{payload['total_count']} · Matches: {payload['match_count']}",
            ]
            if not matches:
                lines.append("未在当前页找到匹配项。")
            for idx, match in enumerate(matches, 1):
                fields_str = ", ".join(match["matched_fields"])
                time_text = f" · {match['time']}" if match.get("time") else ""
                lines.append(f"{idx}. {match['title']} (ID: {match['id']}) · fields={fields_str}{time_text}")
                for snippet in match.get("snippets", []):
                    if snippet.get("error"):
                        lines.append(f"   - read error: {snippet['error']}")
                    else:
                        text = snippet.get("text", "").replace("\n", " ")
                        lines.append(f"   - turn {snippet.get('turn_index')} {snippet.get('role')}: {text}")
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            if not scan_turns:
                lines.append("\n说明: 当前只搜索标题/ID；如需正文匹配，传入 scan_turns=true。")
            return domain_text(result, "\n".join(lines), use_result_data=True)
        except Exception as e:
            logger.error(f"搜索聊天失败: {e}")
            return [TextContent(type="text", text=f"❌ 搜索失败: {str(e)}")]

    @_tool("gemini_export_chat", READS_PRIVATE_REMOTE)
    async def gemini_export_chat(
        chat_id: str,
        response_format: ResponseFormat = "markdown",
        limit: int = 100,
        max_chars_per_turn: int = 20000,
        include_metadata: bool = True,
    ) -> list[TextContent]:
        """导出指定 Gemini Web 历史对话为 Markdown 或 JSON。会返回私人聊天文本。"""
        if (init_err := await _ensure_client("gemini_export_chat")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())

        try:
            async def _load_export_metadata() -> list[object]:
                if hasattr(client, "_batch_execute"):
                    chats, _diagnostic = await _m()._fetch_recent_conversation_metadata(client, 500)
                    return list(chats)
                if hasattr(client, "list_chats"):
                    return list(client.list_chats() or [])
                return []

            result = await export_chat_result(
                client,
                chat_id,
                limit,
                max_chars_per_turn,
                include_metadata=include_metadata,
                metadata_loader=_load_export_metadata,
                max_limit=200,
            )
            if not result.ok:
                fallback = (
                    "❌ 导出聊天需要提供 chat_id。"
                    if result.error_code == "INVALID_ARGUMENT"
                    else "❌ 当前 gemini-webapi 不支持 read_chat。"
                )
                return domain_text(result, fallback)
            assert result.data is not None
            if not result.meta.details.get("found"):
                return domain_text(result, f"未找到聊天: {chat_id}", use_result_data=True)
            payload = result.data
            if response_format == "json":
                return attach_domain_result(_json_reply(payload), result, use_result_data=True)
            return domain_text(result, format_chat_export_markdown(payload), use_result_data=True)
        except Exception as e:
            logger.error(f"导出聊天失败: {e}")
            return [TextContent(type="text", text=f"❌ 导出失败: {str(e)}")]
    tool_functions.update(
        gemini_search_chats=gemini_search_chats,
        gemini_read_chat=gemini_read_chat,
        gemini_export_chat=gemini_export_chat,
    )
