"""MCP tool handlers for Wave 4 extended read-only Gemini Web RPC surfaces."""

from __future__ import annotations

import logging
from typing import Any

from ..adapters import exception_text
from ..adapters.mcp_sdk import TextContent
from ..services.extended_account import (
    format_extended_markdown,
    get_artifact_version_service,
    get_storage_quota_service,
    list_artifact_versions_service,
    list_custom_mcp_servers_service,
    list_devices_service,
    search_conversations_service,
)
from .manage_common import _ensure_client, _json_reply, _m

logger = logging.getLogger(__name__)


def _format_reply(title: str, payload: dict[str, Any], response_format: str) -> list[TextContent]:
    if response_format == "json":
        return _json_reply(payload)
    return [TextContent(type="text", text=format_extended_markdown(title, payload))]


async def handle_remote_search_conversations(
    *,
    query: str,
    limit: int = 20,
    page_token: str = "",
    response_format: str = "markdown",
) -> list[TextContent]:
    """Handle gemini_history(action='remote_search') via qNCTkf."""
    if (init_err := await _ensure_client("gemini_history")) is not None:
        return init_err
    client = _m().get_gemini_client()
    if not hasattr(client, "_batch_execute"):
        return [TextContent(type="text", text="❌ 当前客户端不支持远端对话搜索 RPC (qNCTkf)。")]
    try:
        payload = await search_conversations_service(
            client,
            query,
            limit=limit,
            page_token=page_token or None,
        )
        return _format_reply(f"Remote Conversation Search: {payload.get('query', '')}", payload, response_format)
    except Exception as exc:
        return exception_text(exc, logger=logger, operation="gemini_history:remote_search")


async def handle_extended_inventory_surface(
    surface: str,
    *,
    artifact_id: str = "",
    version_id: str = "",
    limit: int = 20,
    page_token: str = "",
    include_inactive: bool = True,
    response_format: str = "markdown",
) -> list[TextContent] | None:
    """Dispatch Wave 4 read-only extended surfaces on gemini_account_inventory."""
    if surface not in {"devices", "storage_quota", "custom_mcp_servers", "artifact_versions", "artifact_version"}:
        return None
    if (init_err := await _ensure_client("gemini_account_inventory")) is not None:
        return init_err
    client = _m().get_gemini_client()
    if not hasattr(client, "_batch_execute"):
        return [TextContent(type="text", text=f"❌ 当前客户端不支持 {surface} RPC。")]
    try:
        if surface == "devices":
            payload = await list_devices_service(client)
            return _format_reply("Gemini Registered & Controlling Devices", payload, response_format)
        if surface == "storage_quota":
            payload = await get_storage_quota_service(client)
            return _format_reply("Gemini Storage Quota", payload, response_format)
        if surface == "custom_mcp_servers":
            payload = await list_custom_mcp_servers_service(
                client,
                page_size=max(1, min(limit, 200)),
                page_token=page_token or None,
                include_inactive=include_inactive,
            )
            return _format_reply("Gemini Native Custom MCP Servers", payload, response_format)
        if surface == "artifact_versions":
            payload = await list_artifact_versions_service(client, artifact_id)
            return _format_reply("Canvas Artifact Versions", payload, response_format)
        payload = await get_artifact_version_service(client, version_id)
        return _format_reply("Canvas Artifact Version", payload, response_format)
    except Exception as exc:
        return exception_text(exc, logger=logger, operation=f"gemini_account_inventory:{surface}")
