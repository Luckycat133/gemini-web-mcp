"""Split manage tools: manage_schedules.py."""


from ..adapters import domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, TypeVar
import logging

from ..domain import DomainErrorCode, DomainResult
from gemini_web_core.services.history import (
    paginate_items,
)
from ..services.scheduled import (
    create_daily_action as create_daily_action_service,
    delete_action as delete_action_service,
)
from .annotations import (
    DESTRUCTIVE_REMOTE,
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

ScheduledScope = Literal["active", "inactive", "all"]

def _m():
    from . import manage as _manage
    return _manage

def _register_scheduled_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_scheduled_actions", READS_PRIVATE_REMOTE)
    async def gemini_list_scheduled_actions(
        scope: ScheduledScope = "all",
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """列出 Gemini Web 定时操作页面返回的定时任务条目。只读，不创建/修改/删除任务。"""
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_list_scheduled_actions")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持定时操作 RPC。")]

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        try:
            entries, diagnostic = await _m()._fetch_scheduled_registry(client, safe_chars)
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
            if response_format == "json":
                return _m()._json_response(payload)

            lines = ["## Gemini 定时操作", f"范围: {scope}"]
            lines.extend(["", f"### {result['name']}"])
            if not result["items"]:
                lines.append("- 暂无条目")
                if diagnostic.get("empty_hint"):
                    lines.append(f"- 诊断: {diagnostic['empty_hint']}")
            for item in result["items"]:
                enabled = item.get("enabled")
                enabled_text = "enabled" if enabled is True else "disabled" if enabled is False else "unknown"
                label = f", label={item['schedule_label']}" if item.get("schedule_label") else ""
                hour_text = f", hour={item['hour']}" if item.get("hour") is not None else ""
                timezone_text = f", timezone={item['timezone_name']}" if item.get("timezone_name") else ""
                lines.append(
                    f"- {item.get('title') or '(untitled)'} ({item.get('id', '')}) [{enabled_text}]{label}{hour_text}{timezone_text}"
                )
            if result["has_more"] and result.get("next_offset") is not None:
                lines.append(f"- 下一页: offset={result['next_offset']}")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"定时操作读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取定时操作失败: {str(e)}")]

    @_tool("gemini_get_scheduled_action", READS_PRIVATE_REMOTE)
    async def gemini_get_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """按 id 读取单个 Gemini Web 定时操作。只读，不修改任务状态。"""
        clean_id = action_id.strip()
        if not clean_id:
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "action_id 不能为空。"), "❌ action_id 不能为空。")

        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_get_scheduled_action")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持定时操作 RPC。")]

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        try:
            item, diagnostic = await _m()._fetch_scheduled_task_by_id(client, clean_id, safe_chars)
            payload = {
                "ok": item is not None,
                "id": clean_id,
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                "diagnostic": diagnostic,
                "item": item,
            }
            if response_format == "json":
                return _m()._json_response(payload)

            if not item:
                hint = f" {diagnostic['empty_hint']}" if diagnostic.get("empty_hint") else ""
                return [TextContent(type="text", text=f"未读取到定时操作: {clean_id}.{hint}")]
            enabled = item.get("enabled")
            enabled_text = "enabled" if enabled is True else "disabled" if enabled is False else "unknown"
            label = f"\n计划: {item['schedule_label']}" if item.get("schedule_label") else ""
            hour_text = f"\n小时: {item['hour']}" if item.get("hour") is not None else ""
            timezone_text = f"\n时区: {item['timezone_name']}" if item.get("timezone_name") else ""
            return [
                TextContent(
                    type="text",
                    text=(
                        f"## Gemini 定时操作\n"
                        f"ID: {item.get('id', clean_id)}\n"
                        f"标题: {item.get('title') or '(untitled)'}\n"
                        f"状态: {enabled_text}{label}{hour_text}{timezone_text}"
                    ),
                )
            ]
        except Exception as e:
            logger.error(f"定时操作按 ID 读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取定时操作失败: {str(e)}")]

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
            return [TextContent(type="text", text="❌ title 不能为空。")]
        if not clean_instructions:
            return [TextContent(type="text", text="❌ instructions 不能为空。")]
        if hour < 0 or hour > 23:
            return [TextContent(type="text", text="❌ hour 必须在 0 到 23 之间。")]
        if not clean_timezone:
            return [TextContent(type="text", text="❌ timezone_name 不能为空。")]

        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_create_scheduled_action")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        owner = current_owner
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持定时操作 RPC。")]

        try:
            payload = await create_daily_action_service(
                client,
                title=clean_title,
                instructions=clean_instructions,
                hour=hour,
                timezone_name=clean_timezone,
                locale=clean_locale,
                max_chars=400,
                fetch_registry=_m()._fetch_scheduled_registry,
                fetch_by_id=_m()._fetch_scheduled_task_by_id,
                extract_bodies=_m()._extract_rpc_bodies,
                parse_create=_m()._parse_scheduled_action_create_body,
                payload_builder=_m()._scheduled_daily_payload,
                expected_account=owner,
            )
            if response_format == "json":
                return _m()._json_response(payload)

            if payload["ok"]:
                label = f" ({payload['schedule_label']})" if payload.get("schedule_label") else ""
                if payload["visible_in_registry"]:
                    return [TextContent(type="text", text=f"✅ 已创建 Gemini 定时操作: {payload['title']} [{payload['id']}]{label}")]
                if payload["readable_by_id_after_create"]:
                    return [TextContent(
                        type="text",
                        text=(
                            f"✅ 已创建 Gemini 定时操作: {payload['title']} [{payload['id']}]{label}；"
                            "按 ID 可读取，但当前 registry 未显示，请核对 Gemini 账号/profile 上下文。"
                        ),
                    )]
                return [TextContent(
                    type="text",
                    text=(
                        f"⚠️ 创建请求返回定时操作 ID {payload['id']}，但读回尚未证实创建；"
                        f"校验状态: {payload['verification_status']}。"
                        "请用 gemini_list_scheduled_actions 核对 cookie/session 的账号上下文。"
                    ),
                )]
            return [
                TextContent(
                    type="text",
                    text=(
                        "⚠️ 创建请求未获确认；"
                        + ("未在响应中解析到定时操作 id。" if not payload["id"] else f"响应中返回 ID {payload['id']}。")
                        + "请用 gemini_list_scheduled_actions 核对。"
                    ),
                )
            ]
        except PermissionError:
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        except Exception:
            logger.warning("Scheduled action creation outcome could not be verified")
            return [TextContent(type="text", text="❌ 创建结果未验证，请先检查计划列表，不要直接重试。")]

    @_tool("gemini_delete_scheduled_action", DESTRUCTIVE_REMOTE)
    async def gemini_delete_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """按 id 删除 Gemini Web 定时操作。不会删除由该定时操作产生的历史对话。"""
        clean_id = action_id.strip()
        if not clean_id:
            return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "action_id 不能为空。"), "❌ action_id 不能为空。")

        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_delete_scheduled_action")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        owner = current_owner
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持定时操作 RPC。")]

        try:
            payload = await delete_action_service(
                client,
                action_id=clean_id,
                max_chars=400,
                fetch_registry=_m()._fetch_scheduled_registry,
                fetch_by_id=_m()._fetch_scheduled_task_by_id,
                extract_bodies=_m()._extract_rpc_bodies,
                expected_account=owner,
            )
            if response_format == "json":
                return _m()._json_response(payload)

            if payload["ok"]:
                if payload["deleted_by_id_after_delete"] is True:
                    return [TextContent(type="text", text=f"✅ 已删除 Gemini 定时操作: {clean_id}；按 ID 校验状态为 deleted。")]
                if payload["verification_status"] == "not_visible_not_readable_by_id":
                    return [TextContent(type="text", text=f"✅ 已删除 Gemini 定时操作: {clean_id}；列表和按 ID 读回均未找到。")]
                if payload["readable_by_id_after_delete"] is True:
                    return [
                        TextContent(
                            type="text",
                            text=(
                                f"⚠️ 删除 RPC 已被 Gemini 接受: {clean_id}；"
                                f"但按 ID 仍可读取，校验状态: {payload['verification_status']}。请在 Gemini UI 中核对。"
                            ),
                        )
                    ]
                if payload["verification_status"] in {"registry_empty_unverified", "registry_empty_not_readable_by_id"}:
                    return [TextContent(type="text", text=f"⚠️ 删除请求已被 Gemini 接受: {clean_id}；当前 registry 为空，按 ID 校验状态: {payload['verification_status']}。")]
                return [TextContent(type="text", text=f"⚠️ 删除请求已被 Gemini 接受: {clean_id}；校验状态: {payload['verification_status']}")]
            return [TextContent(type="text", text=f"⚠️ 删除请求已发送，但响应无法确认: {clean_id}；校验状态: {payload['verification_status']}")]
        except PermissionError:
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        except Exception:
            logger.warning("Scheduled action deletion outcome could not be verified")
            return [TextContent(type="text", text="❌ 删除结果未验证，请先检查计划状态，不要直接重试。")]
    tool_functions.update(
        gemini_list_scheduled_actions=gemini_list_scheduled_actions,
    )
