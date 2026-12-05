"""Conversation history pagination, deep source scanning, and MCP history tools."""

from __future__ import annotations

from typing import Any, Callable

from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..infrastructure.rpc_contracts import RawRPCData as _RawRPCData, get_contract
from ..infrastructure.rpc_parsers import (
    extract_rpc_bodies as extract_registered_rpc_bodies,
    parse_conversation_metadata as parse_registered_conversation_metadata,
    parse_remy_goal_entry as parse_registered_remy_goal,
)
from ..services.history import (
    chat_to_dict,
    clamp_int,
    conversation_history_payload as registered_conversation_history_payload,
    delete_chat_result,
    export_chat_result,
    format_chat_export_markdown,
    list_chats_result,
    paginate_items,
    read_chat_result,
    search_chats_result,
)
from .annotations import DESTRUCTIVE_REMOTE, READS_PRIVATE_REMOTE
from .manage_formatters import (
    format_chat_list_markdown,
    format_chat_read_markdown,
    format_chat_search_markdown,
    format_delete_chat_outcome,
    format_scan_history_markdown as _format_scan_history_markdown,
    summarize_scan_sources as _summarize_scan_sources,
)
from .manage_notebooks import _fetch_native_notebooks, _fetch_notebook_chats
from .manage_types import (
    CONVERSATION_HISTORY_FILTERS,
    HistoryAction,
    HistoryResponseFormat,
    ResponseFormat,
    ToolFunctionsMap,
    _active_account_key,
    _auth_failure_response,
    _conditional_tool_decorator,
    _json_or_markdown,
    _logged_manage_error,
    _manage_sym,
    _prepare_fenced_manage_client,
    _prepare_manage_client,
    _text_response,
    logger,
)


