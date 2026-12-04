"""Validate ordered local references, common media options, and saved-image sources."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from ..infrastructure.account_identity import operation_account_matches
from ..infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from ..tools.utils import MAX_IMAGE_ATTACHMENT_BYTES
from .media_generation import MusicDuration, MusicGenre, MusicVocals, music_options_error, video_options_error
from .media_storage import _decode_generated_image, _valid_media_filename, verify_saved_media_file


class MediaSourceUnavailable(ValueError):
    pass


MediaValidationKind = Literal["operation_id", "blank_field", "filename", "media_option"]


def image_workflow_options_error(
    *, media_type: str, image_path: str | None, image_paths: list[str] | None,
    source_operation_id: str | None, source_artifact_id: str | None, background: bool = True,
) -> str | None:
    if all(value is None for value in (image_paths, source_operation_id, source_artifact_id)):
        return None
    if media_type != "image" or not background:
        return "Image references and prior artifacts require background image generation or editing."
    if image_paths is not None and (image_path is not None or not image_paths):
        return "Provide a nonempty image_paths list or a single image_path."
    if source_operation_id is not None and not re.fullmatch(r"op_[0-9a-f]{32}", source_operation_id):
        return "source_operation_id must be a valid media operation handle."
    if source_artifact_id is not None and (not source_operation_id or not source_artifact_id.strip()):
        return "source_artifact_id requires a source operation and a nonblank artifact ID."
    return None


def validate_media_generation_options(
    *,
    prompt: str,
    media_type: str,
    model: str | None = "flash",
    thinking_level: str = "standard",
    background: bool = True,
    operation_id: str | None = None,
    filename: str | None = None,
    image_path: str | None = None,
    require_image_path: bool = False,
    duration_seconds: int | None = None,
    delete_after_seconds: int | None = None,
    aspect_ratio: str | None = None,
    image_paths: list[str] | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
    check_workflow_options: bool = True,
) -> tuple[MediaValidationKind, str] | None:
    """Validate common media generation/editing request arguments across MCP surfaces."""
    if not background and operation_id is not None:
        return ("operation_id", "operation_id requires background=true.")
    if not prompt.strip():
        return ("blank_field", "prompt must not be blank.")
    if require_image_path and (image_path is None or not image_path.strip()):
        return ("blank_field", "image_path must not be blank.")
    if not _valid_media_filename(filename):
        return ("filename", "filename must be a single non-empty file name.")
    if not check_workflow_options:
        return None
    for error in (
        video_options_error(
            media_type=media_type,
            model=model,
            thinking_level=thinking_level,
            duration_seconds=duration_seconds,
            delete_after_seconds=delete_after_seconds,
            background=background,
            aspect_ratio=aspect_ratio,
        ),
        music_options_error(
            media_type=media_type,
            music_duration=music_duration,
            music_vocals=music_vocals,
            music_genre=music_genre,
        ),
        image_workflow_options_error(
            media_type=media_type,
            image_path=image_path,
            image_paths=image_paths,
            background=background,
            source_operation_id=source_operation_id,
            source_artifact_id=source_artifact_id,
        ),
    ):
        if error:
            return ("media_option", error)
    return None


def resolve_saved_image(store: OperationStore, operation_id: str, artifact_id: str | None) -> dict:
    parent = store.get(operation_id)
    if (parent is None or not operation_account_matches(parent) or parent.media_type != "image"
            or parent.state != "completed"
            or (store.clock() - parent.created_at >= RETENTION_SECONDS and not parent.cleanup_protected)):
        raise MediaSourceUnavailable("Source must be a completed image operation available to this account.")
    matches = [
        item for item in store.get_media_artifacts(operation_id)
        if item["kind"] == "image" and (artifact_id is None or item["artifact_id"] == artifact_id)
    ]
    if len(matches) > 1:
        raise MediaSourceUnavailable("Select the source image with source_artifact_id.")
    if not matches:
        raise MediaSourceUnavailable("The source operation has no matching saved image.")
    return matches[0]


def verify_source_image(item: dict, path: Path) -> None:
    try:
        if item["size_bytes"] > MAX_IMAGE_ATTACHMENT_BYTES:
            raise ValueError("source exceeds attachment size limit")
        verify_saved_media_file(path, size_bytes=item["size_bytes"], sha256=item["sha256"])
        _decode_generated_image(str(path))
    except (OSError, ValueError) as error:
        raise MediaSourceUnavailable(
            "The saved source image is missing, changed, invalid, or exceeds the image attachment limit."
        ) from error


@contextmanager
def source_image_upload(store: OperationStore, operation_id: str, artifact_id: str) -> Iterator[str]:
    """Keep the SDK's filename-based media type and upload only the verified bytes."""
    item = resolve_saved_image(store, operation_id, artifact_id)
    source = Path(item["local_path"])
    with TemporaryDirectory(prefix="gemini-image-source-") as directory:
        upload = Path(directory) / source.name
        try:
            with source.open("rb") as original, upload.open("wb") as snapshot:
                snapshot.write(original.read(min(item["size_bytes"], MAX_IMAGE_ATTACHMENT_BYTES) + 1))
        except OSError as error:
            raise MediaSourceUnavailable("The saved source image could not be prepared for upload.") from error
        verify_source_image(item, upload)
        yield str(upload)
