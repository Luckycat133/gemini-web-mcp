"""Menu, attachment, and media-option configuration mixin for _Composer."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import sys
from typing import TYPE_CHECKING, Any

from .native_media_browser_helpers import (
    _InvalidNativeArgument,
    _VideoIntroAcknowledged,
    _read_blob_impl as _read_blob_helper,
)
from gemini_web_core.infrastructure.task_approval_browser import TaskApprovalBrowserUnavailable

_DEFAULT_UI_TIMEOUT = 60
_DEFAULT_MODEL_MENU_OPEN_TIMEOUT = 2.0
_DEFAULT_OPTION_MENU_OPEN_TIMEOUT = 2.0
_DEFAULT_TOOLS_MENU_OPEN_TIMEOUT = 4.0
_DEFAULT_POLL_INTERVAL = 0.4
_DEFAULT_MAX_BLOB_BYTES = 100 * 1024 * 1024
_DEFAULT_BLOB_CHUNK_BYTES = 64 * 1024
_DEFAULT_VIDEO_REFERENCE_INPUT = 'input[type="file"][accept="image/*,video/*"]'
_DEFAULT_MUSIC_REFERENCE_INPUT = 'input[type="file"][accept*="image"]'
_DEFAULT_FAILURES = (
    TaskApprovalBrowserUnavailable,
    OSError,
    KeyError,
    ValueError,
    TypeError,
    EOFError,
    asyncio.LimitOverrunError,
)


def _browser_setting(name: str, default: Any) -> Any:
    mod = sys.modules.get("src.infrastructure.native_media_browser")
    return getattr(mod, name, default) if mod is not None else default


class _ComposerOptionsMixin:
    kind: str
    video_intro_acknowledged: bool

    if TYPE_CHECKING:
        async def call(self, method: str, params: dict[str, Any] | None = None, *, page: bool = False) -> dict[str, Any]: ...
        async def evaluate(self, action: str, **values: Any) -> Any: ...
        async def _settle_menu_point(self, action: str, initial: Any, **values: Any) -> Any: ...
        async def wait(self, action: str, **values: Any) -> Any: ...
        async def hover(self, point: Any) -> None: ...
        async def click(self, point: Any) -> None: ...
        async def verify_browser_account(self, cookies: Mapping[str, str]) -> None: ...

    async def open_tools_for(self, target_action: str) -> Any:
        """Click the tools menu and retry once only if the menu remained closed."""
        ui_timeout = _browser_setting("_UI_TIMEOUT", _DEFAULT_UI_TIMEOUT)
        tools_timeout = _browser_setting("_TOOLS_MENU_OPEN_TIMEOUT", _DEFAULT_TOOLS_MENU_OPEN_TIMEOUT)
        poll_interval = _browser_setting("_POLL_INTERVAL", _DEFAULT_POLL_INTERVAL)
        async with asyncio.timeout(ui_timeout):
            for attempt in range(2):
                await self.click(await self.wait("tools"))
                if target_action == "media_tool" and self.kind == "music":
                    try:
                        async with asyncio.timeout(tools_timeout):
                            hovered_more = False
                            while True:
                                if (direct := await self.evaluate("media_tool")):
                                    if (settled := await self._settle_menu_point("media_tool", direct)):
                                        return settled
                                    continue
                                if not hovered_more and (more_point := await self.evaluate("more")):
                                    await self.hover(more_point)
                                    hovered_more = True
                                await asyncio.sleep(poll_interval)
                    except TimeoutError:
                        if not attempt and await self.evaluate("composer_menu_closed") is True:
                            continue
                        if (direct := await self.evaluate("media_tool")):
                            if (settled := await self._settle_menu_point("media_tool", direct)):
                                return settled
                        await self.hover(await self.wait("more"))
                        return await self.wait("media_tool")
                try:
                    async with asyncio.timeout(tools_timeout):
                        return await self.wait(target_action)
                except TimeoutError:
                    if not attempt and await self.evaluate("composer_menu_closed") is True:
                        continue
                    return await self.wait(target_action)
        raise TimeoutError

    async def attach_reference_image(self, paths: str | list[str], cookies: Mapping[str, str]) -> str:
        file_list = [paths] if isinstance(paths, str) else list(paths)
        matched_selector = await self.open_tools_for("reference_input")
        document = await self.call("DOM.getDocument", {"depth": 0}, page=True)
        selector = (
            matched_selector
            if isinstance(matched_selector, str) and matched_selector
            else (
                _browser_setting("_MUSIC_REFERENCE_INPUT", _DEFAULT_MUSIC_REFERENCE_INPUT)
                if self.kind == "music"
                else _browser_setting("_VIDEO_REFERENCE_INPUT", _DEFAULT_VIDEO_REFERENCE_INPUT)
            )
        )
        selected = await self.call("DOM.querySelectorAll", {
            "nodeId": document["root"]["nodeId"], "selector": selector,
        }, page=True)
        nodes = selected.get("nodeIds")
        if not isinstance(nodes, list) or len(nodes) != 1 or type(nodes[0]) is not int:
            raise TaskApprovalBrowserUnavailable("The native image upload input was not unique.")
        await self.verify_browser_account(cookies)
        await self.call("DOM.setFileInputFiles", {"nodeId": nodes[0], "files": file_list}, page=True)
        token = await self.wait("reference_token")
        if not isinstance(token, str) or len(token) > 8192:
            raise TaskApprovalBrowserUnavailable("The native reference preview was not verified.")
        if await self.evaluate("composer_menu_closed") is not True:
            await self.exit_menu()
        await self.wait("composer_menu_closed")
        return token

    async def exit_menu(self) -> None:
        for event in ("keyDown", "keyUp"):
            await self.call("Input.dispatchKeyEvent", {"type": event, "key": "Escape", "code": "Escape",
                                                       "windowsVirtualKeyCode": 27}, page=True)

    async def open_model_menu(self) -> Any:
        """Reopen a proven closed popup and reset a verified stale trigger once."""
        ui_timeout = _browser_setting("_UI_TIMEOUT", _DEFAULT_UI_TIMEOUT)
        model_menu_timeout = _browser_setting("_MODEL_MENU_OPEN_TIMEOUT", _DEFAULT_MODEL_MENU_OPEN_TIMEOUT)
        poll_interval = _browser_setting("_POLL_INTERVAL", _DEFAULT_POLL_INTERVAL)
        async with asyncio.timeout(ui_timeout):
            clicks = 0
            reset = False
            while True:
                if point := await self.evaluate("model_menu_open"):
                    if settled := await self._settle_menu_point("model_menu_open", point):
                        return settled
                    continue
                if await self.evaluate("model_menu_closed") is not True:
                    if clicks == 1 and not reset and await self.evaluate("model_menu_stale"):
                        if point := await self.evaluate("model_menu_stale"):
                            reset = True
                            await self.click(point)
                            continue
                    await asyncio.sleep(poll_interval)
                    continue
                if clicks == 2:
                    raise TimeoutError
                point = await self.wait("mode")
                if await self.evaluate("model_menu_closed") is not True:
                    await asyncio.sleep(poll_interval)
                    continue
                await self.click(point)
                clicks += 1
                try:
                    async with asyncio.timeout(model_menu_timeout):
                        return await self.wait("model_menu_open")
                except TimeoutError:
                    continue

    async def verify_model_selection(self) -> str:
        """Reopen only when a delayed selection callback closed the read-only popup."""
        ui_timeout = _browser_setting("_UI_TIMEOUT", _DEFAULT_UI_TIMEOUT)
        model_menu_timeout = _browser_setting("_MODEL_MENU_OPEN_TIMEOUT", _DEFAULT_MODEL_MENU_OPEN_TIMEOUT)
        async with asyncio.timeout(ui_timeout):
            for attempt in range(2):
                await self.open_model_menu()
                try:
                    async with asyncio.timeout(model_menu_timeout):
                        token = await self.wait("model_checked")
                except TimeoutError:
                    if not attempt and await self.evaluate("model_menu_closed") is True:
                        continue
                    token = await self.wait("model_checked")
                if not isinstance(token, str) or len(token) > 512:
                    raise TaskApprovalBrowserUnavailable("The checked model could not be verified.")
                return token
        raise TimeoutError

    async def accept_video_intro(self, point: Any) -> None:
        if self.video_intro_acknowledged:
            raise TaskApprovalBrowserUnavailable("The Gemini video introduction did not close.")
        self.video_intro_acknowledged = True
        await self.click(point)
        await self.wait("video_intro_closed")

    async def video_control(self, action: str, **values: Any) -> Any:
        result = await self.wait(action, **values)
        await self.check_video_intro(result)
        return result

    async def check_video_intro(self, result: Any) -> None:
        if isinstance(result, dict) and result.get("intro"):
            await self.accept_video_intro(result["intro"])
            raise _VideoIntroAcknowledged

    async def video_state(self, action: str, **values: Any) -> Any:
        result = await self.evaluate(action, **values)
        await self.check_video_intro(result)
        return result

    async def open_video_option_menu(self, option: str) -> None:
        ui_timeout = _browser_setting("_UI_TIMEOUT", _DEFAULT_UI_TIMEOUT)
        option_timeout = _browser_setting("_OPTION_MENU_OPEN_TIMEOUT", _DEFAULT_OPTION_MENU_OPEN_TIMEOUT)
        async with asyncio.timeout(ui_timeout):
            if await self.video_state("video_option_open", option=option) is True:
                return
            if await self.video_state("video_option_closed", option=option) is not True:
                await self.video_control("video_option_open", option=option)
                return
            for attempt in range(2):
                await self.click(await self.video_control("video_option_menu", option=option))
                try:
                    async with asyncio.timeout(option_timeout):
                        await self.video_control("video_option_open", option=option)
                        return
                except TimeoutError:
                    if await self.video_state("video_option_closed", option=option) is not True:
                        await self.video_control("video_option_open", option=option)
                        return
                    if attempt:
                        raise

    async def wait_video_options(self) -> None:
        while True:
            try:
                await self.video_control("video_options")
                return
            except _VideoIntroAcknowledged:
                continue

    async def configure_video_option(self, option: str, *, select: bool) -> None:
        while True:
            try:
                if select:
                    if await self.evaluate("video_option_menu_disabled", option=option) is True:
                        raise _InvalidNativeArgument(
                            f"Gemini Web disabled the video {option} control for the current configuration."
                        )
                    await self.open_video_option_menu(option)
                    if await self.evaluate("video_option_checked", option=option) is not True:
                        if await self.evaluate("video_option_target_disabled", option=option) is True:
                            await self.exit_menu()
                            raise _InvalidNativeArgument(
                                f"Gemini Web disabled the requested video {option} option for the current configuration."
                            )
                        target = await self.video_control("video_option_target", option=option)
                        await self.click(target)
                    await self.exit_menu()
                    await self.video_control("video_option_closed", option=option)
                await self.open_video_option_menu(option)
                await self.video_control("video_option_checked", option=option)
                await self.exit_menu()
                await self.video_control("video_option_closed", option=option)
                return
            except _VideoIntroAcknowledged:
                continue

    async def select_thinking_level(self) -> None:
        try:
            # Verify the selected model and wait for its menu to close before opening its submenu.
            await self.verify_model_selection()
            await self.exit_menu()
            await self.wait("model_menu_closed")
            await self.open_model_menu()
            await self.hover(await self.wait("thinking_menu"))
            await self.click(await self.wait("thinking_target"))
            await self.exit_menu()
            await self.exit_menu()
            await self.wait("model_menu_closed")
            await self.open_model_menu()
            await self.hover(await self.wait("thinking_menu"))
            await self.wait("thinking_checked")
            await self.exit_menu()
            await self.exit_menu()
            await self.wait("model_menu_closed")
        except TimeoutError:
            raise TaskApprovalBrowserUnavailable("The requested native media thinking level was not verified.") from None

    async def configure_music_option(self, option: str, *, select: bool) -> str:
        await self.click(await self.wait("music_option_menu", option=option))
        if select and await self.evaluate("music_option_checked", option=option) is not True:
            await self.click(await self.wait("music_option_target", option=option))
        await self.exit_menu()
        await self.click(await self.wait("music_option_menu", option=option))
        await self.wait("music_option_checked", option=option)
        await self.exit_menu()
        token = await self.wait("music_option_token", option=option)
        if not isinstance(token, str) or len(token) > 512:
            raise TaskApprovalBrowserUnavailable("The music option state was not verified.")
        return token

    async def read_blob(self, url: str) -> tuple[bytes, str]:
        return await _read_blob_helper(
            self,
            url,
            max_blob_bytes=_browser_setting("_MAX_BLOB_BYTES", _DEFAULT_MAX_BLOB_BYTES),
            chunk_bytes=_browser_setting("_BLOB_CHUNK_BYTES", _DEFAULT_BLOB_CHUNK_BYTES),
            failures=_browser_setting("_FAILURES", _DEFAULT_FAILURES),
        )
