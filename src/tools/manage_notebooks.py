"""Notebook and NotebookLM MCP tool registrations and compatibility seams."""

from __future__ import annotations

import json
from typing import Any, Callable

from ..adapters import domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..client_wrapper import get_gemini_client, initialize_client
from ..domain import DomainErrorCode, DomainResult
from ..infrastructure.rpc_contracts import get_contract
from ..infrastructure.rpc_parsers import extract_rpc_bodies as extract_registered_rpc_bodies
from ..services.history import paginate_items
from ..services.notebooks import (
    NotebookChatReadError,
    fetch_native_notebooks as fetch_native_notebooks_service,
    fetch_notebook_chats as fetch_notebook_chats_service,
    find_notebook as _find_notebook,
    move_chat_to_notebook as move_chat_to_notebook_service,
)
from .annotations import MUTATES_REMOTE, READS_PRIVATE_REMOTE
from .manage_formatters import (
    format_move_chat_to_notebook_text,
    format_native_notebooks_markdown,
    format_notebook_chats_markdown,
)
from .manage_types import (
    NotebookAction,
    NotebookSource,
    ResponseFormat,
    ToolFunctionsMap,
    _auth_failure_response,
    _conditional_tool_decorator,
    _invalid_arg_response,
    _json_or_markdown,
    _json_response,
    _logged_manage_error,
    _manage_sym,
    _prepare_fenced_manage_client,
    _prepare_manage_client,
    _text_response,
    logger,
)


async def _fetch_native_notebooks(client: Any, locale: str = "zh-CN") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return await fetch_native_notebooks_service(client, locale)


async def _fetch_notebook_chats(
    client: Any,
    notebook_id: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compatibility seam over the shared evidence-checked reader."""
    return await fetch_notebook_chats_service(client, notebook_id, limit, offset)


def _register_notebook_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
    *,
    default_source: NotebookSource = "gemini",
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_notebooks", READS_PRIVATE_REMOTE)
    async def gemini_list_notebooks(
        limit: int = 50,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Notebook 项目视图中的笔记本元数据。只读。"""
        client, err = await _prepare_manage_client(
            "gemini_list_notebooks",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        fetch_nb_fn = _manage_sym("_fetch_native_notebooks", _fetch_native_notebooks)
        try:
            notebooks, diagnostic = await fetch_nb_fn(client, locale)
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
            return _json_or_markdown(payload, response_format, lambda: format_native_notebooks_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("Gemini Notebooks 列表读取失败", "❌ 读取 Gemini Notebooks 失败", e)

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
        client, err = await _prepare_manage_client(
            "gemini_list_notebook_chats",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        fetch_nb_fn = _manage_sym("_fetch_native_notebooks", _fetch_native_notebooks)
        fetch_chats_fn = _manage_sym("_fetch_notebook_chats", _fetch_notebook_chats)
        json_fn: Callable[[Any], list[TextContent]] = _manage_sym("_json_response", _json_response)
        try:
            notebooks, diagnostic = await fetch_nb_fn(client, locale)
            notebook = _find_notebook(notebooks, notebook_id, notebook_title)
            if not notebook:
                available = [item.get("title", "") for item in notebooks if item.get("title")]
                missing_payload: dict[str, Any] = {
                    "ok": False,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook_title,
                    "available_titles": available,
                    "diagnostic": diagnostic,
                }
                return _json_or_markdown(
                    missing_payload,
                    response_format,
                    lambda: f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}",
                )

            items, page_payload = await fetch_chats_fn(client, notebook["id"], limit, offset)
            chats_contract = get_contract("notebooks.chats")
            payload = {
                "ok": True,
                "notebook": notebook,
                **page_payload,
                "items": items,
                "source_rpc": chats_contract.rpc_id,
                "observed": chats_contract.observed,
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_notebook_chats_markdown(notebook, payload, items),
            )
        except NotebookChatReadError as e:
            if response_format == "json":
                return json_fn({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": e.status},
                })
            return _text_response(f"❌ Notebook 对话读取未验证: {e.status}")
        except Exception as e:
            logger.error(f"Gemini Notebook 对话读取失败: {e}")
            if response_format == "json":
                return json_fn({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": "read_error"},
                })
            return _text_response(f"❌ 读取 Gemini Notebook 对话失败: {str(e)}")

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
                result = DomainResult.failure(
                    DomainErrorCode.CAPABILITY_UNAVAILABLE,
                    "Notebook source chats are not the legacy project-chat catalog.",
                )
            else:
                result = await NotebookLMService(
                    NotebookLMServiceDependencies(
                        client_initializer=_manage_sym("initialize_client", initialize_client),
                        client_provider=_manage_sym("get_gemini_client", get_gemini_client),
                        fetch_notebooks=fetch_typed_notebooks,
                    )
                ).list_notebooks(query=query, limit=limit, offset=offset)
            text = (
                json.dumps(result.to_dict()["data"], ensure_ascii=False, separators=(",", ":"))
                if result.ok
                else "Notebook metadata could not be verified."
            )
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
        return _text_response(f"❌ 不支持的 notebook action: {action}")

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
            return _invalid_arg_response("chat_id 不能为空。", "❌ chat_id 不能为空。")
        if not notebook_id.strip() and not notebook_title.strip():
            return _invalid_arg_response("需要提供 notebook_id 或 notebook_title。", "❌ 需要提供 notebook_id 或 notebook_title。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_move_chat_to_notebook",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await move_chat_to_notebook_service(
                client,
                chat_id=clean_chat_id,
                notebook_id=notebook_id,
                notebook_title=notebook_title,
                locale=locale,
                fetch_notebooks=_manage_sym("_fetch_native_notebooks", _fetch_native_notebooks),
                fetch_chats=_manage_sym("_fetch_notebook_chats", _fetch_notebook_chats),
                extract_bodies=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                expected_account=owner,
            )
            if not payload.get("notebook"):
                available = payload.get("available_titles", [])
                return _json_or_markdown(
                    payload,
                    response_format,
                    lambda: f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}",
                )
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_move_chat_to_notebook_text(clean_chat_id, payload),
            )
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Gemini Notebook move outcome could not be verified")
            return _text_response("❌ 移动结果未验证；请先检查目标笔记本，不要直接重试。")

    tool_functions.update(
        gemini_notebooks=gemini_notebooks,
        gemini_list_notebooks=gemini_list_notebooks,
        gemini_list_notebook_chats=gemini_list_notebook_chats,
    )
