"""Scheduled action helpers for skill_server."""

from typing import Any

from .adapters.mcp_sdk import TextContent
from .skill_server_helpers import _s


async def _scheduled_list(client: Any) -> list[TextContent]:
    entries, diagnostic = await _s()._fetch_scheduled_registry(client, 500)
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
    item, diagnostic = await _s()._fetch_scheduled_task_by_id(client, clean_id, 500)
    if not item:
        status = "not_found_or_wrong_account"
        if diagnostic.get("matched_task") is False:
            status = "not_readable_by_id"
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
    result = await _s()._create_daily_action_service(
        client,
        title=clean_title,
        instructions=clean_instructions,
        hour=hour,
        timezone_name=clean_timezone or "Asia/Shanghai",
        locale="zh-CN",
        max_chars=200,
        fetch_registry=_s()._fetch_scheduled_registry,
        fetch_by_id=_s()._fetch_scheduled_task_by_id,
        extract_bodies=_s()._extract_rpc_bodies,
        parse_create=_s()._parse_scheduled_action_create_body,
        payload_builder=_s()._scheduled_daily_payload,
    )
    created_id = result.get("id", "")
    visible = bool(result.get("visible_in_registry"))
    verification_status = result.get("verification_status", "not_attempted")
    suffix = "" if visible else f" ({verification_status}; verify account context)"
    return [TextContent(type="text", text=f"Created: {created_id or clean_title}{suffix}")]


async def _scheduled_delete(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    result = await _s()._delete_scheduled_action_service(
        client,
        action_id=clean_id,
        max_chars=200,
        fetch_registry=_s()._fetch_scheduled_registry,
        fetch_by_id=_s()._fetch_scheduled_task_by_id,
        extract_bodies=_s()._extract_rpc_bodies,
    )
    verification_status = result.get("verification_status", "not_attempted")
    return [TextContent(type="text", text=f"Delete requested: {clean_id} ({verification_status})")]
