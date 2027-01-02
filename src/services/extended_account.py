"""Application services for Wave 4 extended read-only Gemini Web RPCs."""

from __future__ import annotations

import asyncio
import json
from typing import Any


async def search_conversations_service(
    client: Any,
    query: str,
    *,
    limit: int = 20,
    page_token: str | None = None,
) -> dict[str, Any]:
    """Run server-side conversation search via qNCTkf (SearchConversations)."""
    from gemini_web_core.infrastructure.extended_rpcs import search_conversations

    return await search_conversations(client, query, limit=limit, page_token=page_token or None)


async def list_devices_service(client: Any) -> dict[str, Any]:
    """Inspect registered devices (jhFLFf) and Mac Gemini.app controlling devices (mQBswd)."""
    from gemini_web_core.infrastructure.extended_rpcs import (
        list_controlling_devices,
        list_registered_devices,
    )

    registered, controlling = await asyncio.gather(
        list_registered_devices(client),
        list_controlling_devices(client),
    )
    reg_list = list(registered.get("devices") or [])
    ctrl_list = list(controlling.get("controlling_devices") or [])
    return {
        "registered_devices": reg_list,
        "controlling_devices": ctrl_list,
        "registered_count": len(reg_list),
        "controlling_count": len(ctrl_list),
        "mac_bridge_connected": bool(ctrl_list),
    }


async def get_storage_quota_service(client: Any) -> dict[str, Any]:
    """Inspect Gemini account storage quota via yrsZZd (GetStorageQuota)."""
    from gemini_web_core.infrastructure.extended_rpcs import get_storage_quota

    return await get_storage_quota(client)


async def list_artifact_versions_service(client: Any, artifact_id: str) -> dict[str, Any]:
    """List Canvas/Immersive artifact versions via VNbbrc (ListArtifactVersions)."""
    from gemini_web_core.infrastructure.extended_rpcs import list_artifact_versions

    return await list_artifact_versions(client, artifact_id)


async def get_artifact_version_service(client: Any, version_id: str) -> dict[str, Any]:
    """Fetch a single Canvas/Immersive artifact version via vCj0tc (GetArtifactVersion)."""
    from gemini_web_core.infrastructure.extended_rpcs import get_artifact_version

    return await get_artifact_version(client, version_id)


async def list_custom_mcp_servers_service(
    client: Any,
    *,
    page_size: int = 100,
    page_token: str | None = None,
    include_inactive: bool = True,
) -> dict[str, Any]:
    """List native Gemini Web custom MCP servers via SFvMZb (ListCustomMcpServers)."""
    from gemini_web_core.infrastructure.extended_rpcs import list_custom_mcp_servers

    return await list_custom_mcp_servers(
        client,
        page_size=page_size,
        page_token=page_token or None,
        include_inactive=include_inactive,
    )


def format_extended_markdown(title: str, payload: dict[str, Any]) -> str:
    """Render concise human-readable markdown for an extended read-only RPC payload."""
    lines = [f"## {title}"]
    if "items" in payload and isinstance(payload["items"], list):
        items = payload["items"]
        lines.append(f"- Matches: {len(items)}")
        for item in items[:20]:
            if isinstance(item, dict):
                cid = item.get("chat_id") or "-"
                label = item.get("title") or item.get("snippet") or "(untitled)"
                lines.append(f"- `{cid}`: {label}")
        if payload.get("next_page_token"):
            lines.append(f"- next_page_token: `{payload['next_page_token']}`")
        return "\n".join(lines)
    if "registered_devices" in payload or "controlling_devices" in payload:
        lines.append(f"- Registered devices: {payload.get('registered_count', 0)}")
        lines.append(f"- Controlling devices (Mac bridge): {payload.get('controlling_count', 0)}")
        lines.append(f"- Mac bridge connected: {'yes' if payload.get('mac_bridge_connected') else 'no'}")
        for dev in payload.get("controlling_devices", [])[:10]:
            if isinstance(dev, dict):
                lines.append(f"  - controlling `{dev.get('device_id') or '-'}`: {dev.get('label') or '-'}")
        for dev in payload.get("registered_devices", [])[:10]:
            if isinstance(dev, dict):
                lines.append(f"  - registered `{dev.get('device_id') or '-'}`: {dev.get('label') or '-'}")
        return "\n".join(lines)
    if "used_bytes" in payload or "limit_bytes" in payload:
        lines.append(f"- Used bytes: {payload.get('used_bytes')}")
        lines.append(f"- Limit bytes: {payload.get('limit_bytes')}")
        lines.append(f"- Percent used: {payload.get('percent_used')}%")
        return "\n".join(lines)
    if "versions" in payload and isinstance(payload["versions"], list):
        lines.append(f"- Artifact: `{payload.get('artifact_id', '')}` ({payload.get('count', 0)} versions)")
        for ver in payload["versions"][:20]:
            if isinstance(ver, dict):
                lines.append(f"- `{ver.get('version_id') or '-'}`: {ver.get('title') or '(untitled)'}")
        return "\n".join(lines)
    if "version_id" in payload and "content" in payload:
        lines.append(f"- Version: `{payload.get('version_id', '')}`")
        if payload.get("title"):
            lines.append(f"- Title: {payload['title']}")
        content = str(payload.get("content") or "")
        if content:
            lines.extend(["", content])
        return "\n".join(lines)
    if "servers" in payload and isinstance(payload["servers"], list):
        lines.append(f"- Custom MCP servers: {payload.get('count', 0)}")
        for srv in payload["servers"][:20]:
            if isinstance(srv, dict):
                lines.append(f"- `{srv.get('server_id') or '-'}`: {srv.get('name') or '-'} ({srv.get('url') or '-'})")
        return "\n".join(lines)
    lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
    return "\n".join(lines)
