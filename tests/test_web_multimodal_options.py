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


def test_video_multi_image_and_video_upload_validation(tmp_path):
    from src.services.media_inputs import image_workflow_options_error
    from src.tools.utils import validate_optional_video_path

    # Up to 5 reference images allowed on video; >5 rejected.
    assert image_workflow_options_error(
        media_type="video", image_path=None, image_paths=[f"img{i}.png" for i in range(5)],
        source_operation_id=None, source_artifact_id=None, background=True,
    ) is None
    assert "at most 5" in (image_workflow_options_error(
        media_type="video", image_path=None, image_paths=[f"img{i}.png" for i in range(6)],
        source_operation_id=None, source_artifact_id=None, background=True,
    ) or "")
    # Reference images (list) still require duration_seconds=10.
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=15, delete_after_seconds=None, image_paths=["a.png", "b.png"],
    ) == "Reference-image video generation only supports duration_seconds=10."
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, image_paths=["a.png", "b.png"],
    ) is None

    # Uploaded video editing strips duration/aspect/format and cannot combine with image refs.
    assert video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, video_path="/tmp/clip.mp4",
    ) is None
    assert "disabled" in (video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=10, delete_after_seconds=None, video_path="/tmp/clip.mp4",
    ) or "")
    assert "disabled" in (video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, aspect_ratio="16:9", video_path="/tmp/clip.mp4",
    ) or "")
    assert "Cannot combine" in (video_options_error(
        media_type="video", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, image_path="/tmp/a.png", video_path="/tmp/clip.mp4",
    ) or "")
    assert "only supported for video" in (video_options_error(
        media_type="image", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, video_path="/tmp/clip.mp4",
    ) or "")

    clip = tmp_path / "sample.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    ok, resolved, err = validate_optional_video_path(str(clip))
    assert ok and resolved == str(clip.resolve()) and err == ""
    bad = tmp_path / "notes.txt"
    bad.write_text("hello", encoding="utf-8")
    ok_bad, _, err_bad = validate_optional_video_path(str(bad))
    assert not ok_bad and ".txt" in err_bad


def test_video_gif_storage_accepts_animated_gif_artifact():
    from src.domain import Artifact, ArtifactKind, ArtifactState
    from src.services.media_storage import _response_media_items, classify_generated_media

    class AnimatedGeneratedImage:
        url = "https://lh3.googleusercontent.com/gg/fake-gif"
        title = "animated.gif"

    gif_item = AnimatedGeneratedImage()
    response = SimpleNamespace(videos=[], images=[gif_item], candidates=[SimpleNamespace(generated_images=[gif_item])])
    assert _response_media_items(response, "video") == [gif_item]

    gif_artifact = Artifact(
        id="art_1",
        kind=ArtifactKind.IMAGE,
        state=ArtifactState.LOCAL,
        local_path="/tmp/video.gif",
        mime_type="image/gif",
        size_bytes=1234,
    )
    state = classify_generated_media(response, (gif_artifact,), "video", ())
    assert state == ArtifactState.LOCAL

    png_artifact = Artifact(
        id="art_2",
        kind=ArtifactKind.IMAGE,
        state=ArtifactState.LOCAL,
        local_path="/tmp/frame.png",
        mime_type="image/png",
        size_bytes=1234,
    )
    assert classify_generated_media(response, (png_artifact,), "video", ()) == ArtifactState.EMPTY


def test_music_photo_to_music_allowed():
    assert video_options_error(
        media_type="music", model="hydrogen", thinking_level="standard",
        duration_seconds=None, delete_after_seconds=None, image_path="/tmp/cover.png",
    ) is None