async def _crawl_paginated_rpc_source(
    client: Any,
    *,
    contract_key: str,
    source_name: str,
    max_items: int,
    page_size: int,
    max_pages: int,
    build_payload: Callable[[int, str | None], str],
    entries_index: int,
    parse_entry: Callable[[Any], dict[str, Any]],
    include_edge_item_meta: bool = False,
    extra_diagnostic: dict[str, Any] | None = None,
    extra_top_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared bounded pagination loop for conversation metadata and Remy goal sources."""
    extract_fn = _manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies)
    contract = get_contract(contract_key)
    safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
    safe_max_pages = clamp_int(max_pages, default=50, minimum=1, maximum=200)
    safe_max_items = clamp_int(max_items, default=5000, minimum=1, maximum=10000)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_page_token: str | None = None
    response_length = 0
    pages: list[dict[str, Any]] = []
    stopped_reason = "max_pages"

    for page_index in range(safe_max_pages):
        response = await client._batch_execute(
            [_RawRPCData(contract.rpc_id, build_payload(safe_page_size, next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = extract_fn(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = (
            body[entries_index]
            if isinstance(body, list) and len(body) > entries_index and isinstance(body[entries_index], list)
            else []
        )
        parsed_entries = [parse_entry(item) for item in raw_entries]
        new_unique_count = 0
        for item in parsed_entries:
            item_id = item.get("id")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            item["history_source"] = source_name
            items.append(item)
            new_unique_count += 1
            if len(items) >= safe_max_items:
                break

        next_page_token = body[1] if isinstance(body, list) and len(body) > 1 and isinstance(body[1], str) else None
        page_record: dict[str, Any] = {
            "page": page_index + 1,
            "raw_count": len(raw_entries),
            "new_unique_count": new_unique_count,
            "unique_so_far": len(items),
            "next_page_token_present": bool(next_page_token),
            "response_length": len(response_text),
        }
        if include_edge_item_meta:
            page_record["first_id"] = parsed_entries[0].get("id") if parsed_entries else ""
            page_record["last_id"] = parsed_entries[-1].get("id") if parsed_entries else ""
            page_record["last_title"] = parsed_entries[-1].get("title") if parsed_entries else ""
        pages.append(page_record)

        if len(items) >= safe_max_items:
            stopped_reason = "max_items"
            break
        if not raw_entries:
            stopped_reason = "empty_page"
            break
        if not next_page_token:
            stopped_reason = "no_next_page_token"
            break
        if new_unique_count == 0:
            stopped_reason = "no_new_unique_items"
            break

    diagnostic: dict[str, Any] = {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        **(extra_diagnostic or {}),
        "page_size": safe_page_size,
        "max_pages": safe_max_pages,
        "max_items": safe_max_items,
        "page_count": len(pages),
        "fetched_count": len(items),
        "response_length": response_length,
        "next_page_token_present": bool(next_page_token),
        "stopped_reason": stopped_reason,
        "pages": pages,
    }
    return {
        "name": source_name,
        "rpcid": contract.rpc_id,
        **(extra_top_level or {}),
        "items": items,
        "diagnostic": diagnostic,
    }


async def _fetch_conversation_metadata_source(
    client: Any,
    source_name: str,
    filter_payload: list[Any],
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    payload_fn = _manage_sym("_conversation_history_payload", registered_conversation_history_payload)
    parse_fn = _manage_sym("_parse_conversation_metadata", parse_registered_conversation_metadata)
    return await _crawl_paginated_rpc_source(
        client,
        contract_key="history.page",
        source_name=source_name,
        max_items=max_items,
        page_size=page_size,
        max_pages=max_pages,
        build_payload=lambda size, token: payload_fn(filter_payload, size, token),
        entries_index=2,
        parse_entry=parse_fn,
        include_edge_item_meta=True,
        extra_diagnostic={"filter_name": source_name, "filter_payload": filter_payload},
        extra_top_level={"filter_payload": filter_payload},
    )


async def _collect_notebook_chat_sources(
    client: object,
    safe_max_items: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch every native notebook's chat list as extra deep-scan sources."""
    summary: list[dict[str, Any]] = []
    diagnostic: dict[str, Any] | None = None
    source_blocks: list[dict[str, Any]] = []
    fetch_nb_fn = _manage_sym("_fetch_native_notebooks", _fetch_native_notebooks)
    fetch_chats_fn = _manage_sym("_fetch_notebook_chats", _fetch_notebook_chats)
    notebooks, diagnostic = await fetch_nb_fn(client)
    chats_contract = get_contract("notebooks.chats")
    for notebook in notebooks:
        notebook_id = notebook.get("id", "")
        if not notebook_id:
            continue
        notebook_items: list[dict[str, Any]] = []
        notebook_pages: list[dict[str, Any]] = []
        next_offset = 0
        source_name = f"notebook:{notebook.get('title') or notebook_id}"
        while len(notebook_items) < safe_max_items:
            batch_limit = min(100, safe_max_items - len(notebook_items))
            page_items, page_payload = await fetch_chats_fn(client, notebook_id, batch_limit, next_offset)
            for item in page_items:
                item["history_source"] = source_name
            notebook_items.extend(page_items)
            notebook_pages.append(
                {
                    "offset": next_offset,
                    "count": len(page_items),
                    "has_more": bool(page_payload.get("has_more")),
                    "next_offset": page_payload.get("next_offset"),
                }
            )
            if not page_payload.get("has_more") or not page_items:
                break
            new_offset = page_payload.get("next_offset")
            if not isinstance(new_offset, int) or new_offset <= next_offset:
                break
            next_offset = new_offset
        summary.append(
            {
                "notebook_id": notebook_id,
                "title": notebook.get("title", ""),
                "fetched_count": len(notebook_items),
                "pages": notebook_pages,
            }
        )
        source_blocks.append(
            {
                "name": source_name,
                "rpcid": chats_contract.rpc_id,
                "items": notebook_items,
                "diagnostic": {
                    "source_rpc": chats_contract.rpc_id,
                    "observed": chats_contract.observed,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook.get("title", ""),
                    "fetched_count": len(notebook_items),
                    "pages": notebook_pages,
                },
            }
        )
    return summary, diagnostic, source_blocks


async def _fetch_conversation_metadata_sources(
    client: Any,
    filters: tuple[dict[str, Any], ...] = CONVERSATION_HISTORY_FILTERS,
    max_items_per_source: int = 5000,
    page_size: int = 100,
    max_pages_per_source: int = 50,
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for source in filters:
        sources.append(
            await _fetch_conversation_metadata_source(
                client,
                source["name"],
                list(source["filter"]),
                max_items=max_items_per_source,
                page_size=page_size,
                max_pages=max_pages_per_source,
            )
        )
    return sources


def _merge_conversation_source_items(
    source_blocks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    by_id: dict[str, dict[str, Any]] = {}
    sources_by_id: dict[str, set[str]] = {}
    for block in source_blocks:
        source_name = str(block.get("name") or block.get("notebook_title") or block.get("source") or "unknown")
        for item in block.get("items", []):
            item_id = item.get("id")
            if not item_id:
                continue
            sources_by_id.setdefault(item_id, set()).add(source_name)
            if item_id not in by_id:
                by_id[item_id] = dict(item)
                continue
            existing = by_id[item_id]
            for key in ("project_id", "bot_id"):
                if not existing.get(key) and item.get(key):
                    existing[key] = item[key]
            if not existing.get("time") and item.get("time"):
                existing["time"] = item["time"]
                existing["timestamp"] = item.get("timestamp")

    sources_output: dict[str, list[str]] = {
        item_id: sorted(sources) for item_id, sources in sources_by_id.items()
    }
    for item_id, merged in by_id.items():
        merged["sources"] = sources_output[item_id]

    return sorted(
        by_id.values(),
        key=lambda item: (float(item.get("timestamp") or 0), str(item.get("id") or "")),
        reverse=True,
    ), sources_output


async def _fetch_remy_goal_conversation_refs(
    client: Any,
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    contract = get_contract("history.remy_goals")
    parse_fn = _manage_sym("_parse_remy_goal_entry", parse_registered_remy_goal)
    return await _crawl_paginated_rpc_source(
        client,
        contract_key="history.remy_goals",
        source_name="remy_goals",
        max_items=max_items,
        page_size=page_size,
        max_pages=max_pages,
        build_payload=lambda size, token: contract.build_payload(page_size=size, next_page_token=token),
        entries_index=0,
        parse_entry=parse_fn,
    )


def _conversation_metadata_payload(
    pinned: bool,
    page_size: int,
    next_page_token: str | None = None,
) -> str:
    payload_fn = _manage_sym("_conversation_history_payload", registered_conversation_history_payload)
    return str(payload_fn([pinned, None, True], page_size, next_page_token))


async def _fetch_recent_conversation_metadata(
    client: Any,
    target_count: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = get_contract("history.page")
    safe_target = clamp_int(target_count, default=50, minimum=1, maximum=5000)
    source_filters = tuple(
        source for source in CONVERSATION_HISTORY_FILTERS if source["name"] in {"ui_pinned", "ui_recent"}
    )
    fetch_sources_fn = _manage_sym("_fetch_conversation_metadata_sources", _fetch_conversation_metadata_sources)
    sources = await fetch_sources_fn(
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


def _register_history_scan_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_chats", READS_PRIVATE_REMOTE)
    async def gemini_list_chats(
        limit: int = 10,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini 历史对话记录元数据，支持分页。"""
        client, err = await _prepare_manage_client("gemini_list_chats", bind_read_scope=True)
        if err is not None:
            return err

        fetch_recent_fn = _manage_sym("_fetch_recent_conversation_metadata", _fetch_recent_conversation_metadata)
        try:
            if hasattr(client, "_batch_execute"):
                target_count = clamp_int(limit, default=10, minimum=1, maximum=50) + clamp_int(
                    offset, default=0, minimum=0, maximum=5000
                )
                items, diagnostic = await fetch_recent_fn(client, target_count)
            else:
                items = list(client.list_chats() or [])
                diagnostic = {"source": "client_cache", "fetched_count": len(items), "has_remote_more": False}
            result = list_chats_result(items, limit, offset, diagnostic=diagnostic, max_limit=50)
            assert result.data is not None
            payload = result.data
            page = payload["items"]
            if not page:
                return domain_text(result, "暂无历史对话。", use_result_data=True)
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_list_markdown(payload, page),
                domain_result=result,
            )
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
        client, err = await _prepare_manage_client(
            "gemini_scan_chat_history_sources",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Web RPC 深度扫描。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        fetch_sources_fn = _manage_sym("_fetch_conversation_metadata_sources", _fetch_conversation_metadata_sources)
        fetch_remy_fn = _manage_sym("_fetch_remy_goal_conversation_refs", _fetch_remy_goal_conversation_refs)
        try:
            safe_max_items = clamp_int(max_items_per_source, default=5000, minimum=1, maximum=10000)
            safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
            safe_max_pages = clamp_int(max_pages_per_source, default=50, minimum=1, maximum=200)
            source_blocks = await fetch_sources_fn(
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
                    await fetch_remy_fn(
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
            return _json_or_markdown(payload, response_format, lambda: _format_scan_history_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("深度扫描聊天历史失败", "❌ 深度扫描失败", e)

    tool_functions.update(
        gemini_list_chats=gemini_list_chats,
        gemini_scan_chat_history_sources=gemini_scan_chat_history_sources,
    )


def _register_history_read_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_read_chat", READS_PRIVATE_REMOTE)
    async def gemini_read_chat(
        chat_id: str,
        limit: int = 20,
        response_format: ResponseFormat = "markdown",
        max_chars_per_turn: int = 4000,
    ) -> list[TextContent]:
        """读取指定 Gemini 历史对话内容。会返回私人聊天文本，请只在用户需要时调用。"""
        client, err = await _prepare_manage_client("gemini_read_chat", bind_read_scope=True)
        if err is not None:
            return err

        try:
            safe_chars = min(max(max_chars_per_turn, 200), 20000)
            result = await read_chat_result(client, chat_id, limit, safe_chars, max_limit=100)
            if not result.ok:
                fallback = (
                    "❌ 读取聊天需要提供 chat_id。"
                    if result.error_code == "INVALID_ARGUMENT"
                    else "❌ 当前 gemini-webapi 不支持 read_chat。"
                )
                return domain_text(result, fallback)
            assert result.data is not None
            payload = result.data
            if not result.meta.details.get("found"):
                return domain_text(result, f"未找到聊天: {chat_id}", use_result_data=True)
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_read_markdown(payload),
                domain_result=result,
            )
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
        client, err = await _prepare_manage_client("gemini_search_chats", bind_read_scope=True)
        if err is not None:
            return err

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

        fetch_recent_fn = _manage_sym("_fetch_recent_conversation_metadata", _fetch_recent_conversation_metadata)
        try:
            safe_limit = clamp_int(limit, default=10, minimum=1, maximum=50)
            safe_offset = clamp_int(offset, default=0, minimum=0, maximum=5000)
            if hasattr(client, "_batch_execute"):
                chats, diagnostic = await fetch_recent_fn(client, safe_limit + safe_offset)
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
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_search_markdown(payload, needle=needle, scan_turns=scan_turns),
                domain_result=result,
            )
        except Exception as e:
            return _logged_manage_error("搜索聊天失败", "❌ 搜索失败", e)

    @_tool("gemini_export_chat", READS_PRIVATE_REMOTE)
    async def gemini_export_chat(
        chat_id: str,
        response_format: ResponseFormat = "markdown",
        limit: int = 100,
        max_chars_per_turn: int = 20000,
        include_metadata: bool = True,
    ) -> list[TextContent]:
        """导出指定 Gemini Web 历史对话为 Markdown 或 JSON。会返回私人聊天文本。"""
        client, err = await _prepare_manage_client("gemini_export_chat", bind_read_scope=True)
        if err is not None:
            return err

        fetch_recent_fn = _manage_sym("_fetch_recent_conversation_metadata", _fetch_recent_conversation_metadata)
        try:

            async def _load_export_metadata() -> list[object]:
                if hasattr(client, "_batch_execute"):
                    chats, _diagnostic = await fetch_recent_fn(client, 500)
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
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_export_markdown(payload),
                domain_result=result,
            )
        except Exception as e:
            return _logged_manage_error("导出聊天失败", "❌ 导出失败", e)

    tool_functions.update(
        gemini_search_chats=gemini_search_chats,
        gemini_read_chat=gemini_read_chat,
        gemini_export_chat=gemini_export_chat,
    )


def _register_history_facade_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
    *,
    default_response_format: HistoryResponseFormat = "markdown",
    default_max_chars_per_turn: int = 4000,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_history", READS_PRIVATE_REMOTE)
    async def gemini_history(
        action: HistoryAction = "list",
        chat_id: str = "",
        query: str = "",
        limit: int = 10,
        offset: int = 0,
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
        Read, scan, search, or export Gemini Web chat history through action=list/scan/search/read/export.

        This read-only entrypoint never deletes or moves chats. Use it for narrow history agents.
        compact preserves identities and pagination with concise JSON; read full text only when requested.
        """
        from ..adapters.history import compact_history_content

        transport_format = "json" if response_format == "compact" else response_format

        def present(content: list[TextContent]) -> list[TextContent]:
            return compact_history_content(action, content) if response_format == "compact" else content

        if action == "list":
            return present(await tool_functions["gemini_list_chats"](limit=limit, offset=offset, response_format=transport_format))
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
        return _text_response(f"❌ 不支持的 history action: {action}")

    @_tool("gemini_delete_chat", DESTRUCTIVE_REMOTE)
    async def gemini_delete_chat(chat_id: str) -> list[TextContent]:
        """删除指定 Gemini 历史对话。该操作会修改远端聊天记录。"""
        client, owner, err = await _prepare_fenced_manage_client("gemini_delete_chat")
        if err is not None:
            return err

        try:
            result = await delete_chat_result(client, chat_id, expected_account=owner, reconcile_owned_cleanup=True)
            text, use_data = format_delete_chat_outcome(result)
            return domain_text(result, text, use_result_data=use_data)
        except Exception as e:
            if _active_account_key() != owner:
                return _auth_failure_response()
            return exception_text(
                e,
                logger=logger,
                operation="gemini_delete_chat",
                prefix="❌ 删除失败",
                preserve_message=True,
            )
