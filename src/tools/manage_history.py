"""Split manage tools: manage_history.py."""


from ..adapters import attach_domain_result, domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, TypeVar
import logging

from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,
    get_contract,
)
from gemini_web_core.services.history import (
    bind_account_read_client, chat_to_dict,
    clamp_int,
    delete_chat_result,
    export_chat_result,
    format_chat_export_markdown,
    list_chats_result,
    paginate_items,
    read_chat_result,
    search_chats_result,
)
from ..services.notebooks import (
    fetch_notebook_chats as fetch_notebook_chats_service,
)
from .annotations import (
    DESTRUCTIVE_REMOTE,
    READS_PRIVATE_REMOTE,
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
HistoryAction = Literal["list", "scan", "search", "read", "export"]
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

def _m():
    from . import manage as _manage
    return _manage

async def _fetch_conversation_metadata_source(
    client,
    source_name: str,
    filter_payload: list[Any],
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    contract = get_contract("history.page")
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
            [_RawRPCData(contract.rpc_id, _m()._conversation_history_payload(filter_payload, safe_page_size, next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = _m()._extract_rpc_bodies(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = body[2] if isinstance(body, list) and len(body) > 2 and isinstance(body[2], list) else []
        parsed_entries = [_m()._parse_conversation_metadata(item) for item in raw_entries]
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
        pages.append(
            {
                "page": page_index + 1,
                "raw_count": len(raw_entries),
                "new_unique_count": new_unique_count,
                "unique_so_far": len(items),
                "next_page_token_present": bool(next_page_token),
                "response_length": len(response_text),
                "first_id": parsed_entries[0].get("id") if parsed_entries else "",
                "last_id": parsed_entries[-1].get("id") if parsed_entries else "",
                "last_title": parsed_entries[-1].get("title") if parsed_entries else "",
            }
        )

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

    return {
        "name": source_name,
        "rpcid": contract.rpc_id,
        "filter_payload": filter_payload,
        "items": items,
        "diagnostic": {
            "source_rpc": contract.rpc_id,
            "contract_key": contract.key,
            "observed": contract.observed,
            "filter_name": source_name,
            "filter_payload": filter_payload,
            "page_size": safe_page_size,
            "max_pages": safe_max_pages,
            "max_items": safe_max_items,
            "page_count": len(pages),
            "fetched_count": len(items),
            "response_length": response_length,
            "next_page_token_present": bool(next_page_token),
            "stopped_reason": stopped_reason,
            "pages": pages,
        },
    }


async def _collect_notebook_chat_sources(
    client: object,
    safe_max_items: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch every native notebook's chat list as extra deep-scan sources."""
    summary: list[dict[str, Any]] = []
    diagnostic: dict[str, Any] | None = None
    source_blocks: list[dict[str, Any]] = []
    notebooks, diagnostic = await _m()._fetch_native_notebooks(client)
    for notebook in notebooks:
        notebook_id = notebook.get("id", "")
        if not notebook_id:
            continue
        notebook_items: list[dict[str, Any]] = []
        notebook_pages: list[dict[str, Any]] = []
        next_offset = 0
        while len(notebook_items) < safe_max_items:
            batch_limit = min(100, safe_max_items - len(notebook_items))
            page_items, page_payload = await _m()._fetch_notebook_chats(client, notebook_id, batch_limit, next_offset)
            source_name = f"notebook:{notebook.get('title') or notebook_id}"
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
                "name": f"notebook:{notebook.get('title') or notebook_id}",
                "rpcid": get_contract("notebooks.chats").rpc_id,
                "items": notebook_items,
                "diagnostic": {
                    "source_rpc": get_contract("notebooks.chats").rpc_id,
                    "observed": get_contract("notebooks.chats").observed,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook.get("title", ""),
                    "fetched_count": len(notebook_items),
                    "pages": notebook_pages,
                },
            }
        )
    return summary, diagnostic, source_blocks


def _summarize_scan_sources(source_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    source_diagnostics = [
        {
            "name": block.get("name"),
            "rpcid": block.get("rpcid"),
            "fetched_count": len(block.get("items", [])),
            "diagnostic": block.get("diagnostic", {}),
        }
        for block in source_blocks
    ]
    coverage_warnings = []
    for block in source_diagnostics:
        stopped_reason = block.get("diagnostic", {}).get("stopped_reason")
        if stopped_reason in {"max_items", "max_pages"}:
            coverage_warnings.append(
                {
                    "source": block.get("name"),
                    "stopped_reason": stopped_reason,
                    "message": "This source may have more remote items than this scan fetched.",
                }
            )
    return source_diagnostics, coverage_warnings


def _format_scan_history_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    lines = [
        "## Gemini 历史对话深度扫描",
        f"合并唯一对话: {payload['total_count']}；当前 offset={payload['offset']} count={payload['count']}",
        "",
        "### 来源计数",
    ]
    for name, count in payload["source_counts"].items():
        lines.append(f"- {name}: {count}")
    if payload["coverage_warnings"]:
        lines.extend(["", "### 覆盖警告"])
        for warning in payload["coverage_warnings"]:
            lines.append(f"- {warning['source']}: {warning['stopped_reason']}")
    lines.extend(["", "### 当前页"])
    for idx, item in enumerate(page, payload["offset"] + 1):
        pin = " 📌" if item.get("is_pinned") else ""
        time_text = f" · {item['time']}" if item.get("time") else ""
        sources = ", ".join(item.get("sources", []))
        lines.append(f"{idx}. {item.get('title') or '(untitled)'}{pin} (ID: {item.get('id', '')}){time_text}")
        if sources:
            lines.append(f"   sources: {sources}")
        if item.get("project_id"):
            lines.append(f"   project_id: {item['project_id']}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


async def _fetch_conversation_metadata_sources(
    client,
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


def _merge_conversation_source_items(source_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    by_id: dict[str, dict[str, Any]] = {}
    sources_by_id: dict[str, set[str]] = {}
    for block in source_blocks:
        source_name = str(block.get("name") or block.get("notebook_title") or block.get("source") or "unknown")
        for item in block.get("items", []):
            item_id = item.get("id")
            if not item_id:
                continue
            sources_set = sources_by_id.setdefault(item_id, set())
            sources_set.add(source_name)
            if item_id not in by_id:
                merged_item = dict(item)
                by_id[item_id] = merged_item
                continue

            existing = by_id[item_id]
            if not existing.get("project_id") and item.get("project_id"):
                existing["project_id"] = item["project_id"]
            if not existing.get("bot_id") and item.get("bot_id"):
                existing["bot_id"] = item["bot_id"]
            if not existing.get("time") and item.get("time"):
                existing["time"] = item["time"]
                existing["timestamp"] = item.get("timestamp")

    # Materialize ordered source lists for the public output shape.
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
    client,
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    contract = get_contract("history.remy_goals")
    safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
    safe_max_pages = clamp_int(max_pages, default=50, minimum=1, maximum=200)
    safe_max_items = clamp_int(max_items, default=5000, minimum=1, maximum=10000)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_page_token: str | None = None
    pages: list[dict[str, Any]] = []
    response_length = 0
    stopped_reason = "max_pages"

    for page_index in range(safe_max_pages):
        response = await client._batch_execute(
            [_RawRPCData(contract.rpc_id, contract.build_payload(page_size=safe_page_size, next_page_token=next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = _m()._extract_rpc_bodies(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
        parsed_entries = [_m()._parse_remy_goal_entry(item) for item in raw_entries]
        new_unique_count = 0
        for item in parsed_entries:
            item_id = item.get("id")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            item["history_source"] = "remy_goals"
            items.append(item)
            new_unique_count += 1
            if len(items) >= safe_max_items:
                break

        next_page_token = body[1] if isinstance(body, list) and len(body) > 1 and isinstance(body[1], str) else None
        pages.append(
            {
                "page": page_index + 1,
                "raw_count": len(raw_entries),
                "new_unique_count": new_unique_count,
                "unique_so_far": len(items),
                "next_page_token_present": bool(next_page_token),
                "response_length": len(response_text),
            }
        )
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

    return {
        "name": "remy_goals",
        "rpcid": contract.rpc_id,
        "items": items,
        "diagnostic": {
            "source_rpc": contract.rpc_id,
            "contract_key": contract.key,
            "observed": contract.observed,
            "page_size": safe_page_size,
            "max_pages": safe_max_pages,
            "max_items": safe_max_items,
            "page_count": len(pages),
            "fetched_count": len(items),
            "response_length": response_length,
            "next_page_token_present": bool(next_page_token),
            "stopped_reason": stopped_reason,
            "pages": pages,
        },
    }





async def _fetch_notebook_chats(
    client,
    notebook_id: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compatibility seam over the shared evidence-checked reader."""
    return await fetch_notebook_chats_service(client, notebook_id, limit, offset)


def _conversation_metadata_payload(
    pinned: bool,
    page_size: int,
    next_page_token: str | None = None,
) -> str:
    return _m()._conversation_history_payload([pinned, None, True], page_size, next_page_token)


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
        if (init_err := await _m()._ensure_manage_client("gemini_list_chats")) is not None:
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
                return attach_domain_result(_m()._json_response(payload), result, use_result_data=True)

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
        if (init_err := await _m()._ensure_manage_client("gemini_scan_chat_history_sources")) is not None:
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
                return _m()._json_response(payload)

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
        if (init_err := await _m()._ensure_manage_client("gemini_read_chat")) is not None:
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
                return attach_domain_result(_m()._json_response(payload), result, use_result_data=True)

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
        if (init_err := await _m()._ensure_manage_client("gemini_search_chats")) is not None:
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
                return attach_domain_result(_m()._json_response(payload), result, use_result_data=True)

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
        if (init_err := await _m()._ensure_manage_client("gemini_export_chat")) is not None:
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
                return attach_domain_result(_m()._json_response(payload), result, use_result_data=True)
            return domain_text(result, format_chat_export_markdown(payload), use_result_data=True)
        except Exception as e:
            logger.error(f"导出聊天失败: {e}")
            return [TextContent(type="text", text=f"❌ 导出失败: {str(e)}")]
    tool_functions.update(
        gemini_search_chats=gemini_search_chats,
        gemini_read_chat=gemini_read_chat,
        gemini_export_chat=gemini_export_chat,
    )

def _register_history_facade_tools(
    mcp: MCPServer, enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]], *,
    default_response_format: HistoryResponseFormat = "markdown", default_max_chars_per_turn: int = 4000,
) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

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
            return present(await tool_functions["gemini_scan_chat_history_sources"](
                limit=limit,
                offset=offset,
                max_items_per_source=max_items_per_source,
                page_size=page_size,
                max_pages_per_source=max_pages_per_source,
                include_notebook_chats=include_notebook_chats,
                include_remy_goals=include_remy_goals,
                response_format=transport_format,
            ))
        if action == "search":
            return present(await tool_functions["gemini_search_chats"](
                query=query,
                limit=limit,
                offset=offset,
                scan_turns=scan_turns,
                turns_per_chat=turns_per_chat,
                max_chars_per_turn=max_chars_per_turn,
                response_format=transport_format,
            ))
        if action == "read":
            return present(await tool_functions["gemini_read_chat"](
                chat_id=chat_id,
                limit=limit,
                response_format=transport_format,
                max_chars_per_turn=max_chars_per_turn,
            ))
        if action == "export":
            return present(await tool_functions["gemini_export_chat"](
                chat_id=chat_id,
                response_format=transport_format,
                limit=limit,
                max_chars_per_turn=max_chars_per_turn,
                include_metadata=include_metadata,
            ))
        return [TextContent(type="text", text=f"❌ 不支持的 history action: {action}")]

    @_tool("gemini_delete_chat", DESTRUCTIVE_REMOTE)
    async def gemini_delete_chat(chat_id: str) -> list[TextContent]:
        """删除指定 Gemini 历史对话。该操作会修改远端聊天记录。"""
        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_delete_chat")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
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
                return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                                   "Gemini account changed or is unavailable.")
            return exception_text(
                e,
                logger=logger,
                operation="gemini_delete_chat",
                prefix="❌ 删除失败",
                preserve_message=True,
            )
