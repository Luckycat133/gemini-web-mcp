"""Submit one media request through Gemini's native browser composer."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from functools import lru_cache
from importlib.resources import files
import inspect
import json
import math
import re
from typing import Any, Literal, cast

from .native_media_browser_helpers import (
    NativeMediaObservation as NativeMediaObservation,
    _Attempt as _Attempt,
    _InvalidNativeArgument as _InvalidNativeArgument,
    _MAX_REFERENCE_BYTES as _MAX_REFERENCE_BYTES,
    _MAX_VIDEO_REFERENCE_BYTES as _MAX_VIDEO_REFERENCE_BYTES,
    _VIDEO_EXTENSIONS as _VIDEO_EXTENSIONS,
    _VideoIntroAcknowledged as _VideoIntroAcknowledged,
    _allowed_media_url_impl as _allowed_media_url_helper,
    _gemini_path_impl as _gemini_path,
    _is_point_dict_impl as _is_point_dict_helper,
    _observe_generation_impl as _observe_generation_helper,
    _settle_menu_point_impl as _settle_menu_point_helper,
    _status_items_impl as _status_items,
    _validate_native_media_inputs as _validate_native_media_inputs,
)
from .native_media_composer import _ComposerOptionsMixin
from gemini_web_core.infrastructure.task_approval_browser import (
    TaskApprovalBrowserUnavailable, _DevToolsPipe, _chrome_executable, _cookie_parameters, _open_browser, _ready_context,
)

_COMPOSER_URL = "https://gemini.google.com/app"
_CDP_TIMEOUT = 12
_NAVIGATION_TIMEOUT = 60
_UI_TIMEOUT = 60
_EDITOR_FOCUS_TIMEOUT = 2.0
_MODEL_MENU_OPEN_TIMEOUT = 2.0
_OPTION_MENU_OPEN_TIMEOUT = 2.0
_TOOLS_MENU_OPEN_TIMEOUT = 4.0
_POLL_INTERVAL = 0.4
_MENU_SETTLE_INTERVAL = 0.06
_MENU_SETTLE_TOLERANCE_PX = 2.0
_MENU_SETTLE_MAX_POLLS = 10
_ADAPTIVE_POLL_RAMP = (0.05, 0.08, 0.12, 0.20)


def _poll_delay(attempt: int, base: float) -> float:
    if base <= 0.05:
        return base
    if attempt < len(_ADAPTIVE_POLL_RAMP):
        return min(_ADAPTIVE_POLL_RAMP[attempt], base)
    return base


@lru_cache(maxsize=1)
def _load_media_browser_script() -> str:
    return files("src").joinpath("data/native_media_browser.js").read_text(encoding="utf-8")
_ANIMATED_MENU_ACTIONS = frozenset({
    "media_tool",
    "model_menu_open",
    "music_option_target",
    "video_option_target",
    "thinking_target",
})
_MAX_BLOB_BYTES = 100 * 1024 * 1024
_VIDEO_REFERENCE_INPUT = 'input[type="file"][accept="image/*,video/*"]'
_MUSIC_REFERENCE_INPUT = 'input[type="file"][accept*="image"]'
_BLOB_CHUNK_BYTES = 64 * 1024
_CHAT_PATH = re.compile(r"/app/([a-f0-9]{16})")
_BLOB_URL = re.compile(r"blob:https://gemini\.google\.com/[0-9a-f-]{36}")
_FAILURES = (TaskApprovalBrowserUnavailable, OSError, KeyError, ValueError, TypeError, EOFError, asyncio.LimitOverrunError)


def _allowed_media_url(url: str) -> bool:
    return _allowed_media_url_helper(url, _BLOB_URL)


class _Composer(_ComposerOptionsMixin):
    def __init__(self, pipe: _DevToolsPipe, script: str, kind: str, model: str, account_matches: Callable[[], bool],
                 *, duration_seconds: int | None, aspect_ratio: str | None, thinking_level: str,
                 output_format: str | None = None,
                 music_duration: str | None = None, music_vocals: str | None = None,
                 music_genre: str | None = None, reference_required: bool = False,
                 reference_count: int = 0, has_video_reference: bool = False):
        self.pipe, self.script, self.kind, self.model = pipe, script, kind, model
        self.account_matches = account_matches
        self.options = {"duration_seconds": duration_seconds, "aspect_ratio": aspect_ratio, "thinking_level": thinking_level,
                        "output_format": output_format,
                        "music_duration": music_duration, "music_vocals": music_vocals, "music_genre": music_genre,
                        "reference_required": reference_required,
                        "reference_count": reference_count if reference_count > 0 else (1 if reference_required else 0),
                        "has_video_reference": has_video_reference}
        self.session: str | None = None
        self.world: int | None = None
        self.frame_url: str | None = None
        self.browser_context: str | None = None
        self.video_intro_acknowledged = False

    def require_account(self) -> None:
        if self.account_matches() is not True:
            raise TaskApprovalBrowserUnavailable("The account changed during native media generation.")

    async def call(self, method: str, params: dict[str, Any] | None = None, *, page: bool = False) -> dict[str, Any]:
        self.require_account()
        # Do not spawn a wait_for child here: on 3.11 its completion can
        # swallow the outer composer or focus deadline.
        async with asyncio.timeout(_NAVIGATION_TIMEOUT if method == "Page.navigate" else _CDP_TIMEOUT):
            value = await self.pipe.call(method, params, session=self.session if page else None)
        self.require_account()
        return value

    async def navigate(self, cookies: Mapping[str, str]) -> None:
        context = await self.call("Target.createBrowserContext")
        self.browser_context = context["browserContextId"]
        params = _cookie_parameters(cookies)
        await self.call("Storage.setCookies", {"browserContextId": self.browser_context, "cookies": params})
        target = await self.call("Target.createTarget", {"url": "about:blank", "browserContextId": self.browser_context})
        attached = await self.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})
        self.session = attached["sessionId"]
        if isinstance(self.pipe, _DevToolsPipe):
            with suppress(Exception):
                version = await self.call("Browser.getVersion")
                ua = str(version.get("userAgent") or "")
                if "HeadlessChrome/" in ua:
                    await self.call(
                        "Emulation.setUserAgentOverride",
                        {"userAgent": ua.replace("HeadlessChrome/", "Chrome/"), "platform": "MacIntel"},
                        page=True,
                    )
        await self.call("Emulation.setDeviceMetricsOverride", {
            "width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False,
        }, page=True)
        for attempt in range(2):
            try:
                navigation = await self.call("Page.navigate", {"url": _COMPOSER_URL}, page=True)
                if navigation.get("errorText") == "net::ERR_TIMED_OUT":
                    raise TimeoutError
                if navigation.get("errorText") or navigation.get("isDownload"):
                    raise TaskApprovalBrowserUnavailable("The Gemini composer did not open.")
                async with asyncio.timeout(_UI_TIMEOUT):
                    nav_attempt = 0
                    while (await self.url()) == "about:blank":
                        await asyncio.sleep(_poll_delay(nav_attempt, _POLL_INTERVAL))
                        nav_attempt += 1
                    if _gemini_path(self.frame_url or "") not in ("/app", "/app/"):
                        raise TaskApprovalBrowserUnavailable("The signed-in Gemini composer was not observed.")
                    await self.refresh_world()
                    await self.wait("tools")
                return
            except TimeoutError:
                if attempt:
                    raise
                self.frame_url, self.world = None, None

    async def url(self) -> str:
        result = await self.call("Page.getFrameTree", page=True)
        address = result["frameTree"]["frame"]["url"]
        if not isinstance(address, str):
            raise TaskApprovalBrowserUnavailable("Chrome did not verify the Gemini URL.")
        if address != self.frame_url:
            self.frame_url, self.world = address, None
        return address

    async def refresh_world(self) -> None:
        if self.world is None:
            assert self.session is not None and self.frame_url is not None
            self.require_account()
            async with asyncio.timeout(_CDP_TIMEOUT):
                self.world = await _ready_context(self.pipe, self.frame_url, self.session)
            self.require_account()

    async def evaluate(self, action: str, **values: Any) -> Any:
        await self.refresh_world()
        arguments = {"action": action, "kind": self.kind, "model": self.model, **self.options, **values}
        reply = await self.call("Runtime.evaluate", {
            "expression": f"({self.script})({json.dumps(arguments, allow_nan=False)})",
            "contextId": self.world, "awaitPromise": True, "returnByValue": True,
        }, page=True)
        result = reply.get("result")
        if "exceptionDetails" in reply or not isinstance(result, dict):
            raise TaskApprovalBrowserUnavailable("The native media composer returned an unverified result.")
        return result.get("value")

    @staticmethod
    def _is_point_dict(value: Any) -> bool:
        return _is_point_dict_helper(value)

    async def _settle_menu_point(self, action: str, initial: Any, **values: Any) -> Any:
        """Wait until an animated popup menu target's {x, y} stabilizes within <2px (bounded)."""
        return await _settle_menu_point_helper(
            self,
            action,
            initial,
            poll_interval=_POLL_INTERVAL,
            ui_timeout=_UI_TIMEOUT,
            settle_interval=_MENU_SETTLE_INTERVAL,
            tolerance_px=_MENU_SETTLE_TOLERANCE_PX,
            max_polls=_MENU_SETTLE_MAX_POLLS,
            **values,
        )

    async def wait(self, action: str, **values: Any) -> Any:
        async with asyncio.timeout(_UI_TIMEOUT):
            attempt = 0
            while True:
                result = await self.evaluate(action, **values)
                if result:
                    if action in _ANIMATED_MENU_ACTIONS:
                        settled = await self._settle_menu_point(action, result, **values)
                        if settled:
                            return settled
                        continue
                    return result
                if action in {"tools", "mode", "video_option_menu", "music_option_menu", "send"}:
                    if point := await self.evaluate("tooltip_dismiss"):
                        if isinstance(point, dict) and point.get("click") is True:
                            await self.click(point)
                        else:
                            await self.hover(point)
                if self.kind == "video" and action in {
                    "editor", "editor_focused", "send", "reference_input", "reference_token", "composer_menu_closed",
                }:
                    entry = await self.evaluate("tool_entry")
                    if isinstance(entry, dict) and entry.get("intro"):
                        await self.accept_video_intro(entry["intro"])
                await asyncio.sleep(_poll_delay(attempt, _POLL_INTERVAL))
                attempt += 1

    @staticmethod
    def checked_point(point: Any) -> tuple[float, float]:
        if not isinstance(point, dict) or not all(type(point.get(axis)) in (int, float)
                and math.isfinite(point[axis]) and point[axis] >= 0 for axis in ("x", "y")):
            raise TaskApprovalBrowserUnavailable("The expected Gemini control was not verified.")
        return float(point["x"]), float(point["y"])

    async def hover(self, point: Any) -> None:
        x, y = self.checked_point(point)
        await self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, page=True)

    async def click(self, point: Any) -> None:
        x, y = self.checked_point(point)
        await self.hover(point)
        for event, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            await self.call("Input.dispatchMouseEvent", {
                "type": event, "x": x, "y": y, "button": "left", "buttons": buttons, "clickCount": 1,
            }, page=True)

    async def verify_browser_account(self, cookies: Mapping[str, str]) -> None:
        actual = await self.call("Storage.getCookies", {"browserContextId": self.browser_context})
        expected = cookies.get("__Secure-1PSID")
        values = {item.get("value") for item in actual["cookies"] if item.get("name") == "__Secure-1PSID"}
        if not expected or values != {expected}:
            raise TaskApprovalBrowserUnavailable("The browser did not retain the verified Gemini account.")

    async def focus_empty_editor(self, cookies: Mapping[str, str]) -> None:
        async with asyncio.timeout(_UI_TIMEOUT):
            await self.click(await self.wait("editor"))
            for attempt in range(2):
                try:
                    async with asyncio.timeout(_EDITOR_FOCUS_TIMEOUT):
                        await self.wait("editor_focused")
                    return
                except TimeoutError:
                    if attempt:
                        raise
                    await self.verify_browser_account(cookies)
                    if await self.evaluate("editor_focused") is True:
                        return
                    point = await self.evaluate("editor")
                    if not point:
                        raise TaskApprovalBrowserUnavailable("The empty Gemini editor could not be verified.")
                    await self.click(point)


