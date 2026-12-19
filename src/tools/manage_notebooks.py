"""Split manage tools: manage_notebooks.py."""


import json
from ..adapters import domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, TypeVar
import logging

from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.infrastructure.rpc_contracts import (
    get_contract,
)
from gemini_web_core.services.history import (
    bind_account_read_client, paginate_items,
)
from ..services.notebooks import (
    NotebookChatReadError,
    move_chat_to_notebook as move_chat_to_notebook_service,
)
from .annotations import (
    MUTATES_REMOTE,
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

NotebookSource = Literal["gemini", "notebooklm"]

def _m():
    from . import manage as _manage
    return _manage

def _register_notebook_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]], *, default_source: NotebookSource = "gemini") -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_notebooks", READS_PRIVATE_REMOTE)
    async def gemini_list_notebooks(
        limit: int = 50,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Notebook 项目视图中的笔记本元数据。只读。"""
        if (init_err := await _m()._ensure_manage_client("gemini_list_notebooks")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持 Gemini Notebooks RPC。")]

        try:
            notebooks, diagnostic = await _m()._fetch_native_notebooks(client, locale)
            page, page_info = paginate_items(notebooks, limit, offset, max_limit=100)
            payload = {
                "ok": True,
                **page_info,
                "items": page,
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                "diagnostic": diagnostic,
                "note": "This is the Gemini Notebook project metadata view; source-picker metadata is available with source=notebooklm.",
            }
            if response_format == "json":
                return _m()._json_response(payload)

            if not page:
                return [TextContent(type="text", text="暂无 Gemini 原生笔记本。")]
            lines = [
                "## Gemini 原生笔记本",
                f"共 {payload['total_count']} 个；当前 offset={payload['offset']} count={payload['count']}",
            ]
            for idx, item in enumerate(page, payload["offset"] + 1):
                emoji = f"{item['emoji']} " if item.get("emoji") else ""
                sources = f" · sources={item['source_count']}" if item.get("source_count") is not None else ""
                lines.append(f"{idx}. {emoji}{item.get('title') or '(untitled)'}{sources}\n   ID: {item.get('id', '')}")
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"Gemini Notebooks 列表读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取 Gemini Notebooks 失败: {str(e)}")]

    @_tool("gemini_list_notebook_chats", READS_PRIVATE_REMOTE)
    async def gemini_list_notebook_chats(
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出某个 Gemini 原生笔记本内的最近对话元数据。"""
        if (init_err := await _m()._ensure_manage_client("gemini_list_notebook_chats")) is not None:
            return init_err
        client = bind_account_read_client(_m().get_gemini_client())
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持 Gemini Notebooks RPC。")]

        try:
            notebooks, diagnostic = await _m()._fetch_native_notebooks(client, locale)
            notebook = _m()._find_notebook(notebooks, notebook_id, notebook_title)
            if not notebook:
                available = [item.get("title", "") for item in notebooks if item.get("title")]
                payload: dict[str, Any] = {
                    "ok": False,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook_title,
                    "available_titles": available,
                    "diagnostic": diagnostic,
                }
                if response_format == "json":
                    return _m()._json_response(payload)
                return [TextContent(type="text", text=f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}")]

            items, page_payload = await _m()._fetch_notebook_chats(client, notebook["id"], limit, offset)
            payload = {
                "ok": True,
                "notebook": notebook,
                **page_payload,
                "items": items,
                "source_rpc": get_contract("notebooks.chats").rpc_id,
                "observed": get_contract("notebooks.chats").observed,
            }
            if response_format == "json":
                return _m()._json_response(payload)

            lines = [
                f"## Notebook Chats: {notebook.get('title') or notebook['id']}",
                f"当前 offset={payload['offset']} count={payload['count']}；fetched={payload['diagnostic']['fetched_count']}",
            ]
            if not items:
                lines.append("- 暂无最近对话。")
            for idx, item in enumerate(items, payload["offset"] + 1):
                time_text = f" · {item['time']}" if item.get("time") else ""
                lines.append(f"{idx}. {item.get('title') or '(untitled)'} (ID: {item.get('id', '')}){time_text}")
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            return [TextContent(type="text", text="\n".join(lines))]
        except NotebookChatReadError as e:
            if response_format == "json":
                return _m()._json_response({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": e.status},
                })
            return [TextContent(type="text", text=f"❌ Notebook 对话读取未验证: {e.status}")]
        except Exception as e:
            logger.error(f"Gemini Notebook 对话读取失败: {e}")
            if response_format == "json":
                return _m()._json_response({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": "read_error"},
                })
            return [TextContent(type="text", text=f"❌ 读取 Gemini Notebook 对话失败: {str(e)}")]

    @_tool("gemini_notebooks", READS_PRIVATE_REMOTE)
    async def gemini_notebooks(
        action: NotebookAction = "list",
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
        source: NotebookSource = default_source,
        query: str = "",
    ) -> list[TextContent]:
        """
        List NotebookLM/Gemini Notebook source metadata, or the legacy Gemini project catalog.

        source=notebooklm returns compact IDs, titles, source counts and pagination.
        Pass returned IDs as notebook_ids when asking Gemini or running a Task.
        source=gemini retains project listing and recent project-chat reads.
        This read-only entrypoint never edits notebook contents or moves chats.
        """
        if source == "notebooklm":
            from ..services.notebooklm import NotebookLMService, NotebookLMServiceDependencies, fetch_typed_notebooks
            result: DomainResult[Any]
            if action != "list":
                result = DomainResult.failure(DomainErrorCode.CAPABILITY_UNAVAILABLE,
                                               "Notebook source chats are not the legacy project-chat catalog.")
            else:
                result = await NotebookLMService(NotebookLMServiceDependencies(
                    client_initializer=_m().initialize_client, client_provider=_m().get_gemini_client,
                    fetch_notebooks=fetch_typed_notebooks,
                )).list_notebooks(query=query, limit=limit, offset=offset)
            text = json.dumps(result.to_dict()["data"], ensure_ascii=False, separators=(",", ":")) if result.ok else "Notebook metadata could not be verified."
            return domain_text(result, text, use_result_data=True)
        if action == "list":
            return await tool_functions["gemini_list_notebooks"](
                limit=limit,
                offset=offset,
                locale=locale,
                response_format=response_format,
            )
        if action == "chats":
            return await tool_functions["gemini_list_notebook_chats"](
                notebook_id=notebook_id,
                notebook_title=notebook_title,
                limit=limit,
                offset=offset,
                locale=locale,
                response_format=response_format,
            )
        return [TextContent(type="text", text=f"❌ 不支持的 notebook action: {action}")]

    @_tool("gemini_move_chat_to_notebook", MUTATES_REMOTE)
    async def gemini_move_chat_to_notebook(
        chat_id: str,
        notebook_id: str = "",
        notebook_title: str = "",
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """把已有 Gemini Web 对话移动到 Gemini 原生笔记本。该操作修改远端聊天元数据，但不删除聊天。"""
        clean_chat_id = chat_id.strip()
        if not clean_chat_id:
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "chat_id 不能为空。"), "❌ chat_id 不能为空。")
        if not notebook_id.strip() and not notebook_title.strip():
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "需要提供 notebook_id 或 notebook_title。"), "❌ 需要提供 notebook_id 或 notebook_title。")

        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_move_chat_to_notebook")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        owner = current_owner
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持 Gemini Notebooks RPC。")]

        try:
            payload = await move_chat_to_notebook_service(
                client,
                chat_id=clean_chat_id,
                notebook_id=notebook_id,
                notebook_title=notebook_title,
                locale=locale,
                fetch_notebooks=_m()._fetch_native_notebooks,
                fetch_chats=_m()._fetch_notebook_chats,
                extract_bodies=_m()._extract_rpc_bodies,
                expected_account=owner,
            )
            notebook = payload.get("notebook")
            if not notebook:
                available = payload.get("available_titles", [])
                if response_format == "json":
                    return _m()._json_response(payload)
                return [TextContent(type="text", text=f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}")]
            if response_format == "json":
                return _m()._json_response(payload)

            if payload["ok"] and payload["verified_in_target_notebook"]:
                return [
                    TextContent(
                        type="text",
                        text=f"✅ 已移动聊天 {clean_chat_id} 到笔记本: {notebook.get('title')} ({notebook.get('id')})",
                    )
                ]
            if payload.get("accepted"):
                return [
                    TextContent(
                        type="text",
                        text=(
                            f"⚠️ Gemini 接受了移动请求，但目标笔记本最近对话列表未验证到 {clean_chat_id}。"
                            "请稍后用 gemini_list_notebook_chats 复查。"
                        ),
                    )
                ]
            if payload.get("status_code") == 200:
                return [TextContent(
                    type="text",
                    text=(
                        f"⚠️ 移动请求未获确认: {clean_chat_id}；"
                        f"RPC 解析状态: {payload['parser_status']}，读回状态: {payload['verification_status']}。"
                        "请用 gemini_list_notebook_chats 复查。"
                    ),
                )]
            return [TextContent(type="text", text=f"❌ 移动聊天失败: {clean_chat_id}")]
        except PermissionError:
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        except Exception:
            logger.warning("Gemini Notebook move outcome could not be verified")
            return [TextContent(type="text", text="❌ 移动结果未验证；请先检查目标笔记本，不要直接重试。") ]
    tool_functions.update(
        gemini_notebooks=gemini_notebooks,
    )
    tool_functions.update(
        gemini_list_notebooks=gemini_list_notebooks,
        gemini_list_notebook_chats=gemini_list_notebook_chats,
    )
