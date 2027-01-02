"""Split manage tools: manage_account.py."""

from collections.abc import Coroutine
import logging
from typing import Any, Callable, Literal, TypeVar

from gemini_web_core.services.history import paginate_items

from ..adapters import exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..services.compatibility import (
    sanitized_error_code as sanitized_error_code,
    sanitized_error_type as sanitized_error_type,
)
from .annotations import (
    READ_ONLY_LOCAL as READ_ONLY_LOCAL,
    READ_ONLY_REMOTE,
    READS_PRIVATE_REMOTE,
)
from .manage_account_probes import (  # noqa: F401
    FeatureSurface as FeatureSurface,
    ManifestScope as ManifestScope,
    ResponseFormat as ResponseFormat,
    _register_account_probe_tools as _register_account_probe_tools,
    _register_manifest_tools as _register_manifest_tools,
)
from .manage_common import _ensure_client, _json_reply, _m
from .manage_extended import handle_extended_inventory_surface

# TypeVar for the @_tool decorator: preserves the wrapped function's declared
# signature so in-process callers retain the annotated return type.
_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)

HistoryAction = Literal["list", "scan", "search", "remote_search", "read", "export"]
NotebookAction = Literal["list", "chats"]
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
    "devices",
    "storage_quota",
    "custom_mcp_servers",
    "artifact_versions",
    "artifact_version",
]
ScheduledScope = Literal["active", "inactive", "all"]
UsageScope = Literal["quota", "model_state", "all"]


def _register_account_inventory_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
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
        artifact_id: str = "",
        version_id: str = "",
        page_token: str = "",
        include_inactive: bool = True,
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        Read Gemini Web account inventory by surface.

        Supports capabilities, status, features, links, usage, library, notebooks, scheduled, modes, models,
        devices, storage_quota, custom_mcp_servers, artifact_versions, and artifact_version
        without mutating account data.
        """
        try:
            extended = await handle_extended_inventory_surface(
                surface,
                artifact_id=artifact_id,
                version_id=version_id,
                limit=limit,
                page_token=page_token,
                include_inactive=include_inactive,
                response_format=response_format,
            )
            if extended is not None:
                return extended
            if surface == "capabilities":
                return await tool_functions["gemini_get_web_capabilities"](response_format=response_format)
            if surface == "status":
                return await tool_functions["gemini_inspect_account"](response_format=response_format)
            if surface == "features":
                return await tool_functions["gemini_probe_web_features"](
                    surface=feature_surface,
                    response_format=response_format,
                )
            if surface == "links":
                return await tool_functions["gemini_list_public_links"](
                    limit=limit,
                    offset=offset,
                    response_format=response_format,
                )
            if surface == "usage":
                return await tool_functions["gemini_get_usage_limits"](
                    scope=usage_scope,
                    response_format=response_format,
                )
            if surface == "library":
                return await tool_functions["gemini_list_library_capabilities"](
                    limit=limit,
                    offset=offset,
                    response_format=response_format,
                )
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
                return await tool_functions["gemini_get_tool_mode_status"](
                    limit=limit,
                    offset=offset,
                    response_format=response_format,
                )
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
        if (init_err := await _ensure_client("gemini_list_public_links")) is not None:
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
                return _json_reply(payload)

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
        if (init_err := await _ensure_client("gemini_get_usage_limits")) is not None:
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
                return _json_reply(payload)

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
        if (init_err := await _ensure_client("gemini_list_library_capabilities")) is not None:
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
                return _json_reply(payload)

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
