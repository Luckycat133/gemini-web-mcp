"""Account and scheduled-task admin bridge handlers."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable, Literal, Optional, cast

from .adapters import domain_failure_text, domain_text
from .adapters.mcp_sdk import TextContent
from .client_wrapper import (
    get_cookie_from_browser,
    get_cookie_status,
    get_gemini_client,
    initialize_client,
    list_browser_cookie_profiles,
)
from .domain import DomainErrorCode, DomainResult
from .infrastructure.rpc_contracts import WEB_FEATURE_PROBES
from .infrastructure.rpc_parsers import extract_rpc_bodies as _default_extract_rpc_bodies
from .services.account import (
    execute_observed_rpc as _default_execute_observed_rpc,
    fetch_library_capability_entries,
    fetch_public_link_entries,
    fetch_tool_mode_entries,
    fetch_usage_probe_entries,
    get_probe as _default_get_probe,
    inspect_account_status_compat,
    parse_library_capability as _default_parse_library_capability,
    parse_public_link_entry as _default_parse_public_link_entry,
    parse_tool_mode_entry as _default_parse_tool_mode_entry,
    parse_usage_entry as _default_parse_usage_entry,
    probe_single_web_feature,
    summarize_rpc_response as _default_summarize_probe_response,
)
from .services.cleanup import (
    cleanup_test_artifacts_payload as _default_cleanup_payload,
    format_cleanup_markdown as _default_format_cleanup_markdown,
)
from .services.doctor import (
    doctor_payload as _default_doctor_payload,
    format_doctor_markdown as _default_format_doctor_markdown,
)
from .services.history import (
    _format_chat_export_markdown,
    account_read_scope,
    bind_account_read_client,
    check_account_read,
    delete_chat_result as _default_delete_chat_result,
    export_chat_result as _export_chat_result,
    list_chats_result as _list_chats_result,
    read_chat_result as _read_chat_result,
    search_chats_result as _search_chats_result,
)
from .services.manifest import (
    format_tool_manifest_markdown as _default_format_tool_manifest_markdown,
    format_web_capabilities_markdown as _default_format_web_capabilities_markdown,
    tool_manifest_payload as _default_tool_manifest_payload,
    web_capabilities_payload as _default_web_capabilities_payload,
)
from .services.notebooks import fetch_native_notebooks as _default_fetch_native_notebooks
from .services.scheduled import (
    create_daily_action as _create_daily_action_service,
    delete_action as _delete_scheduled_action_service,
    fetch_scheduled_registry as _default_fetch_scheduled_registry,
    fetch_scheduled_task_by_id as _default_fetch_scheduled_task_by_id,
    parse_scheduled_action_create_body as _default_parse_scheduled_create_body,
    parse_scheduled_action_task_entry as _default_parse_scheduled_task_entry,
    scheduled_daily_payload as _default_scheduled_daily_payload,
)
from .skill_session_bridge import (
    _account_changed_skill_text,
    _active_account_key,
    _error_text,
    _skill_sym,
    _truncate_text,
)




async def _account_capabilities() -> list[TextContent]:
    payload_fn = _skill_sym("_web_capabilities_payload", _default_web_capabilities_payload)
    format_fn = _skill_sym("_format_web_capabilities_markdown", _default_format_web_capabilities_markdown)
    return [TextContent(type="text", text=format_fn(payload_fn()))]


async def _account_manifest() -> list[TextContent]:
    payload_fn = _skill_sym("_tool_manifest_payload", _default_tool_manifest_payload)
    format_fn = _skill_sym("_format_tool_manifest_markdown", _default_format_tool_manifest_markdown)
    return [TextContent(type="text", text=format_fn(payload_fn("all")))]


async def _account_models(client: Any) -> list[TextContent]:
    models = client.list_models() if hasattr(client, "list_models") else []
    if not models:
        return [TextContent(type="text", text="No models")]
    lines = []
    for model in models:
        display = getattr(model, "display_name", "") or "Unnamed"
        name = getattr(model, "model_name", "") or "unknown"
        available = "available" if getattr(model, "is_available", True) else "unavailable"
        lines.append(f"{display}: {name} ({available})")
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_features(client: Any) -> list[TextContent]:
    if not hasattr(client, "_batch_execute"):
        return [TextContent(type="text", text="feature probes unavailable")]
    summarize_fn = _skill_sym("_summarize_probe_response", _default_summarize_probe_response)
    probes = _skill_sym("WEB_FEATURE_PROBES", WEB_FEATURE_PROBES)

    async def _probe_one(probe: dict[str, str]) -> str:
        try:
            summary = await probe_single_web_feature(client, probe, summarize_fn=summarize_fn)
            status = "ok" if summary["ok"] else f"reject={summary.get('reject_code')}"
            return f"{probe['surface']}.{probe['name']}: {status}"
        except Exception as e:
            return f"{probe['surface']}.{probe['name']}: {type(e).__name__}"

    lines = await asyncio.gather(*(_probe_one(probe) for probe in probes))
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_links(client: Any) -> list[TextContent]:
    _probe, links = await fetch_public_link_entries(
        client,
        limit=20,
        get_probe_fn=_skill_sym("_get_probe", _default_get_probe),
        execute_rpc_fn=_skill_sym("_execute_observed_rpc", _default_execute_observed_rpc),
        extract_bodies_fn=_skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies),
        parse_entry_fn=_skill_sym("_parse_public_link_entry", _default_parse_public_link_entry),
    )
    if not links:
        return [TextContent(type="text", text="No public links")]
    lines = [
        f"{item.get('title') or '(untitled)'} ({item.get('id', '')}) {item.get('url', '')}".strip()
        for item in links
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_usage(client: Any) -> list[TextContent]:
    get_probe_fn = _skill_sym("_get_probe", _default_get_probe)
    exec_fn = _skill_sym("_execute_observed_rpc", _default_execute_observed_rpc)
    extract_fn = _skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies)
    parse_fn = _skill_sym("_parse_usage_entry", _default_parse_usage_entry)

    async def _probe_one(probe_name: str) -> list[str]:
        _probe, entries = await fetch_usage_probe_entries(
            client,
            probe_name,
            get_probe_fn=get_probe_fn,
            execute_rpc_fn=exec_fn,
            extract_bodies_fn=extract_fn,
            parse_entry_fn=parse_fn,
        )
        return [
            f"{probe_name}: key={item.get('key')} limit={item.get('limit_value')} "
            f"remaining={item.get('remaining_value')}"
            for item in entries
        ]

    per_probe_lines = await asyncio.gather(*(_probe_one(name) for name in ("usage_quota", "usage_model_state")))
    lines = [line for chunk in per_probe_lines for line in chunk]
    return [TextContent(type="text", text="\n".join(lines) or "No usage entries")]


async def _account_library(client: Any) -> list[TextContent]:
    _probe, entries = await fetch_library_capability_entries(
        client,
        get_probe_fn=_skill_sym("_get_probe", _default_get_probe),
        execute_rpc_fn=_skill_sym("_execute_observed_rpc", _default_execute_observed_rpc),
        extract_bodies_fn=_skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies),
        parse_entry_fn=_skill_sym("_parse_library_capability", _default_parse_library_capability),
    )
    if not entries:
        return [TextContent(type="text", text="No library capabilities")]
    lines = [
        f"{item.get('name') or ', '.join(item.get('aliases', []))}: {item.get('description', '')}".strip()
        for item in entries
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_notebooks(client: Any) -> list[TextContent]:
    fetch_nb_fn = _skill_sym("_fetch_native_notebooks", _default_fetch_native_notebooks)
    notebooks, _diagnostic = await fetch_nb_fn(client)
    if not notebooks:
        return [TextContent(type="text", text="No native Gemini notebooks")]
    lines = [
        f"{item.get('title') or '(untitled)'} ({item.get('id', '')}) sources={item.get('source_count', 0)}".strip()
        for item in notebooks[:30]
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_scheduled(client: Any) -> list[TextContent]:
    probe = _skill_sym("_get_probe", _default_get_probe)("scheduled", "scheduled_actions_registry")
    response = await _skill_sym("_execute_observed_rpc", _default_execute_observed_rpc)(client, probe)
    bodies = _skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies)(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    parse_fn = _skill_sym("_parse_scheduled_action_task_entry", _default_parse_scheduled_task_entry)
    entries = [parse_fn(item, 500) for item in raw_entries[:20]]
    lines = []
    for item in entries:
        label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
        lines.append(f"{item.get('title') or '(untitled)'} ({item.get('id', '')}){label}".strip())
    return [TextContent(type="text", text="\n".join(lines) or "No scheduled actions")]


async def _account_modes(client: Any) -> list[TextContent]:
    _probe, _leading, entries = await fetch_tool_mode_entries(
        client,
        get_probe_fn=_skill_sym("_get_probe", _default_get_probe),
        execute_rpc_fn=_skill_sym("_execute_observed_rpc", _default_execute_observed_rpc),
        extract_bodies_fn=_skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies),
        parse_entry_fn=_skill_sym("_parse_tool_mode_entry", _default_parse_tool_mode_entry),
    )
    if not entries:
        return [TextContent(type="text", text="No mode status entries")]
    lines = [
        f"mode_id={item.get('mode_id')} available={item.get('available')} "
        f"quota={item.get('quota_value')} state={item.get('state')}"
        for item in entries
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_status(client: Any) -> list[TextContent]:
    status = await inspect_account_status_compat(client)
    if status is None:
        return [TextContent(type="text", text="account inspection unavailable")]
    summary = status.get("summary", {})
    if not summary:
        return [TextContent(type="text", text="Account status loaded")]
    lines = [f"{key}: {value}" for key, value in summary.items()]
    return [TextContent(type="text", text="\n".join(lines))]


_ACCOUNT_AUTH_FREE_ACTIONS: dict[str, Callable[[], Awaitable[list[TextContent]]]] = {
    "capabilities": _account_capabilities,
    "manifest": _account_manifest,
}


_ACCOUNT_CLIENT_ACTIONS: dict[str, Callable[[Any], Awaitable[list[TextContent]]]] = {
    "models": _account_models,
    "features": _account_features,
    "links": _account_links,
    "usage": _account_usage,
    "library": _account_library,
    "notebooks": _account_notebooks,
    "scheduled": _account_scheduled,
    "modes": _account_modes,
    "status": _account_status,
}


async def account_bridge(
    *,
    action: Literal[
        "status",
        "models",
        "manifest",
        "capabilities",
        "features",
        "links",
        "usage",
        "library",
        "notebooks",
        "scheduled",
        "modes",
    ] = "status",
) -> list[TextContent]:
    try:
        auth_free_handler = _ACCOUNT_AUTH_FREE_ACTIONS.get(action)
        if auth_free_handler is not None:
            return await auth_free_handler()

        client = _skill_sym("get_gemini_client", get_gemini_client)()
        await _skill_sym("initialize_client", initialize_client)()
        handler = _ACCOUNT_CLIENT_ACTIONS.get(action, _account_status)
        return await handler(client)
    except Exception as e:
        return _error_text(e, "Account")


async def _scheduled_list(client: Any) -> list[TextContent]:
    fetch_reg_fn = _skill_sym("_fetch_scheduled_registry", _default_fetch_scheduled_registry)
    entries, diagnostic = await fetch_reg_fn(client, 500)
    lines: list[str] = []
    for item in entries[:20]:
        label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
        lines.append(f"{item.get('title') or '(untitled)'} ({item.get('id', '')}){label}".strip())
    if not lines and diagnostic.get("empty_hint"):
        lines.append("No scheduled actions")
        lines.append(f"Diagnostic: {diagnostic['empty_hint']}")
    return [TextContent(type="text", text="\n".join(lines) or "No scheduled actions")]


async def _scheduled_get(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    fetch_by_id_fn = _skill_sym("_fetch_scheduled_task_by_id", _default_fetch_scheduled_task_by_id)
    item, diagnostic = await fetch_by_id_fn(client, clean_id, 500)
    if not item:
        status = "not_readable_by_id" if diagnostic.get("matched_task") is False else "not_found_or_wrong_account"
        return [TextContent(type="text", text=f"Get: {clean_id} ({status})")]
    enabled = item.get("enabled")
    enabled_text = "enabled" if enabled is True else "disabled" if enabled is False else "unknown"
    state = f" state={item.get('task_state')}" if item.get("task_state") else ""
    title = item.get("title") or "(untitled)"
    label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
    return [TextContent(type="text", text=f"Get: {title} ({item.get('id', clean_id)}) [{enabled_text}{state}]{label}")]


async def _scheduled_create(
    client: Any,
    title: str,
    instructions: str,
    hour: int,
    timezone_name: str,
    *,
    expected_account: str | None = None,
) -> list[TextContent]:
    clean_title = title.strip()
    clean_instructions = instructions.strip()
    clean_timezone = timezone_name.strip()
    if not clean_title:
        return [TextContent(type="text", text="title required")]
    if not clean_instructions:
        return [TextContent(type="text", text="instructions required")]
    if hour < 0 or hour > 23:
        return [TextContent(type="text", text="hour must be 0..23")]
    result = await _create_daily_action_service(
        client,
        title=clean_title,
        instructions=clean_instructions,
        hour=hour,
        timezone_name=clean_timezone or "Asia/Shanghai",
        locale="zh-CN",
        max_chars=200,
        fetch_registry=_skill_sym("_fetch_scheduled_registry", _default_fetch_scheduled_registry),
        fetch_by_id=_skill_sym("_fetch_scheduled_task_by_id", _default_fetch_scheduled_task_by_id),
        extract_bodies=_skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies),
        parse_create=_skill_sym("_parse_scheduled_action_create_body", _default_parse_scheduled_create_body),
        payload_builder=_skill_sym("_scheduled_daily_payload", _default_scheduled_daily_payload),
        expected_account=expected_account,
        account_key_provider=_active_account_key,
    )
    created_id = result.get("id", "")
    visible = bool(result.get("visible_in_registry"))
    verification_status = result.get("verification_status", "not_attempted")
    suffix = "" if visible else f" ({verification_status}; verify account context)"
    return [TextContent(type="text", text=f"Created: {created_id or clean_title}{suffix}")]


async def _scheduled_delete(
    client: Any,
    action_id: str,
    *,
    expected_account: str | None = None,
) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    result = await _delete_scheduled_action_service(
        client,
        action_id=clean_id,
        max_chars=200,
        fetch_registry=_skill_sym("_fetch_scheduled_registry", _default_fetch_scheduled_registry),
        fetch_by_id=_skill_sym("_fetch_scheduled_task_by_id", _default_fetch_scheduled_task_by_id),
        extract_bodies=_skill_sym("_extract_rpc_bodies", _default_extract_rpc_bodies),
        expected_account=expected_account,
        account_key_provider=_active_account_key,
    )
    verification_status = result.get("verification_status", "not_attempted")
    return [TextContent(type="text", text=f"Delete requested: {clean_id} ({verification_status})")]


async def scheduled_bridge(
    *,
    action: Literal["list", "get", "create", "delete"] = "list",
    title: str = "",
    instructions: str = "",
    action_id: str = "",
    hour: int = 9,
    timezone_name: str = "Asia/Shanghai",
) -> list[TextContent]:
    is_mutation = action in {"create", "delete"}
    initial_owner = _active_account_key() if is_mutation else None
    owner: str | None = None
    try:
        client = _skill_sym("get_gemini_client", get_gemini_client)()
        await _skill_sym("initialize_client", initialize_client)()
        if is_mutation:
            owner = _active_account_key()
            if not owner or (initial_owner and owner != initial_owner):
                return _account_changed_skill_text()
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="scheduled actions unavailable")]

        if action == "list":
            return await _scheduled_list(client)
        if action == "get":
            return await _scheduled_get(client, action_id)
        if action == "create":
            out = await _scheduled_create(
                client, title, instructions, hour, timezone_name, expected_account=owner,
            )
            if owner and _active_account_key() != owner:
                return _account_changed_skill_text()
            return out
        if action == "delete":
            out = await _scheduled_delete(client, action_id, expected_account=owner)
            if owner and _active_account_key() != owner:
                return _account_changed_skill_text()
            return out
        return [TextContent(type="text", text="Invalid action")]
    except PermissionError:
        return _account_changed_skill_text()
    except Exception as e:
        if is_mutation and owner and _active_account_key() != owner:
            return _account_changed_skill_text()
        return _error_text(e, "Scheduled action")

__all__ = ['_account_capabilities', '_account_manifest', '_account_models', '_account_features', '_account_links', '_account_usage', '_account_library', '_account_notebooks', '_account_scheduled', '_account_modes', '_account_status', '_ACCOUNT_AUTH_FREE_ACTIONS', '_ACCOUNT_CLIENT_ACTIONS', 'account_bridge', '_scheduled_list', '_scheduled_get', '_scheduled_create', '_scheduled_delete', 'scheduled_bridge']
