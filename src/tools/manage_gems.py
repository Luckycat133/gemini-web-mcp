"""Split manage tools: manage_gems.py."""


from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, Optional, TypeVar
import logging

from gemini_web_core.client_manager import ClientRateLimited
from ..domain import DomainErrorCode, DomainResult
from ..services.gems import (
    GemMutationNotVerified,
    create_gem as create_gem_service,
    delete_gem as delete_gem_service,
    update_gem as update_gem_service,
)
from gemini_web_core.services.history import (
    paginate_items,
)
from .annotations import (
    DESTRUCTIVE_REMOTE,
    READ_ONLY_REMOTE,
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

from .manage_common import _ensure_client, _json_reply, _m  # noqa: E402

def _register_tool_mode_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_get_tool_mode_status", READ_ONLY_REMOTE)
    async def gemini_get_tool_mode_status(
        limit: int = 50,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        读取 Gemini Web 工具/模式状态枚举。

        返回 mode_id、available、quota/state 等结构化字段；这些数字枚举来自 Web RPC，
        部分语义尚未稳定命名，因此不会伪装成完整模式 CRUD。
        """
        client = _m().get_gemini_client()
        if (init_err := await _ensure_client("gemini_get_tool_mode_status")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持工具模式状态 RPC。")]

        try:
            probe = _m()._get_probe("tool_modes", "tool_mode_status")
            response = await _m()._execute_observed_rpc(client, probe)
            bodies = _m()._extract_rpc_bodies(response.text, probe["rpcid"])
            body = bodies[0] if bodies else []
            entries = []
            leading_enabled = None
            if isinstance(body, list):
                leading_enabled = body[0] if body and isinstance(body[0], bool) else None
                if len(body) > 1 and isinstance(body[1], list):
                    entries = [_m()._parse_tool_mode_entry(item) for item in body[1]]
            page, page_info = paginate_items(entries, limit, offset, max_limit=100)

            payload = {
                **page_info,
                "leading_enabled": leading_enabled,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
                "note": "mode_id semantics are Web-internal and may drift; use this as a read-only availability/status surface.",
            }
            if response_format == "json":
                return _json_reply(payload)

            if not page:
                return [TextContent(type="text", text="暂无工具模式状态条目。")]
            lines = [
                "## Gemini 工具/模式状态",
                f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}；leading_enabled={leading_enabled}",
            ]
            for item in page:
                lines.append(
                    "- mode_id={mode_id}, available={available}, quota={quota}, used={used}, state={state}".format(
                        mode_id=item.get("mode_id"),
                        available=item.get("available"),
                        quota=item.get("quota_value"),
                        used=item.get("used_value"),
                        state=item.get("state"),
                    )
                )
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            lines.append("\n说明: mode_id 是 Gemini Web 内部枚举，语义可能漂移。")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"工具模式状态读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取工具模式状态失败: {str(e)}")]
    tool_functions.update(
        gemini_get_tool_mode_status=gemini_get_tool_mode_status,
    )

def _register_model_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_models", READS_PRIVATE_REMOTE)
    async def gemini_list_models() -> list[TextContent]:
        """列出所有可用模型及其说明"""
        aliases = """🤖 Gemini Web 模型目录:

1. helium → gemini-4-helium (4 Helium, 默认; 兼容旧别名 hydrogen)
   - 日常对话、网页检索、多模态理解与分析

2. neon → gemini-neon (4 Neon)
   - 更深入的分析与复杂推理

3. carbon → gemini-carbon (4 Carbon)
   - 代码与高复杂度工程工作（已退役的 argon 别名自动迁移至 carbon）

4. auto → gemini-自动
   - 由 Gemini Web 自动匹配响应模型

5. thinking_level 思考强度: low / medium (默认) / high

多模态与异步工具:
- `ask-gemini` (对话与图像/文件/URL 多模态分析)、`generate-image`、`generate-video`、`generate-music`、`run-research`、`run-task`、`get-operation`、`check-quota`

---

运行时模型:
"""
        try:
            client = _m().get_gemini_client()
            await _m().initialize_client()
            models = client.list_models() if hasattr(client, "list_models") else None
        except Exception as e:
            logger.warning(f"运行时模型发现失败: {e}")
            models = None

        if not models:
            return [
                TextContent(
                    type="text",
                    text=aliases + "- 暂无运行时模型注册表；请确认 Cookie 和账户状态后重试。",
                )
            ]

        model_lines = [aliases]
        for model in models:
            display_name = getattr(model, "display_name", "") or "Unnamed"
            model_name = getattr(model, "model_name", "") or "unknown"
            available = "可用" if getattr(model, "is_available", True) else "不可用"
            description = getattr(model, "description", "") or "无描述"
            model_lines.append(f"- {display_name}: {model_name} ({available})\n  {description}")
        return [TextContent(type="text", text="\n".join(model_lines))]
    tool_functions.update(
        gemini_list_models=gemini_list_models,
    )

def _register_gem_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_manage_gems", DESTRUCTIVE_REMOTE)
    async def gemini_manage_gems(
        action: Literal["list", "create", "update", "delete"],
        gem_id: Optional[str] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        instructions: Optional[str] = None,
    ) -> list[TextContent]:
        """
        管理用户自建 Gemini Gems。list 只返回自建 Gem 元数据，不含预置项或指令正文。
        创建、修改和删除只有独立读回核验后才报告成功。
        
        参数:
        - action: list, create, update, delete
        - gem_id: 需要时指定 Gem ID
        - name: 创建/更新时 Gem 名称
        - description: 创建/更新时描述
        - instructions: 创建/更新时系统指令
        """
        owner = _m().current_account_key()
        client = _m().get_gemini_client()
        if (init_err := await _ensure_client("gemini_manage_gems")) is not None:
            return init_err
        current_owner = _m().current_account_key()
        if not current_owner or (owner and current_owner != owner):
            return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                               "Gemini account changed or is unavailable.")
        owner = current_owner

        try:
            if action == "list":
                gems = await _m().read_custom_gems(client)
                if _m().current_account_key() != owner:
                    raise PermissionError
                if not gems:
                    return [TextContent(type="text", text="暂无保存的 Gems。")]

                gem_list = ["## 💎 Gems 列表"]
                for i, gem in enumerate(_m()._iter_gem_values(gems), 1):
                    gem_name = getattr(gem, "name", "Untitled")
                    gem_id_val = getattr(gem, "id", "")
                    gem_desc = getattr(gem, "description", "")[:30]
                    gem_list.append(f"{i}. {gem_name} (ID: {gem_id_val})\n   {gem_desc}")
                
                return [TextContent(type="text", text="\n".join(gem_list))]

            elif action == "create":
                if not name:
                    return [TextContent(type="text", text="❌ 创建 Gem 需要提供名称。")]
                payload = await create_gem_service(
                    client,
                    name=name,
                    description=description,
                    instructions=instructions or "",
                    expected_account=owner,
                )
                return [TextContent(
                    type="text",
                    text=(
                        f"✅ Gem 创建成功！\nID: {payload['id']}\n名称: {name}\n"
                        f"读回校验: {payload['verification_status']}"
                    ),
                )]

            elif action == "update":
                if not gem_id:
                    return [TextContent(type="text", text="❌ 更新 Gem 需要提供 gem_id。")]
                payload = await update_gem_service(
                    client,
                    gem_id=gem_id,
                    name=name,
                    description=description,
                    instructions=instructions,
                    expected_account=owner,
                )
                if payload.get("verification_status") == "target_not_found":
                    return [
                        TextContent(
                            type="text",
                            text="❌ 局部更新 Gem 前需要读取现有 Gem，但未找到该 gem_id。请提供完整 name、instructions 和 description 后重试。",
                        )
                    ]
                if not payload.get("ok"):
                    missing_fields = payload.get("missing_fields", [])
                    return [TextContent(type="text", text=f"❌ 局部更新 Gem 缺少现有字段: {', '.join(missing_fields)}。请显式提供这些字段后重试。")]
                return [TextContent(type="text", text=f"✅ Gem {gem_id} 更新成功。读回校验: {payload['verification_status']}")]

            elif action == "delete":
                if not gem_id:
                    return [TextContent(type="text", text="❌ 删除 Gem 需要提供 gem_id。")]
                payload = await delete_gem_service(client, gem_id=gem_id, expected_account=owner)
                return [TextContent(type="text", text=f"✅ Gem {gem_id} 删除成功。读回校验: {payload['verification_status']}")]

            return [TextContent(type="text", text="❌ 无效的 action。")]

        except ClientRateLimited as e:
            return exception_text(e, logger=logger, operation="gemini_manage_gems")
        except Exception as e:
            if _m().current_account_key() != owner or isinstance(e, PermissionError):
                return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable."),
                                   "Gemini account changed or is unavailable.")
            logger.warning("Gem operation could not be verified: %s", type(e).__name__)
            if action in {"create", "update"}:
                from gemini_webapi.exceptions import APIError

                if isinstance(e, APIError):
                    return domain_text(
                        DomainResult.failure(
                            DomainErrorCode.CAPABILITY_UNAVAILABLE,
                            (
                                "Custom Gem creation/editing has been migrated to Gemini Skills on this Gemini 4 account. "
                                "Existing Gems remain usable via gem_id; create or edit custom instructions with "
                                "gemini-web-cli skills create."
                            ),
                            suggested_action=(
                                "Use gemini-web-cli skills create to create custom instructions, "
                                "or gemini-web-cli gems list + gemini_ask(gem_id=...) for existing Gems."
                            ),
                        ),
                        "❌ 当前 Gemini 4 账号已将新建/编辑 Gem 迁移至 Gemini Skills；"
                        "已有 Gem 仍可通过 gem_id 调用，新建自定义指令请使用 gemini-web-cli skills create。",
                    )
            if isinstance(e, GemMutationNotVerified) or (type(e) is ValueError and str(e) in {
                "Gem name must not be empty.", "Gem name must not be blank when provided.", "Gem ID must not be empty.",
            }):
                return [TextContent(type="text", text=f"❌ 失败: {str(e)}")]
            return [TextContent(type="text", text="❌ Gem 操作结果未验证；请先检查列表，不要直接重试。")]


def __getattr__(name: str) -> Any:
    if name == "APIError":
        from gemini_webapi.exceptions import APIError

        globals()["APIError"] = APIError
        return APIError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
