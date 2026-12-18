"""Tests for Gemini Web multimodal options (image resolution 1K/2K, GIF constraints)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.services.media_generation import generate_media_response, video_options_error


def test_image_resolution_and_gif_validation():
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, aspect_ratio="16:9",
        resolution="2K", output_format="image",
    ) is None
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, aspect_ratio="1:1",
        resolution="1K",
    ) is None
    assert "resolution" in (video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, resolution="4K",
    ) or "")
    assert "resolution" in (video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
        resolution="2K",
    ) or "")
    assert "GIF" in (video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
        aspect_ratio="1:1",
    ) or "")
    assert video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, output_format="gif",
        aspect_ratio="9:16",
    ) is None


def test_video_gif_rejects_duration_and_resolution():
    assert "resolution" in (video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, resolution="2K",
    ) or "")
    assert "duration_seconds" in (video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, output_format="gif",
    ) or "")
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, aspect_ratio="9:16",
        output_format="gif",
    ) is None


def test_generate_media_response_passes_resolution_to_image_scope():
    captured: dict[str, object] = {}

    class FakeImageClient:
        @contextmanager
        def image_generation_scope(self, *, aspect_ratio=None, resolution=None, output_format=None):
            captured["aspect_ratio"] = aspect_ratio
            captured["resolution"] = resolution
            captured["output_format"] = output_format
            yield

        generate_content = AsyncMock(return_value=SimpleNamespace(metadata=["c_0123456789abcdef"], text="ok", images=[]))

    client = FakeImageClient()
    asyncio.run(generate_media_response(
        client,
        arguments={"prompt": "test", "model": "gemini-4-hydrogen"},
        schedule_cleanup=lambda *a, **kw: None,
        retain_chat=False,
        delete_after_seconds=None,
        source="test",
        media_type="image",
        aspect_ratio="16:9",
        resolution="2K",
        output_format="image",
    ))
    assert captured == {"aspect_ratio": "16:9", "resolution": "2K", "output_format": "image"}