async def _observe_generation(composer: _Composer, attempt: _Attempt, baseline: Any,
                              on_chat: Callable[[str], Awaitable[None]] | None) -> NativeMediaObservation:
    return cast(
        NativeMediaObservation,
        await _observe_generation_helper(
            composer, attempt, baseline, on_chat,
            chat_path_pattern=_CHAT_PATH, blob_url_pattern=_BLOB_URL, failures=_FAILURES,
        ),
    )


async def run_native_media_browser(kind: Literal["music", "video"], prompt: str, model_label: str,
                                   cookies: Mapping[str, str], *,
                                   on_chat: Callable[[str], Awaitable[None]] | None = None,
                                   account_matches: Callable[[], bool], duration_seconds: int | None = None,
                                   aspect_ratio: str | None = None, thinking_level: str = "standard",
                                   output_format: str | None = None,
                                   music_duration: str | None = None, music_vocals: str | None = None,
                                   music_genre: str | None = None,
                                   reference_image_path: str | None = None,
                                   reference_paths: list[str] | None = None) -> NativeMediaObservation:
    """Send once from an empty exact composer, preserving whether submission was attempted."""
    attempt = _Attempt()
    validated = _validate_native_media_inputs(
        kind,
        prompt,
        model_label,
        duration_seconds=duration_seconds,
        aspect_ratio=aspect_ratio,
        thinking_level=thinking_level,
        output_format=output_format,
        music_duration=music_duration,
        music_vocals=music_vocals,
        music_genre=music_genre,
        reference_image_path=reference_image_path,
        reference_paths=reference_paths,
    )
    if validated is None:
        return attempt.result(error_code="INVALID_ARGUMENT")
    references, has_video_reference, level = validated
    try:
        if account_matches() is not True:
            raise TaskApprovalBrowserUnavailable("The native media account could not be verified.")
        script = _load_media_browser_script()
        attempt.stage = "open_composer"
        open_kwargs = {"stealth": True} if "stealth" in inspect.signature(_open_browser).parameters else {}
        async with _open_browser(_chrome_executable(), **open_kwargs) as pipe:
            uploaded_reference_token: str | None = None
            composer = _Composer(pipe, script, kind, model_label, account_matches, duration_seconds=duration_seconds,
                                 aspect_ratio=aspect_ratio, thinking_level=level, output_format=output_format,
                                 music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
                                 reference_required=bool(references), reference_count=len(references),
                                 has_video_reference=has_video_reference)
            await composer.navigate(cookies)
            attempt.stage = "open_tools"
            media_tool_point = await composer.open_tools_for("media_tool")
            await composer.click(media_tool_point)
            attempt.stage = "media_tool"
            try:
                async with asyncio.timeout(_TOOLS_MENU_OPEN_TIMEOUT):
                    tool_entry = await composer.wait("tool_entry")
            except TimeoutError:
                if await composer.evaluate("tool_unselected") is True:
                    if (retry_point := await composer.evaluate("media_tool")):
                        if (settled_retry := await composer._settle_menu_point("media_tool", retry_point)):
                            await composer.click(settled_retry)
                    elif await composer.evaluate("composer_menu_closed") is True:
                        await composer.click(await composer.open_tools_for("media_tool"))
                tool_entry = await composer.wait("tool_entry")
            if not isinstance(tool_entry, dict):
                raise TaskApprovalBrowserUnavailable("The native media tool was not verified.")
            if tool_entry.get("intro"):
                attempt.stage = "media_intro"
                await composer.accept_video_intro(tool_entry["intro"])
            if kind == "video":
                attempt.stage = "video_options"
                await composer.wait_video_options()
                if references:
                    attempt.stage = "video_reference"
                    uploaded_reference_token = await composer.attach_reference_image(
                        [str(item) for item in references], cookies
                    )
                if not has_video_reference:
                    video_steps = ("format", "aspect") if output_format == "gif" else ("duration", "aspect", "format")
                    for option in video_steps:
                        attempt.stage = f"video_{option}"
                        await composer.configure_video_option(option, select=True)
            elif kind == "music" and references:
                attempt.stage = "music_options"
                uploaded_reference_token = await composer.attach_reference_image(
                    [str(item) for item in references], cookies
                )
            attempt.stage = "edit_prompt"
            await composer.focus_empty_editor(cookies)
            prompt = prompt.replace("\r\n", "\n")
            await composer.call("Input.insertText", {"text": prompt}, page=True)
            if kind == "music":
                attempt.stage = "music_options"
                await composer.wait("music_options")
                for option, value in (("duration", music_duration), ("vocals", music_vocals), ("genre", music_genre)):
                    if value is not None:
                        attempt.stage = f"music_{option}"
                        await composer.configure_music_option(option, select=True)
            attempt.stage = "model_selection"
            await composer.click(await composer.open_model_menu())
            await composer.exit_menu()
            await composer.wait("model_menu_closed")
            if thinking_level.strip().lower() not in {"standard", "标准"}:
                attempt.stage = "thinking_level"
                await composer.select_thinking_level()
                attempt.stage = "model_selection"
            model_token = await composer.verify_model_selection()
            attempt.selected_model_verified = True
            await composer.exit_menu()
            await composer.wait("model_menu_closed")
            if kind == "video" and not has_video_reference:
                attempt.stage = "video_format"
                await composer.configure_video_option("format", select=False)
            music_tokens: dict[str, str] = {}
            if kind == "music":
                for option, value in (("duration", music_duration), ("vocals", music_vocals), ("genre", music_genre)):
                    if value is not None:
                        attempt.stage = f"music_{option}"
                        music_tokens[option] = await composer.configure_music_option(option, select=False)
            attempt.stage = "verify_composer"
            reference_token = await composer.wait("reference_token") if references else None
            if reference_token != uploaded_reference_token:
                raise TaskApprovalBrowserUnavailable("The native reference changed before submission.")
            baseline = await composer.evaluate("status")
            _status_items(baseline, "media")
            _status_items(baseline, "signals")
            await composer.verify_browser_account(cookies)
            await composer.wait("tool_selected")
            point = await composer.wait("send", prompt=prompt, model_token=model_token, music_tokens=music_tokens,
                                        reference_token=reference_token)
            composer.require_account()
            attempt.stage = "send"
            attempt.submitted = True
            await composer.click(point)
            attempt.stage = "observe"
            return await _observe_generation(composer, attempt, baseline, on_chat)
    except _InvalidNativeArgument as error:
        return attempt.result(error_code="INVALID_ARGUMENT", error_message=str(error))
    except TimeoutError:
        return attempt.result(error_code="TIMED_OUT")
    except _FAILURES:
        return attempt.result(error_code="UPSTREAM_CHANGED" if attempt.submitted else "CAPABILITY_UNAVAILABLE")
