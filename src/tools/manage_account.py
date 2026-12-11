"""Account inspection, probes, manifest, usage, models, and custom Gem MCP tools."""

from __future__ import annotations

from typing import Any, Callable, Literal, Optional

from gemini_webapi.exceptions import APIError

from ..adapters import domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..client_manager import ClientRateLimited
from ..client_wrapper import get_gemini_client, initialize_client
from ..domain import DomainErrorCode, DomainResult
from ..infrastructure.rpc_parsers import (
    extract_rpc_bodies as extract_registered_rpc_bodies,
    parse_library_capability as parse_registered_library_capability,
    parse_public_link_entry as parse_registered_public_link_entry,
    parse_tool_mode_entry as parse_registered_tool_mode,
    parse_usage_entry as parse_registered_usage,
    summarize_rpc_response as summarize_registered_rpc_response,
)
from ..services.account import (
    fetch_library_capability_entries,
    fetch_public_link_entries,
    fetch_tool_mode_entries,
    fetch_usage_probe_entries,
    inspect_account_status_compat,
    probe_single_web_feature,
)
from ..services.compatibility import sanitized_error_code, sanitized_error_type
from ..services.gems import (
    GemMutationNotVerified,
    create_gem as create_gem_service,
    delete_gem as delete_gem_service,
    iter_gem_values as registered_iter_gems,
    read_custom_gems,
    update_gem as update_gem_service,
)
from ..services.history import paginate_items
from ..services.manifest import (
    format_tool_manifest_markdown as format_registered_tool_manifest,
    format_web_capabilities_markdown as format_registered_web_capabilities,
    tool_manifest_payload as registered_tool_manifest_payload,
    web_capabilities_payload as registered_web_capabilities_payload,
)
from .annotations import DESTRUCTIVE_REMOTE, READ_ONLY_LOCAL, READ_ONLY_REMOTE, READS_PRIVATE_REMOTE
from .manage_formatters import (
    format_account_inspection_markdown,
    format_feature_probes_markdown,
    format_gems_list_markdown,
    format_library_capabilities_markdown,
    format_public_links_markdown,
    format_runtime_models_markdown,
    format_tool_modes_markdown,
    format_usage_limits_markdown,
)
from .manage_types import (
    AccountInventorySurface,
    FeatureSurface,
    ManifestScope,
    NotebookAction,
    ResponseFormat,
    ScheduledScope,
    ToolFunctionsMap,
    UsageScope,
    _active_account_key,
    _auth_failure_response,
    _conditional_tool_decorator,
    _execute_observed_rpc,
    _get_probe,
    _json_or_markdown,
    _logged_manage_error,
    _manage_sym,
    _prepare_fenced_manage_client,
    _prepare_manage_client,
    _text_response,
    logger,
)
from .manifest_data import WEB_FEATURE_PROBES


