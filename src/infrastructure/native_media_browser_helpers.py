"""Helper utilities extracted from native_media_browser."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from gemini_web_core.constants import resolve_thinking_level_id
from gemini_web_core.infrastructure.task_approval_browser import TaskApprovalBrowserUnavailable
from ..services.media_generation import MUSIC_GENRES

_MAX_REFERENCE_BYTES = 25 * 1024 * 1024
_MAX_VIDEO_REFERENCE_BYTES = 100 * 1024 * 1024
_VIDEO_EXTENSIONS = frozenset({".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"})


@dataclass(frozen=True)
class NativeMediaObservation:
    state: Literal["ready", "rejected", "unverified"] = "unverified"
    chat_id: str | None = None
    selected_model_verified: bool = False
    media: tuple[dict[str, Any], ...] = ()
    error_code: str | None = None
    submitted: bool = False
    stage: str | None = None
    error_message: str | None = None


@dataclass
class _Attempt:
    chat_id: str | None = None
    selected_model_verified: bool = False
    submitted: bool = False
    stage: str = "request"

    def result(
        self,
        state: Literal["ready", "rejected", "unverified"] = "unverified",
        *,
        media: tuple[dict[str, Any], ...] = (),
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> NativeMediaObservation:
        return NativeMediaObservation(
            state,
            self.chat_id,
            self.selected_model_verified,
            media,
            error_code,
            self.submitted,
            self.stage,
            error_message,
        )


class _VideoIntroAcknowledged(Exception):
    """Reopen a native composer menu that was interrupted by the introduction."""


class _InvalidNativeArgument(Exception):
    """Fail fast when Gemini Web disables a requested option for the active inputs."""


def _validate_native_media_inputs(
    kind: str,
    prompt: str,
    model_label: str,
    *,
    duration_seconds: int | None,
    aspect_ratio: str | None,
    thinking_level: str,
    output_format: str | None,
    music_duration: str | None,
    music_vocals: str | None,
    music_genre: str | None,
    reference_image_path: str | None,
    reference_paths: list[str] | None,
) -> tuple[list[Path], bool, str] | None:
    """Validate and resolve native media composer arguments and local reference paths."""
    if reference_image_path is not None and reference_paths is not None:
        return None
    raw_refs: list[str] = (
        [reference_image_path]
        if reference_image_path is not None
        else list(reference_paths)
        if reference_paths is not None
        else []
    )
    references: list[Path] = []
    has_video_reference = False
    if raw_refs:
        try:
            if kind == "music" and len(raw_refs) != 1:
                return None
            image_refs = 0
            video_refs = 0
            for raw_item in raw_refs:
                if not isinstance(raw_item, str):
                    return None
                resolved = Path(raw_item).expanduser().resolve(strict=True)
                is_vid = resolved.suffix.lower() in _VIDEO_EXTENSIONS
                if is_vid:
                    if kind != "video":
                        return None
                    video_refs += 1
                    max_bytes = _MAX_VIDEO_REFERENCE_BYTES
                else:
                    image_refs += 1
                    max_bytes = _MAX_REFERENCE_BYTES
                if not resolved.is_file() or not 0 < resolved.stat().st_size <= max_bytes:
                    return None
                references.append(resolved)
            if image_refs > 5 or video_refs > 1:
                return None
            has_video_reference = video_refs > 0
        except (OSError, ValueError):
            return None
    level = {1: "low", 4: "medium", 2: "high"}.get(resolve_thinking_level_id(thinking_level) or 0)
    if (
        kind not in ("music", "video")
        or not prompt.strip()
        or not model_label.strip()
        or level is None
        or (kind != "video" and (duration_seconds is not None or aspect_ratio is not None or output_format is not None))
        or (kind != "music" and (music_duration is not None or music_vocals is not None or music_genre is not None))
        or music_duration not in (None, "short", "standard")
        or music_vocals not in (None, "instrumental", "vocals", "auto")
        or (music_genre is not None and music_genre not in MUSIC_GENRES)
        or (duration_seconds is not None and (type(duration_seconds) is not int or duration_seconds not in (10, 15)))
        or aspect_ratio not in (None, "16:9", "9:16")
        or output_format not in (None, "video", "gif")
        or (output_format == "gif" and duration_seconds is not None)
        or (has_video_reference and (duration_seconds is not None or aspect_ratio is not None or output_format is not None))
    ):
        return None
    return references, has_video_reference, level


async def _read_blob_impl(
    composer: Any,
    url: str,
    *,
    max_blob_bytes: int,
    chunk_bytes: int,
    failures: tuple[type[BaseException], ...],
) -> tuple[bytes, str]:
    try:
        info = await composer.evaluate("load_blob", url=url)
        if not isinstance(info, dict):
            raise TaskApprovalBrowserUnavailable("The generated browser object could not be read.")
        length, mime_type = info.get("size"), info.get("mime_type")
        if type(length) is not int or not 0 < length <= max_blob_bytes or not isinstance(mime_type, str):
            raise TaskApprovalBrowserUnavailable("The generated browser object size could not be verified.")
        result = bytearray()
        for offset in range(0, length, chunk_bytes):
            size = min(length - offset, chunk_bytes)
            encoded = await composer.evaluate("blob_chunk", offset=offset, size=size)
            if not isinstance(encoded, str) or len(encoded) != (size + 2) // 3 * 4:
                raise TaskApprovalBrowserUnavailable("The browser media segment could not be verified.")
            chunk = base64.b64decode(encoded, validate=True)
            if len(chunk) != size:
                raise TaskApprovalBrowserUnavailable("The browser media segment size did not match.")
            result.extend(chunk)
        return bytes(result), mime_type
    finally:
        with suppress(TimeoutError, *failures):
            await composer.evaluate("clear_blob")

_ANIMATED_MENU_ACTIONS = frozenset({
    "media_tool",
    "model_menu_open",
    "music_option_target",
    "video_option_target",
    "thinking_target",
})
_POLL_INTERVAL = 0.4
_ADAPTIVE_OBSERVE_RAMP = (0.05, 0.10, 0.15, 0.25)
_MENU_SETTLE_INTERVAL = 0.06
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
    poll_attempt = 0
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
        delay = _ADAPTIVE_OBSERVE_RAMP[poll_attempt] if poll_attempt < len(_ADAPTIVE_OBSERVE_RAMP) else _POLL_INTERVAL
        await asyncio.sleep(min(delay, _POLL_INTERVAL))
        poll_attempt += 1
