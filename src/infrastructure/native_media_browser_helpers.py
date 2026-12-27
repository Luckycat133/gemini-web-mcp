"""Helper utilities extracted from native_media_browser."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import math
from typing import Any
from urllib.parse import urlsplit

from gemini_web_core.infrastructure.task_approval_browser import TaskApprovalBrowserUnavailable

_ANIMATED_MENU_ACTIONS = frozenset({
    "media_tool",
    "model_menu_open",
    "music_option_target",
    "video_option_target",
    "thinking_target",
})
_POLL_INTERVAL = 0.4
_MENU_SETTLE_INTERVAL = 0.12
_MENU_SETTLE_TOLERANCE_PX = 2.0
_MENU_SETTLE_MAX_POLLS = 10
_UI_TIMEOUT = 60


def _gemini_path_impl(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "gemini.google.com" or parsed.fragment:
        return None
    return parsed.path


def _allowed_media_url_impl(url: str, blob_url_pattern: Any) -> bool:
    if len(url) > 8192 or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return False
    if blob_url_pattern.fullmatch(url):
        return True
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return (parsed.scheme == "https" and parsed.netloc == host and not parsed.fragment
            and (host == "googleusercontent.com" or host.endswith(".googleusercontent.com")))


def _status_items_impl(status: Any, key: str) -> list[dict[str, Any]]:
    value = status.get(key) if isinstance(status, dict) else None
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise TaskApprovalBrowserUnavailable("The exact media response could not be read.")
    return value


def _is_point_dict_impl(value: Any) -> bool:
    return isinstance(value, dict) and all(
        type(value.get(axis)) in (int, float) and math.isfinite(value[axis]) and value[axis] >= 0
        for axis in ("x", "y")
    )


async def _settle_menu_point_impl(
    composer: Any,
    action: str,
    initial: Any,
    poll_interval: float = _POLL_INTERVAL,
    ui_timeout: float = _UI_TIMEOUT,
    settle_interval: float = _MENU_SETTLE_INTERVAL,
    tolerance_px: float = _MENU_SETTLE_TOLERANCE_PX,
    max_polls: int = _MENU_SETTLE_MAX_POLLS,
    **values: Any,
) -> Any:
    """Wait until an animated popup menu target's {x, y} stabilizes within <2px (bounded)."""
    if action not in _ANIMATED_MENU_ACTIONS or not _is_point_dict_impl(initial):
        return initial
    latest = initial
    prev_x, prev_y = float(initial["x"]), float(initial["y"])
    for _ in range(max_polls):
        settle_delay = max(0.0, min(settle_interval, poll_interval, ui_timeout / 20.0))
        await asyncio.sleep(settle_delay)
        current = await composer.evaluate(action, **values)
        if not current:
            return None
        if not _is_point_dict_impl(current):
            return current
        latest = current
        cur_x, cur_y = float(current["x"]), float(current["y"])
        if abs(cur_x - prev_x) < tolerance_px and abs(cur_y - prev_y) < tolerance_px:
            return current
        prev_x, prev_y = cur_x, cur_y
    return latest


async def _observe_generation_impl(
    composer: Any, attempt: Any, baseline: Any,
    on_chat: Callable[[str], Awaitable[None]] | None,
    *, chat_path_pattern: Any, blob_url_pattern: Any, failures: tuple[type[BaseException], ...],
) -> Any:
    already_present = {item.get("url") for item in _status_items_impl(baseline, "media")}
    old_signals = {(item.get("id"), item.get("code")) for item in _status_items_impl(baseline, "signals")}
    while True:
        path = _gemini_path_impl(await composer.url())
        chat = chat_path_pattern.fullmatch(path or "")
        if chat:
            identity = "c_" + chat.group(1)
            if attempt.chat_id is None:
                attempt.chat_id = identity
                if on_chat is not None:
                    await on_chat(identity)
                    composer.require_account()
            elif attempt.chat_id != identity:
                raise TaskApprovalBrowserUnavailable("The native media conversation changed.")
        elif path not in ("/app", "/app/") or attempt.chat_id is not None:
            raise TaskApprovalBrowserUnavailable("The native media conversation could not be verified.")
        status = await composer.evaluate("status")
        ready: dict[str, dict[str, Any]] = {}
        if attempt.chat_id:
            for item in _status_items_impl(status, "media"):
                url = item.get("url")
                if (item.get("kind") == composer.kind and item.get("ready") is True and isinstance(url, str)
                        and url not in already_present and _allowed_media_url_impl(url, blob_url_pattern)):
                    ready[url] = item
        if ready:
            assets = []
            for url, item in ready.items():
                content, mime_type = await composer.read_blob(url) if blob_url_pattern.fullmatch(url) else (None, item.get("mime_type"))
                assets.append({"kind": composer.kind, "url": url, "mime_type": mime_type,
                               "width": item.get("width"), "height": item.get("height"), "duration": item.get("duration"),
                               "content": content, "byte_size": len(content) if content is not None else None})
            return attempt.result("ready", media=tuple(assets))
        for item in _status_items_impl(status, "signals"):
            code = item.get("code")
            if (code in {"UPSTREAM_LIMIT_EXCEEDED", "UPSTREAM_REJECTED"}
                    or (code == "ARTIFACT_NOT_RETURNED" and composer.kind == "music")) \
                    and (item.get("id"), code) not in old_signals:
                msg = item.get("message")
                return attempt.result(
                    "rejected",
                    error_code=code,
                    error_message=msg if isinstance(msg, str) and msg.strip() else None,
                )
        await asyncio.sleep(_POLL_INTERVAL)
