"""Scheduled-action RPC helpers and MCP tool registrations."""

from __future__ import annotations

from typing import Any

from ..adapters.mcp_sdk import MCPServer, TextContent
from ..infrastructure.rpc_contracts import RawRPCData as _RawRPCData, get_contract
from ..infrastructure.rpc_parsers import (
    extract_rpc_bodies as extract_registered_rpc_bodies,
    parse_scheduled_action_create_body as parse_registered_scheduled_create,
    parse_scheduled_action_task_entry as parse_registered_scheduled_task,
    scheduled_entry_from_body,
)
from ..services.history import paginate_items
from ..services.scheduled import (
    create_daily_action as create_daily_action_service,
    delete_action as delete_action_service,
    scheduled_daily_payload as registered_scheduled_daily_payload,
)
from .annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE, READS_PRIVATE_REMOTE
from .manage_formatters import (
    format_scheduled_create_text,
    format_scheduled_delete_text,
    format_scheduled_get_markdown,
    format_scheduled_list_markdown,
)
from .manage_types import (
    ResponseFormat,
    ScheduledScope,
    ToolFunctionsMap,
    _active_account_key,
    _auth_failure_response,
    _client_rpc_context_diagnostic,
    _conditional_tool_decorator,
    _execute_observed_rpc,
    _get_probe,
    _invalid_arg_response,
    _json_or_markdown,
    _logged_manage_error,
    _manage_sym,
    _prepare_fenced_manage_client,
    _prepare_manage_client,
    _text_response,
    logger,
)

_get_scheduled_task_entry_from_body = scheduled_entry_from_body


async def _fetch_scheduled_registry(client: Any, max_chars: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    probe_fn = _manage_sym("_get_probe", _get_probe)
    exec_fn = _manage_sym("_execute_observed_rpc", _execute_observed_rpc)
    extract_fn = _manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies)
    parse_fn = _manage_sym("_parse_scheduled_action_task_entry", parse_registered_scheduled_task)

    probe = probe_fn("scheduled", "scheduled_actions_registry")
    response = await exec_fn(client, probe)
    bodies = extract_fn(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    entries = [parse_fn(item, max_chars) for item in raw_entries]
    diagnostic = {
        "source_rpc": probe["rpcid"],
        "observed": probe["observed"],
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_entry_count": len(raw_entries),
        **_client_rpc_context_diagnostic(client),
    }
    if not entries:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session returned an empty scheduled-actions registry. "
            "If the Gemini Web UI shows scheduled actions, refresh cookies from the same signed-in "
            "Chrome profile or check Google multi-account context."
        )
    return entries, diagnostic


async def _fetch_scheduled_task_by_id(
    client: Any,
    action_id: str,
    max_chars: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    extract_fn = _manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies)
    parse_fn = _manage_sym("_parse_scheduled_action_task_entry", parse_registered_scheduled_task)
    entry_fn = _manage_sym("_get_scheduled_task_entry_from_body", _get_scheduled_task_entry_from_body)

    contract = get_contract("scheduled.get")
    response = await client._batch_execute(
        [_RawRPCData(contract.rpc_id, contract.build_payload(action_id=action_id))],
        source_path=contract.source_path,
        close_on_error=False,
    )
    bodies = extract_fn(response.text, contract.rpc_id)
    body = bodies[0] if bodies else []
    raw_entry = entry_fn(body)
    entry = parse_fn(raw_entry, max_chars) if raw_entry is not None else None
    matched_task = bool(entry and entry.get("id") == action_id)
    diagnostic = {
        "source_rpc": contract.rpc_id",
        "contract_key": contract.key,
        "observed": contract.observed,
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_body_type": type(body).__name__,
        "raw_top_level_count": len(body) if isinstance(body, list) else None,
        "matched_task": matched_task,
        **_client_rpc_context_diagnostic(client),
    }
    if entry and not matched_task:
        diagnostic["returned_id"] = entry.get("id", "")
    if not matched_task:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session did not return this scheduled action by id. "
            "Check that the id belongs to the same Gemini account/profile context."
        )
    return (entry if matched_task else None), diagnostic


