"""Split manage tools: manage_account.py."""


from ..adapters import exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from collections.abc import Coroutine
from typing import Any, Callable, Literal, TypeVar
import logging

from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,
)
from ..services.compatibility import sanitized_error_code, sanitized_error_type
from gemini_web_core.services.history import (
    paginate_items,
)
from .annotations import (
    READ_ONLY_LOCAL,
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

AccountInventorySurface = Literal[
    "capabilities",
    "status",
    "features",
    "links",
    "usage",
    "library",
    "notebooks",
    "notebook_chats",
    "scheduled",
    "modes",
    "models",
]
ScheduledScope = Literal["active", "inactive", "all"]
UsageScope = Literal["quota", "model_state", "all"]

def _m():
    from . import manage as _manage
    return _manage

def _register_account_probe_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_inspect_account", READS_PRIVATE_REMOTE)
    async def gemini_inspect_account(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """检查当前 Gemini 账号可用能力和 Web RPC 状态。"""
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_inspect_account")) is not None:
            return init_err

        try:
            sanitized = await _m().inspect_account_status_compat(client)
            if sanitized is None:
                return [TextContent(type="text", text="❌ 当前 gemini-webapi 不支持 inspect_account_status。")]
            if response_format == "json":
                return _m()._json_response(sanitized)

            summary = sanitized.get("summary", {})
            lines = ["## Gemini 账号能力状态"]
            if summary:
                for key, value in summary.items():
                    lines.append(f"- {key}: {value}")
            rpc = sanitized.get("rpc", {})
            if rpc:
                lines.extend(["", "## Web RPC 探测"])
                for name, payload in rpc.items():
                    ok = "可用" if payload.get("ok") else "不可用"
                    status_code = payload.get("status_code")
                    reject_code = payload.get("reject_code")
                    suffix = f" HTTP {status_code}" if status_code else ""
                    if reject_code:
                        suffix += f" reject={reject_code}"
                    lines.append(f"- {name}: {ok}{suffix}")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"账号状态检查失败: {e}")
            return [TextContent(type="text", text=f"❌ 检查失败: {str(e)}")]

    @_tool("gemini_probe_web_features", READ_ONLY_REMOTE)
    async def gemini_probe_web_features(
        surface: FeatureSurface = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        探测新版 Gemini Web Pro 页面入口背后的只读 RPC 是否可达。

        这个工具只返回 HTTP/RPC 状态和 reject code，不返回响应正文或账号内容。
        """
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_probe_web_features")) is not None:
            return init_err

        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持底层 batch RPC 探测。")]

        selected = [
            probe
            for probe in _m().WEB_FEATURE_PROBES
            if surface == "all" or probe["surface"] == surface
        ]
        results = []
        for probe in selected:
            try:
                response = await client._batch_execute(
                    [_RawRPCData(probe["rpcid"], probe["payload"])],
                    source_path=probe["source_path"],
                    close_on_error=False,
                )
                summary = _m()._summarize_probe_response(response.text, probe["rpcid"])
                reject_code = summary.get("reject_code")
                ok = response.status_code == 200 and reject_code is None
                results.append(
                    {
                        "surface": probe["surface"],
                        "name": probe["name"],
                        "rpcid": probe["rpcid"],
                        "source_path": probe["source_path"],
                        "observed": probe["observed"],
                        "ok": ok,
                        "status_code": response.status_code,
                        **summary,
                    }
                )
            except Exception as e:
                results.append(
                    {
                        "surface": probe["surface"],
                        "name": probe["name"],
                        "rpcid": probe["rpcid"],
                        "source_path": probe["source_path"],
                        "observed": probe["observed"],
                        "ok": False,
                        "error_code": sanitized_error_code(e),
                        "error_type": sanitized_error_type(e),
                    }
                )

        payload = {
            "surface": surface,
            "count": len(results),
            "ok_count": sum(1 for item in results if item.get("ok")),
            "results": results,
            "note": "Probe output intentionally omits raw response bodies and account content.",
        }

        if response_format == "json":
            return _m()._json_response(payload)

        lines = [
            "## Gemini Web 功能探测",
            f"范围: {surface}",
            f"可用: {payload['ok_count']}/{payload['count']}",
        ]
        grouped: dict[str, list[dict]] = {}
        for item in results:
            grouped.setdefault(item["surface"], []).append(item)
        for group_name, items in grouped.items():
            lines.extend(["", f"### {group_name}"])
            for item in items:
                status = "可达" if item.get("ok") else "不可达"
                reject = item.get("reject_code")
                suffix = f", reject={reject}" if reject is not None else ""
                if item.get("error_code"):
                    suffix += f", error={item['error_code']} ({item.get('error_type', 'Exception')})"
                lines.append(f"- {item['name']} ({item['rpcid']}): {status}{suffix}")
        lines.append("\n说明: 输出已省略原始响应正文和账号内容。")
        return [TextContent(type="text", text="\n".join(lines))]
    tool_functions.update(
        gemini_inspect_account=gemini_inspect_account,
        gemini_probe_web_features=gemini_probe_web_features,
    )

def _register_manifest_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_get_web_capabilities", READ_ONLY_REMOTE)
    async def gemini_get_web_capabilities(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回基于 Gemini Web Pro 实测 UI 的模型、工具菜单、设置入口和 MCP 覆盖清单。

        这是只读静态清单；实时 RPC 可达性请配合 gemini_probe_web_features 使用。
        """
        payload = _m()._web_capabilities_payload()
        if response_format == "json":
            return _m()._json_response(payload)
        return [TextContent(type="text", text=_m()._format_web_capabilities_markdown(payload))]

    @_tool("gemini_get_tool_manifest", READ_ONLY_LOCAL)
    async def gemini_get_tool_manifest(
        scope: ManifestScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回面向 agent 的 Gemini MCP 工具清单，包含能力、隐私、分页和安全提示。

        这是静态只读清单，不访问账号内容。
        """
        payload = _m()._tool_manifest_payload(scope)
        if response_format == "json":
            return _m()._json_response(payload)
        return [TextContent(type="text", text=_m()._format_tool_manifest_markdown(payload))]
    tool_functions.update(
        gemini_get_web_capabilities=gemini_get_web_capabilities,
    )

def _register_account_inventory_tools(mcp: MCPServer, enabled_tool_names: set[str], tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]]) -> None:
    _tool = _m()._conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_account_inventory", READS_PRIVATE_REMOTE)
    async def gemini_account_inventory(
        surface: AccountInventorySurface = "capabilities",
        feature_surface: FeatureSurface = "all",
        usage_scope: UsageScope = "all",
        scheduled_scope: ScheduledScope = "all",
        notebook_action: NotebookAction = "list",
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        Read Gemini Web account inventory by surface.

        Supports capabilities, status, features, links, usage, library, notebooks, scheduled, modes, and models
        without mutating account data.
        """
        try:
            if surface == "capabilities":
                return await tool_functions["gemini_get_web_capabilities"](response_format=response_format)
            if surface == "status":
                return await tool_functions["gemini_inspect_account"](response_format=response_format)
            if surface == "features":
                return await tool_functions["gemini_probe_web_features"](surface=feature_surface, response_format=response_format)
            if surface == "links":
                return await tool_functions["gemini_list_public_links"](limit=limit, offset=offset, response_format=response_format)
            if surface == "usage":
                return await tool_functions["gemini_get_usage_limits"](scope=usage_scope, response_format=response_format)
            if surface == "library":
                return await tool_functions["gemini_list_library_capabilities"](limit=limit, offset=offset, response_format=response_format)
            if surface == "notebooks":
                return await tool_functions["gemini_notebooks"](
                    action=notebook_action,
                    notebook_id=notebook_id,
                    notebook_title=notebook_title,
                    limit=limit,
                    offset=offset,
                    locale=locale,
                    response_format=response_format,
                )
            if surface == "notebook_chats":
                return await tool_functions["gemini_notebooks"](
                    action="chats",
                    notebook_id=notebook_id,
                    notebook_title=notebook_title,
                    limit=limit,
                    offset=offset,
                    locale=locale,
                    response_format=response_format,
                )
            if surface == "scheduled":
                return await tool_functions["gemini_list_scheduled_actions"](
                    scope=scheduled_scope,
                    limit=limit,
                    offset=offset,
                    response_format=response_format,
                )
            if surface == "modes":
                return await tool_functions["gemini_get_tool_mode_status"](limit=limit, offset=offset, response_format=response_format)
            if surface == "models":
                return await tool_functions["gemini_list_models"]()
            return [TextContent(type="text", text=f"❌ 不支持的 account inventory surface: {surface}")]
        except Exception as e:
            return exception_text(e, logger=logger, operation="gemini_account_inventory")

    @_tool("gemini_list_public_links", READS_PRIVATE_REMOTE)
    async def gemini_list_public_links(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web “你的公开链接”页面返回的公开链接条目。"""
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_list_public_links")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持公开链接 RPC。")]

        try:
            probe = _m()._get_probe("sharing", "public_links_index")
            response = await _m()._execute_observed_rpc(client, probe)
            bodies = _m()._extract_rpc_bodies(response.text, probe["rpcid"])
            entries = bodies[0] if bodies and isinstance(bodies[0], list) else []
            parsed_links = [_m()._parse_public_link_entry(item) for item in entries]
            links, page_info = paginate_items(parsed_links, limit, offset)
            payload = {
                **page_info,
                "items": links,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            if response_format == "json":
                return _m()._json_response(payload)

            if not links:
                return [TextContent(type="text", text="暂无公开链接。")]
            lines = [
                "## Gemini 公开链接",
                f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}",
            ]
            for idx, link in enumerate(links, payload["offset"] + 1):
                title = link.get("title") or "(untitled)"
                disabled = "禁用" if link.get("disabled") else "启用"
                url = link.get("url") or "(no url)"
                lines.append(f"{idx}. {title} [{disabled}]\n   ID: {link.get('id', '')}\n   URL: {url}")
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"公开链接列表读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取公开链接失败: {str(e)}")]

    @_tool("gemini_get_usage_limits", READS_PRIVATE_REMOTE)
    async def gemini_get_usage_limits(
        scope: UsageScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """读取 Gemini Web 用量限额页面返回的限额/模型状态结构。"""
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_get_usage_limits")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持用量限额 RPC。")]

        probe_names = []
        if scope in {"quota", "all"}:
            probe_names.append("usage_quota")
        if scope in {"model_state", "all"}:
            probe_names.append("usage_model_state")

        results: list[dict[str, Any]] = []
        try:
            for name in probe_names:
                probe = _m()._get_probe("usage", name)
                response = await _m()._execute_observed_rpc(client, probe)
                bodies = _m()._extract_rpc_bodies(response.text, probe["rpcid"])
                entries: list[dict[str, Any]] = []
                if bodies and isinstance(bodies[0], list) and bodies[0]:
                    first = bodies[0][0]
                    if isinstance(first, list):
                        entries = [_m()._parse_usage_entry(item) for item in first]
                results.append(
                    {
                        "name": name,
                        "source_rpc": probe["rpcid"],
                        "observed": probe["observed"],
                        "entries": entries,
                    }
                )

            usage_info: dict[str, Any] | None = None
            try:
                from gemini_web_core.services.quota import format_quota_markdown, parse_usage_info_bodies
                from gemini_webapi.constants import GRPC
                from gemini_webapi.types import RPCData

                usage_resp = await client._batch_execute(
                    [RPCData(rpcid=GRPC.GET_USAGE_INFO, payload="[]")],
                    source_path="/usage",
                )
                usage_bodies = list(client._parse_rpc_results(usage_resp.text, GRPC.GET_USAGE_INFO))
                usage_info = parse_usage_info_bodies(usage_bodies)
            except Exception:
                usage_info = None

            payload: dict[str, Any] = {"scope": scope, "count": len(results), "results": results}
            if usage_info is not None:
                payload["usage_info"] = usage_info
            if response_format == "json":
                return _m()._json_response(payload)

            lines = ["## Gemini 用量限额", f"范围: {scope}"]
            if usage_info is not None:
                lines.extend(["", format_quota_markdown(usage_info)])
            for result in results:
                lines.extend(["", f"### {result['name']}"])
                if not result["entries"]:
                    lines.append("- 暂无条目")
                    continue
                for item in result["entries"]:
                    reset = f", reset={item['reset_time']}" if item.get("reset_time") else ""
                    lines.append(
                        "- key={key}, status={status}, tier={tier}, limit={limit}, remaining={remaining}{reset}".format(
                            key=item.get("key"),
                            status=item.get("status"),
                            tier=item.get("tier"),
                            limit=item.get("limit_value"),
                            remaining=item.get("remaining_value"),
                            reset=reset,
                        )
                    )
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"用量限额读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取用量限额失败: {str(e)}")]

    @_tool("gemini_list_library_capabilities", READ_ONLY_REMOTE)
    async def gemini_list_library_capabilities(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web Library 页面暴露的本地化能力/模板条目。"""
        client = _m().get_gemini_client()
        if (init_err := await _m()._ensure_manage_client("gemini_list_library_capabilities")) is not None:
            return init_err
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="❌ 当前客户端不支持 Library RPC。")]

        try:
            probe = _m()._get_probe("library", "library_locale_capabilities")
            response = await _m()._execute_observed_rpc(client, probe)
            bodies = _m()._extract_rpc_bodies(response.text, probe["rpcid"])
            entries = []
            if bodies and isinstance(bodies[0], list) and bodies[0]:
                first = bodies[0][0]
                if isinstance(first, list):
                    entries = [_m()._parse_library_capability(item) for item in first]
            page, page_info = paginate_items(entries, limit, offset)
            payload = {
                **page_info,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            if response_format == "json":
                return _m()._json_response(payload)

            if not page:
                return [TextContent(type="text", text="暂无 Library 能力条目。")]
            lines = [
                "## Gemini Library 能力",
                f"共 {payload['total_count']} 条；当前 offset={payload['offset']} count={payload['count']}",
            ]
            for idx, item in enumerate(page, payload["offset"] + 1):
                aliases = ", ".join(item.get("aliases", []))
                details = f"\n   {item['details']}" if item.get("details") else ""
                lines.append(f"{idx}. {item.get('name') or aliases}\n   {item.get('description', '')}{details}")
            if payload["has_more"]:
                lines.append(f"\n下一页: offset={payload['next_offset']}")
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            logger.error(f"Library 能力读取失败: {e}")
            return [TextContent(type="text", text=f"❌ 读取 Library 能力失败: {str(e)}")]
    tool_functions.update(
        gemini_list_public_links=gemini_list_public_links,
        gemini_get_usage_limits=gemini_get_usage_limits,
        gemini_list_library_capabilities=gemini_list_library_capabilities,
    )