def _register_account_probe_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_inspect_account", READS_PRIVATE_REMOTE)
    async def gemini_inspect_account(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """检查当前 Gemini 账号可用能力和 Web RPC 状态。"""
        client, err = await _prepare_manage_client("gemini_inspect_account")
        if err is not None:
            return err

        try:
            sanitized = await inspect_account_status_compat(client)
            if sanitized is None:
                return _text_response("❌ 当前 gemini-webapi 不支持 inspect_account_status。")
            return _json_or_markdown(sanitized, response_format, lambda: format_account_inspection_markdown(sanitized))
        except Exception as e:
            return _logged_manage_error("账号状态检查失败", "❌ 检查失败", e)

    @_tool("gemini_probe_web_features", READ_ONLY_REMOTE)
    async def gemini_probe_web_features(
        surface: FeatureSurface = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        探测新版 Gemini Web Pro 页面入口背后的只读 RPC 是否可达。

        这个工具只返回 HTTP/RPC 状态和 reject code，不返回响应正文或账号内容。
        """
        client, err = await _prepare_manage_client(
            "gemini_probe_web_features",
            unsupported_rpc_message="❌ 当前客户端不支持底层 batch RPC 探测。",
        )
        if err is not None:
            return err

        probes = _manage_sym("WEB_FEATURE_PROBES", WEB_FEATURE_PROBES)
        summarize_fn = _manage_sym("_summarize_probe_response", summarize_registered_rpc_response)
        selected = [
            probe
            for probe in probes
            if surface == "all" or probe["surface"] == surface
        ]
        results = []
        for probe in selected:
            base_meta = {
                "surface": probe["surface"],
                "name": probe["name"],
                "rpcid": probe["rpcid"],
                "source_path": probe["source_path"],
                "observed": probe["observed"],
            }
            try:
                status = await probe_single_web_feature(client, probe, summarize_fn=summarize_fn)
                results.append({**base_meta, **status})
            except Exception as e:
                results.append(
                    {
                        **base_meta,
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
        return _json_or_markdown(payload, response_format, lambda: format_feature_probes_markdown(payload, surface))

    tool_functions.update(
        gemini_inspect_account=gemini_inspect_account,
        gemini_probe_web_features=gemini_probe_web_features,
    )


def _register_manifest_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_get_web_capabilities", READ_ONLY_REMOTE)
    async def gemini_get_web_capabilities(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回基于 Gemini Web Pro 实测 UI 的模型、工具菜单、设置入口和 MCP 覆盖清单。

        这是只读静态清单；实时 RPC 可达性请配合 gemini_probe_web_features 使用。
        """
        payload_fn = _manage_sym("_web_capabilities_payload", registered_web_capabilities_payload)
        format_fn = _manage_sym("_format_web_capabilities_markdown", format_registered_web_capabilities)
        payload = payload_fn()
        return _json_or_markdown(payload, response_format, lambda: format_fn(payload))

    @_tool("gemini_get_tool_manifest", READ_ONLY_LOCAL)
    async def gemini_get_tool_manifest(
        scope: ManifestScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回面向 agent 的 Gemini MCP 工具清单，包含能力、隐私、分页和安全提示。

        这是静态只读清单，不访问账号内容。
        """
        payload_fn = _manage_sym("_tool_manifest_payload", registered_tool_manifest_payload)
        format_fn = _manage_sym("_format_tool_manifest_markdown", format_registered_tool_manifest)
        payload = payload_fn(scope)
        return _json_or_markdown(payload, response_format, lambda: format_fn(payload))

    tool_functions.update(
        gemini_get_web_capabilities=gemini_get_web_capabilities,
    )


def _register_account_inventory_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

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
            if surface in {"notebooks", "notebook_chats"}:
                return await tool_functions["gemini_notebooks"](
                    action="chats" if surface == "notebook_chats" else notebook_action,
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
            return _text_response(f"❌ 不支持的 account inventory surface: {surface}")
        except Exception as e:
            return exception_text(e, logger=logger, operation="gemini_account_inventory")

    @_tool("gemini_list_public_links", READS_PRIVATE_REMOTE)
    async def gemini_list_public_links(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web “你的公开链接”页面返回的公开链接条目。"""
        client, err = await _prepare_manage_client(
            "gemini_list_public_links",
            unsupported_rpc_message="❌ 当前客户端不支持公开链接 RPC。",
        )
        if err is not None:
            return err

        try:
            probe, parsed_links = await fetch_public_link_entries(
                client,
                get_probe_fn=_manage_sym("_get_probe", _get_probe),
                execute_rpc_fn=_manage_sym("_execute_observed_rpc", _execute_observed_rpc),
                extract_bodies_fn=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                parse_entry_fn=_manage_sym("_parse_public_link_entry", parse_registered_public_link_entry),
            )
            links, page_info = paginate_items(parsed_links, limit, offset)
            payload = {
                **page_info,
                "items": links,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            return _json_or_markdown(payload, response_format, lambda: format_public_links_markdown(payload, links))
        except Exception as e:
            return _logged_manage_error("公开链接列表读取失败", "❌ 读取公开链接失败", e)

    @_tool("gemini_get_usage_limits", READS_PRIVATE_REMOTE)
    async def gemini_get_usage_limits(
        scope: UsageScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """读取 Gemini Web 用量限额页面返回的限额/模型状态结构。"""
        client, err = await _prepare_manage_client(
            "gemini_get_usage_limits",
            unsupported_rpc_message="❌ 当前客户端不支持用量限额 RPC。",
        )
        if err is not None:
            return err

        probe_names = []
        if scope in {"quota", "all"}:
            probe_names.append("usage_quota")
        if scope in {"model_state", "all"}:
            probe_names.append("usage_model_state")

        results: list[dict[str, Any]] = []
        try:
            for name in probe_names:
                probe, entries = await fetch_usage_probe_entries(
                    client,
                    name,
                    get_probe_fn=_manage_sym("_get_probe", _get_probe),
                    execute_rpc_fn=_manage_sym("_execute_observed_rpc", _execute_observed_rpc),
                    extract_bodies_fn=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                    parse_entry_fn=_manage_sym("_parse_usage_entry", parse_registered_usage),
                )
                results.append(
                    {
                        "name": name,
                        "source_rpc": probe["rpcid"],
                        "observed": probe["observed"],
                        "entries": entries,
                    }
                )

            usage_info: dict[str, Any] | None = None
            quota_formatter: Callable[[dict[str, Any]], str] | None = None
            try:
                from gemini_webapi.constants import GRPC
                from gemini_webapi.types import RPCData

                from ..services.quota import format_quota_markdown, parse_usage_info_bodies

                quota_formatter = format_quota_markdown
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
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_usage_limits_markdown(scope, results, usage_info, quota_formatter),
            )
        except Exception as e:
            return _logged_manage_error("用量限额读取失败", "❌ 读取用量限额失败", e)

    @_tool("gemini_list_library_capabilities", READ_ONLY_REMOTE)
    async def gemini_list_library_capabilities(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web Library 页面暴露的本地化能力/模板条目。"""
        client, err = await _prepare_manage_client(
            "gemini_list_library_capabilities",
            unsupported_rpc_message="❌ 当前客户端不支持 Library RPC。",
        )
        if err is not None:
            return err

        try:
            probe, entries = await fetch_library_capability_entries(
                client,
                get_probe_fn=_manage_sym("_get_probe", _get_probe),
                execute_rpc_fn=_manage_sym("_execute_observed_rpc", _execute_observed_rpc),
                extract_bodies_fn=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                parse_entry_fn=_manage_sym("_parse_library_capability", parse_registered_library_capability),
            )
            page, page_info = paginate_items(entries, limit, offset)
            payload = {
                **page_info,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            return _json_or_markdown(payload, response_format, lambda: format_library_capabilities_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("Library 能力读取失败", "❌ 读取 Library 能力失败", e)

    tool_functions.update(
        gemini_list_public_links=gemini_list_public_links,
        gemini_get_usage_limits=gemini_get_usage_limits,
        gemini_list_library_capabilities=gemini_list_library_capabilities,
    )


def _register_tool_mode_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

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
        client, err = await _prepare_manage_client(
            "gemini_get_tool_mode_status",
            unsupported_rpc_message="❌ 当前客户端不支持工具模式状态 RPC。",
        )
        if err is not None:
            return err

        try:
            probe, leading_enabled, entries = await fetch_tool_mode_entries(
                client,
                get_probe_fn=_manage_sym("_get_probe", _get_probe),
                execute_rpc_fn=_manage_sym("_execute_observed_rpc", _execute_observed_rpc),
                extract_bodies_fn=_manage_sym("_extract_rpc_bodies", extract_registered_rpc_bodies),
                parse_entry_fn=_manage_sym("_parse_tool_mode_entry", parse_registered_tool_mode),
            )
            page, page_info = paginate_items(entries, limit, offset, max_limit=100)
            payload = {
                **page_info,
                "leading_enabled": leading_enabled,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
                "note": "mode_id semantics are Web-internal and may drift; use this as a read-only availability/status surface.",
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_tool_modes_markdown(payload, page, leading_enabled),
            )
        except Exception as e:
            return _logged_manage_error("工具模式状态读取失败", "❌ 读取工具模式状态失败", e)

    tool_functions.update(
        gemini_get_tool_mode_status=gemini_get_tool_mode_status,
    )


def _register_model_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: ToolFunctionsMap,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_models", READS_PRIVATE_REMOTE)
    async def gemini_list_models() -> list[TextContent]:
        """列出所有可用模型及其说明"""
        get_client_fn = _manage_sym("get_gemini_client", get_gemini_client)
        init_fn = _manage_sym("initialize_client", initialize_client)
        try:
            client = get_client_fn()
            await init_fn()
            models = client.list_models() if hasattr(client, "list_models") else None
        except Exception as e:
            logger.warning(f"运行时模型发现失败: {e}")
            models = None
        return _text_response(format_runtime_models_markdown(models))

    tool_functions.update(
        gemini_list_models=gemini_list_models,
    )


def _register_gem_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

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
        """
        client, owner, err = await _prepare_fenced_manage_client("gemini_manage_gems")
        if err is not None:
            return err

        read_gems_fn = _manage_sym("read_custom_gems", read_custom_gems)
        iter_gems_fn = _manage_sym("_iter_gem_values", registered_iter_gems)
        try:
            if action == "list":
                gems = await read_gems_fn(client)
                if _active_account_key() != owner:
                    raise PermissionError
                if not gems:
                    return _text_response("暂无保存的 Gems。")
                return _text_response(format_gems_list_markdown(iter_gems_fn(gems)))

            if action == "create":
                if not name:
                    return _text_response("❌ 创建 Gem 需要提供名称。")
                payload = await create_gem_service(
                    client,
                    name=name,
                    description=description,
                    instructions=instructions or "",
                    expected_account=owner,
                )
                return _text_response(
                    f"✅ Gem 创建成功！\nID: {payload['id']}\n名称: {name}\n读回校验: {payload['verification_status']}"
                )

            if action == "update":
                if not gem_id:
                    return _text_response("❌ 更新 Gem 需要提供 gem_id。")
                payload = await update_gem_service(
                    client,
                    gem_id=gem_id,
                    name=name,
                    description=description,
                    instructions=instructions,
                    expected_account=owner,
                )
                if payload.get("verification_status") == "target_not_found":
                    return _text_response(
                        "❌ 局部更新 Gem 前需要读取现有 Gem，但未找到该 gem_id。请提供完整 name、instructions 和 description 后重试。"
                    )
                if not payload.get("ok"):
                    missing_fields = payload.get("missing_fields", [])
                    return _text_response(
                        f"❌ 局部更新 Gem 缺少现有字段: {', '.join(missing_fields)}。请显式提供这些字段后重试。"
                    )
                return _text_response(f"✅ Gem {gem_id} 更新成功。读回校验: {payload['verification_status']}")

            if action == "delete":
                if not gem_id:
                    return _text_response("❌ 删除 Gem 需要提供 gem_id。")
                payload = await delete_gem_service(client, gem_id=gem_id, expected_account=owner)
                return _text_response(f"✅ Gem {gem_id} 删除成功。读回校验: {payload['verification_status']}")

            return _text_response("❌ 无效的 action。")

        except ClientRateLimited as e:
            return exception_text(e, logger=logger, operation="gemini_manage_gems")
        except Exception as e:
            if _active_account_key() != owner or isinstance(e, PermissionError):
                return _auth_failure_response()
            logger.warning("Gem operation could not be verified: %s", type(e).__name__)
            if action in {"create", "update"} and isinstance(e, APIError):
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
            if isinstance(e, GemMutationNotVerified) or (
                type(e) is ValueError
                and str(e) in {
                    "Gem name must not be empty.",
                    "Gem name must not be blank when provided.",
                    "Gem ID must not be empty.",
                }
            ):
                return _text_response(f"❌ 失败: {str(e)}")
            return _text_response("❌ Gem 操作结果未验证；请先检查列表，不要直接重试。")
