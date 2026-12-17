"""Tests for Dec 2026 web media output_format, music_genre parity, API model listing, and opt-in API media routing."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import io
from pathlib import Path
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import wave

from mcp import Client
from PIL import Image
import pytest

from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.services import gemini_api_models
from src import skill_server
from src.adapters import MCPServer
from src.domain import ArtifactKind, ArtifactState, CleanupObservation, CleanupState, DomainResult, LongOperationData, OperationState
from src.onboarding import domain_result_from_call
from src.services import background, media_jobs
from src.services.media_generation import (
    OfficialApiMediaError,
    VideoModeUnavailable,
    generate_media_response,
    video_options_error,
)
from src.services.media_storage import _save_generated_media
from src.surfaces import function
from src.tools import manage as manage_tools
from src.tools.media import register_media_tools


def _synthetic_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), (20, 120, 220, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _synthetic_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(struct.pack("<16h", *([0] * 16)))
    return buf.getvalue()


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
        duration_seconds=10, delete_after_seconds=None, output_format="gif",
    ) is None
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
        media_type="image", aspect_ratio="1:1", output_format="gif",
    ))
    assert events == [("image_enter", "1:1", "gif"), ("generate",), ("image_exit",)]

    events.clear()
    asyncio.run(generate_media_response(
        ModernClient(), arguments={}, schedule_cleanup=cleanup,
        retain_chat=False, delete_after_seconds=None, source="test",
        media_type="video", duration_seconds=10, aspect_ratio="9:16", output_format="gif",
    ))
    assert events == [("video_enter", 10, "9:16", "gif"), ("generate",), ("video_exit",)]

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
# 3. gemini_list_models includes Dec 2026 official Gemini API catalog
# ---------------------------------------------------------------------------


def test_gemini_list_models_includes_dec2026_official_api_catalog_and_argon_note(monkeypatch):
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
    assert "Official Gemini API Models (Dec 2026, opt-in via GEMINI_API_KEY):" in text
    for expected_id in (
        "gemini-nano-banana-3",
        "lyria-4",
        "veo-3.1",
        "gemini-decision-2",
        "gemini-live-1",
        "gemini-live-duplex-1",
        "gemini-transcribe-1",
        "gemini-transcribe-live-1",
    ):
        assert expected_id in text


# ---------------------------------------------------------------------------
# 4. Opt-in gemini-nano-banana-3 & lyria-4 routing + missing GEMINI_API_KEY guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("media_type", "model"), [
    ("image", "gemini-nano-banana-3"),
    ("image", "nano-banana-3"),
    ("music", "lyria-4"),
])
def test_official_api_media_rejects_missing_api_key_before_dispatch(monkeypatch, tmp_path, media_type, model):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_OPERATION_DB_PATH", str(tmp_path / "ops.sqlite"))
    launch = Mock(return_value=999)
    monkeypatch.setattr(background, "_launch_detached_worker", launch)
    image_api = AsyncMock()
    music_api = AsyncMock()
    monkeypatch.setattr(gemini_api_models, "call_gemini_image_api", image_api)
    monkeypatch.setattr(gemini_api_models, "call_gemini_music_api", music_api)

    result = asyncio.run(background.submit_media(
        {"prompt": "Test opt-in", "media_type": media_type, "model": model},
        operation="test_official_api",
    ))
    assert not result.ok
    assert result.error is not None
    assert result.error.code.value == "AUTH_REQUIRED"
    assert "GEMINI_API_KEY" in result.error.message
    launch.assert_not_called()

    with pytest.raises(OfficialApiMediaError, match="GEMINI_API_KEY") as exc_info:
        asyncio.run(generate_media_response(
            None,
            arguments={"prompt": "Test opt-in", "model": model},
            schedule_cleanup=lambda *_a, **_kw: None,
            retain_chat=False,
            delete_after_seconds=None,
            source="test",
            media_type=media_type,
        ))
    assert exc_info.value.code == "AUTH_REQUIRED"
    image_api.assert_not_awaited()
    music_api.assert_not_awaited()


def test_official_api_nano_banana_3_saves_verified_image_via_existing_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("GEMINI_PSID", "synthetic-offline-account")
    png_bytes = _synthetic_png_bytes()
    mock_image_api = AsyncMock(return_value={
        "model": "gemini-nano-banana-3",
        "images": [(png_bytes, "image/png")],
        "text": "Generated via Nano Banana 3",
        "raw": {},
    })
    monkeypatch.setattr(gemini_api_models, "call_gemini_image_api", mock_image_api)

    store = OperationStore(tmp_path / "operations.sqlite")
    store.create_or_get(
        "op_nb3", "gemini_generate_image", media_type="image", output_dir=str(tmp_path), filename="hero",
        requested_model="nano-banana-3", request_model="gemini-nano-banana-3",
        effective_backend="Gemini API (Nano Banana 3)",
    )
    assert store.claim_worker("op_nb3", "worker-token")

    asyncio.run(media_jobs.execute_media_job(
        {
            "prompt": "A translucent glass prism",
            "media_type": "image",
            "model": "nano-banana-3",
            "aspect_ratio": "16:9",
            "output_dir": str(tmp_path),
            "filename": "hero",
        },
        operation_id="op_nb3",
        store=store,
        worker_token="worker-token",
    ))

    mock_image_api.assert_awaited_once()
    call_kwargs = mock_image_api.await_args.kwargs
    assert call_kwargs["model"] == "gemini-nano-banana-3"
    assert call_kwargs["aspect_ratio"] == "16:9"
    assert call_kwargs["api_key"] == "synthetic-test-key"

    record = store.get("op_nb3")
    assert record is not None
    assert record.state == "completed"
    assert record.verification_status == "local_artifact_verified"
    saved_artifacts = store.get_media_artifacts("op_nb3")
    assert len(saved_artifacts) == 1
    saved_path = Path(saved_artifacts[0]["local_path"])
    assert saved_path.is_file()
    assert saved_path.read_bytes() == png_bytes


def test_official_api_lyria_4_saves_verified_audio_via_existing_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("GEMINI_PSID", "synthetic-offline-account")
    wav_bytes = _synthetic_wav_bytes()
    mock_music_api = AsyncMock(return_value={
        "model": "lyria-4",
        "audio": [(wav_bytes, "audio/wav")],
        "raw": {},
    })
    monkeypatch.setattr(gemini_api_models, "call_gemini_music_api", mock_music_api)

    response = asyncio.run(generate_media_response(
        None,
        arguments={"prompt": "Ambient piano chord progression", "model": "lyria-4"},
        schedule_cleanup=lambda *_a, **_kw: None,
        retain_chat=False,
        delete_after_seconds=None,
        source="test",
        media_type="music",
        music_duration="short",
        music_vocals="instrumental",
    ))
    mock_music_api.assert_awaited_once()
    assert mock_music_api.await_args.kwargs["model"] == "lyria-4"
    assert mock_music_api.await_args.kwargs["duration_seconds"] == 45
    assert mock_music_api.await_args.kwargs["instrumental"] is True
    assert mock_music_api.await_args.kwargs["api_key"] == "synthetic-test-key"

    outcome = asyncio.run(_save_generated_media(
        response,
        media_type="music",
        output_dir=str(tmp_path),
        filename="lyria_track",
        prompt="",
        requested_model="lyria-4",
        request_model="lyria-4",
        effective_backend="Gemini API (Lyria 4)",
        observed_backend="lyria-4",
        source_chat_id=None,
        track_probe=lambda _path: frozenset({"audio"}),
        duration_probe=lambda _path: 45.0,
    ))
    assert not outcome.failures
    assert len(outcome.artifacts) == 1
    artifact = outcome.artifacts[0]
    assert artifact.kind == ArtifactKind.AUDIO
    assert artifact.state == ArtifactState.LOCAL
    assert artifact.mime_type == "audio/wav"
    assert artifact.observed_backend == "lyria-4"
    assert artifact.local_path is not None
    assert Path(artifact.local_path).read_bytes() == wav_bytes


# ---------------------------------------------------------------------------
# 5. Deep Research auto transport model resolution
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