def _register_scheduled_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_scheduled_actions", READS_PRIVATE_REMOTE)
    async def gemini_list_scheduled_actions(
        scope: ScheduledScope = "all",
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """列出 Gemini Web 定时操作页面返回的定时任务条目。只读，不创建/修改/删除任务。"""
        client, err = await _prepare_manage_client(
            "gemini_list_scheduled_actions",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        fetch_reg_fn = _manage_sym("_fetch_scheduled_registry", _fetch_scheduled_registry)
        try:
            entries, diagnostic = await fetch_reg_fn(client, safe_chars)
            if scope == "active":
                entries = [item for item in entries if item.get("enabled") is True]
            elif scope == "inactive":
                entries = [item for item in entries if item.get("enabled") is False]

            page, page_info = paginate_items(entries, limit, offset)
            result = {
                "name": "scheduled_actions_registry",
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                **page_info,
                "diagnostic": diagnostic,
                "items": page,
            }
            payload = {"scope": scope, "count": 1, "results": [result]}
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_scheduled_list_markdown(scope, result, diagnostic),
            )
        except Exception as e:
            return _logged_manage_error("定时操作读取失败", "❌ 读取定时操作失败", e)

    @_tool("gemini_get_scheduled_action", READS_PRIVATE_REMOTE)
    async def gemini_get_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """按 id 读取单个 Gemini Web 定时操作。只读，不修改任务状态。"""
        clean_id = action_id.strip()
        if not clean_id:
            return _invalid_arg_response("action_id 不能为空。", "❌ action_id 不能为空。")

        client, err = await _prepare_manage_client(
            "gemini_get_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        fetch_by_id_fn = _manage_sym("_fetch_scheduled_task_by_id", _fetch_scheduled_task_by_id)
        try:
            item, diagnostic = await fetch_by_id_fn(client, clean_id, safe_chars)
            payload = {
                "ok": item is not None,
                "id": clean_id,
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                "diagnostic": diagnostic,
                "item": item,
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_scheduled_get_markdown(clean_id, item, diagnostic),
            )
        except Exception as e:
            return _logged_manage_error("定时操作按 ID 读取失败", "❌ 读取定时操作失败", e)

    @_tool("gemini_create_scheduled_action", MUTATES_REMOTE)
    async def gemini_create_scheduled_action(
        title: str,
        instructions: str,
        hour: int = 9,
        timezone_name: str = "Asia/Shanghai",
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        创建 Gemini Web 每日定时操作。

        目前只开放已验证的 daily schedule 契约：每天在指定小时触发。edit/toggle/weekly
        等变体等待稳定 RPC 证据后再开放。
        """
        clean_title = title.strip()
        clean_instructions = instructions.strip()
        clean_timezone = timezone_name.strip()
        clean_locale = locale.strip() or "zh-CN"
        if not clean_title:
            return _text_response("❌ title 不能为空。")
        if not clean_instructions:
            return _text_response("❌ instructions 不能为空。")
        if hour < 0 or hour > 23:
            return _text_response("❌ hour 必须在 0 到 23 之间。")
        if not clean_timezone:
            return _text_response("❌ timezone_name 不能为空。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_create_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await create_daily_action_service(
                client,
                title=clean_title,
                instructions=clean_instructions,
                hour=hour,
                timezone_name=clean_timezone,
                locale=clean_locale,
                max_chars=400,
                fetch_registry=_manage_sym("_fetch_scheduled_registry", _fetch_scheduled_registry),
                fetch_by_id=_manage_sym("_fetch_scheduled_task_by_id", _fetch_scheduled_task_by_id),
                extract_bodies=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                parse_create=_manage_sym("_parse_scheduled_action_create_body", parse_registered_scheduled_create),
                payload_builder=_manage_sym("_scheduled_daily_payload", registered_scheduled_daily_payload),
                expected_account=owner,
                account_key_provider=_active_account_key,
            )
            return _json_or_markdown(payload, response_format, lambda: format_scheduled_create_text(payload))
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Scheduled action creation outcome could not be verified")
            return _text_response("❌ 创建结果未验证，请先检查计划列表，不要直接重试。")

    @_tool("gemini_delete_scheduled_action", DESTRUCTIVE_REMOTE)
    async def gemini_delete_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """按 id 删除 Gemini Web 定时操作。不会删除由该定时操作产生的历史对话。"""
        clean_id = action_id.strip()
        if not clean_id:
            return _invalid_arg_response("action_id 不能为空。", "❌ action_id 不能为空。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_delete_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await delete_action_service(
                client,
                action_id=clean_id,
                max_chars=400,
                fetch_registry=_manage_sym("_fetch_scheduled_registry", _fetch_scheduled_registry),
                fetch_by_id=_manage_sym("_fetch_scheduled_task_by_id", _fetch_scheduled_task_by_id),
                extract_bodies=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                expected_account=owner,
                account_key_provider=_active_account_key,
            )
            return _json_or_markdown(payload, response_format, lambda: format_scheduled_delete_text(clean_id, payload))
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Scheduled action deletion outcome could not be verified")
            return _text_response("❌ 删除结果未验证，请先检查计划状态，不要直接重试。")

    tool_functions.update(
        gemini_list_scheduled_actions=gemini_list_scheduled_actions,
    )
