"""Tests for Web media output_format, music_genre parity, Web model listing, and auto Deep Research resolution."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp import Client
import pytest

from src import skill_server
from src.adapters import MCPServer
from src.domain import CleanupObservation, CleanupState, DomainResult, LongOperationData, OperationState
from src.onboarding import domain_result_from_call
from src.services import background
from src.services.media_generation import (
    VideoModeUnavailable,
    generate_media_response,
    video_options_error,
)
from src.surfaces import function
from src.tools import manage as manage_tools
from src.tools.media import register_media_tools


# ---------------------------------------------------------------------------
# 1. Web media output_format validation & scope forwarding
# ---------------------------------------------------------------------------


def test_output_format_validation_rules():
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="image",
    ) is None
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
    ) is None
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="video",
    )

    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, output_format="video",
    ) is None
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
    ) is None
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, output_format="gif",
    )
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, output_format="image",
    )

    assert video_options_error(
        media_type="music", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
    )


def test_image_and_video_output_format_reach_generation_scopes_safely():
    events: list[tuple] = []

    class ModernClient:
        @contextmanager
        def image_generation_scope(self, *, aspect_ratio=None, output_format=None):
            events.append(("image_enter", aspect_ratio, output_format))
            try:
                yield
            finally:
                events.append(("image_exit",))

        @contextmanager
        def video_generation_scope(self, *, duration_seconds=None, aspect_ratio=None, output_format=None):
            events.append(("video_enter", duration_seconds, aspect_ratio, output_format))
            try:
                yield
            finally:
                events.append(("video_exit",))

        async def generate_content_stream(self, **_kwargs):
            events.append(("generate",))
            yield SimpleNamespace(metadata=["c_media", "r_media"], rcid="rc_media")

    class LegacyClient:
        @contextmanager
        def image_generation_scope(self):
            events.append(("legacy_image_enter",))
            yield

        @contextmanager
        def video_generation_scope(self):
            events.append(("legacy_video_enter",))
            yield

        async def generate_content_stream(self, **_kwargs):
            events.append(("generate",))
            yield SimpleNamespace(metadata=["c_media", "r_media"], rcid="rc_media")

    def cleanup(*_a, **_kw):
        return CleanupObservation(state=CleanupState.PENDING, upstream_chat_id="c_media")

    asyncio.run(generate_media_response(
        ModernClient(), arguments={}, schedule_cleanup=cleanup,
        retain_chat=False, delete_after_seconds=None, source="test",
        media_type="image", aspect_ratio="16:9", output_format="gif",
    ))
    assert events == [("image_enter", "16:9", "gif"), ("generate",), ("image_exit",)]

    events.clear()
    asyncio.run(generate_media_response(
        ModernClient(), arguments={}, schedule_cleanup=cleanup,
        retain_chat=False, delete_after_seconds=None, source="test",
        media_type="video", duration_seconds=None, aspect_ratio="9:16", output_format="gif",
    ))
    assert events == [("video_enter", None, "9:16", "gif"), ("generate",), ("video_exit",)]

    # Legacy fake image client without output_format kwarg stays compatible.
    events.clear()
    asyncio.run(generate_media_response(
        LegacyClient(), arguments={}, schedule_cleanup=cleanup,
        retain_chat=False, delete_after_seconds=None, source="test",
        media_type="image", output_format="gif",
    ))
    assert events == [("legacy_image_enter",), ("generate",)]

    # Legacy fake video client without output_format kwarg refuses explicit output_format="gif".
    events.clear()
    with pytest.raises(VideoModeUnavailable, match="output_format"):
        asyncio.run(generate_media_response(
            LegacyClient(), arguments={}, schedule_cleanup=cleanup,
            retain_chat=False, delete_after_seconds=None, source="test",
            media_type="video", output_format="gif",
        ))
    assert events == []


def test_output_format_gif_reaches_background_from_function_full_primary_and_compact(monkeypatch):
    handle = "op_" + "c" * 32
    submit = AsyncMock(return_value=DomainResult.success(LongOperationData(
        operation="media", state=OperationState.ACCEPTED, operation_id=handle,
    )))
    monkeypatch.setattr(function, "submit_media", submit)
    monkeypatch.setattr(background, "submit_media", submit)
    primary = MCPServer("primary-output-format")
    register_media_tools(primary)

    async def run():
        cases = (
            (function.mcp, "generate-image", {"prompt": "Animated icon", "output_format": "gif"}),
            (function.mcp, "generate-video", {"prompt": "Looping wave", "output_format": "gif"}),
            (function.build_server(full=True), "gemini_generate_image", {"prompt": "Animated icon", "output_format": "gif"}),
            (function.build_server(full=True), "gemini_generate_video", {"prompt": "Looping wave", "output_format": "gif"}),
            (primary, "gemini_generate_media", {"prompt": "Animated icon", "media_type": "image", "output_format": "gif"}),
            (skill_server.mcp, "create", {"prompt": "Looping wave", "type": "video", "output_format": "gif"}),
        )
        for server, tool_name, payload in cases:
            async with Client(server, mode="auto", cache=None) as client:
                registered = {tool.name: tool for tool in (await client.list_tools()).tools}[tool_name]
                assert "output_format" in registered.input_schema["properties"]
                response = await client.call_tool(tool_name, payload)
                assert domain_result_from_call(response)["data"]["operation_id"] == handle

    asyncio.run(run())
    assert submit.await_count == 6
    assert all(call.args[0]["output_format"] == "gif" for call in submit.await_args_list)


# ---------------------------------------------------------------------------
# 2. music_genre parity on skill_server.create
# ---------------------------------------------------------------------------


def test_skill_server_create_forwards_and_validates_music_genre(monkeypatch):
    handle = "op_" + "d" * 32
    submit = AsyncMock(return_value=DomainResult.success(LongOperationData(
        operation="create", state=OperationState.ACCEPTED, operation_id=handle,
    )))
    monkeypatch.setattr(background, "submit_media", submit)

    async def run():
        async with Client(skill_server.mcp, mode="auto", cache=None) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert "music_genre" in tools["create"].input_schema["properties"]

            ok = await client.call_tool("create", {
                "prompt": "Warm sunset guitar",
                "type": "music",
                "music_duration": "short",
                "music_vocals": "instrumental",
                "music_genre": "lofi",
            })
            assert domain_result_from_call(ok)["ok"] is True

            bad_media = await client.call_tool("create", {
                "prompt": "A landscape",
                "type": "image",
                "music_genre": "lofi",
            })
            assert domain_result_from_call(bad_media)["ok"] is False

    asyncio.run(run())
    submit.assert_awaited_once()
    submitted = submit.await_args.args[0]
    assert submitted["music_duration"] == "short"
    assert submitted["music_vocals"] == "instrumental"
    assert submitted["music_genre"] == "lofi"


# ---------------------------------------------------------------------------
# 3. gemini_list_models lists Web models and retired argon -> carbon note
# ---------------------------------------------------------------------------


def test_gemini_list_models_includes_web_models_and_argon_note(monkeypatch):
    class FakeClient:
        def list_models(self):
            return [
                SimpleNamespace(display_name="4 Hydrogen", model_name="gemini-4-hydrogen", is_available=True, description="Fast"),
                SimpleNamespace(display_name="4 Carbon", model_name="gemini-carbon", is_available=True, description="Flagship"),
            ]

    monkeypatch.setattr(manage_tools, "get_gemini_client", lambda: FakeClient())
    monkeypatch.setattr(manage_tools, "initialize_client", AsyncMock())

    async def run():
        mcp = MCPServer("test-list-models")
        manage_tools.register_manage_tools(mcp)
        result = await mcp.call_tool("gemini_list_models", {})
        return result.content[0].text

    text = asyncio.run(run())
    assert "🤖 Gemini Web 模型目录" in text
    assert "argon" in text and "carbon" in text
    assert "- 4 Hydrogen: gemini-4-hydrogen (可用)" in text
    assert "Official Gemini API Models" not in text


# ---------------------------------------------------------------------------
# 4. Deep Research auto transport model resolution
# ---------------------------------------------------------------------------


def test_research_auto_alias_resolves_discovered_auto_model():
    from gemini_webapi.types import AvailableModel
    from gemini_web_core.thinking_client import ThinkingLevelGeminiClient
    from src.services import research as research_service

    client = ThinkingLevelGeminiClient()
    auto_model = AvailableModel(model_id="auto-id", model_name="gemini-自动", display_name="自动", description="", capacity=1)
    client._model_registry = {auto_model.model_id: auto_model}
    selected, note = research_service.resolve_deep_research_transport_model("auto", client)
    assert selected is auto_model
    assert "gemini-自动" in note
