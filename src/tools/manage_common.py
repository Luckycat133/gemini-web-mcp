"""Shared typed adapter helpers for modularized manage tool sub-modules."""

from __future__ import annotations

from typing import Any

from ..adapters.mcp_sdk import TextContent


def _m() -> Any:
    from . import manage as _manage

    return _manage


async def _ensure_client(tool_name: str) -> list[TextContent] | None:
    res = await _m()._ensure_manage_client(tool_name)
    return list(res) if res is not None else None


def _json_reply(payload: dict[str, Any]) -> list[TextContent]:
    res = _m()._json_response(payload)
    return list(res)
