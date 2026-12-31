"""Validate ordered local references and resolve a saved image by durable identity."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from gemini_web_core.infrastructure.account_identity import operation_account_matches
from gemini_web_core.infrastructure.operation_store import RETENTION_SECONDS, OperationStore
from ..tools.utils import MAX_IMAGE_ATTACHMENT_BYTES
from .media_storage import _decode_generated_image, _media_file_snapshot


class MediaSourceUnavailable(ValueError):
    pass


MAX_VIDEO_REFERENCE_IMAGES = 5


def image_workflow_options_error(
    *, media_type: str, image_path: str | None, image_paths: list[str] | None,
    source_operation_id: str | None, source_artifact_id: str | None, background: bool = True,
) -> str | None:
    if all(value is None for value in (image_paths, source_operation_id, source_artifact_id)):
        return None
    if media_type == "video":
        if source_operation_id is not None or source_artifact_id is not None:
            return "Image references and prior artifacts require background image generation or editing."
        if image_paths is not None:
            if not background:
                return "Multiple reference images for video require background generation."
            if image_path is not None or not image_paths:
                return "Provide a nonempty image_paths list or a single image_path."
            if len(image_paths) > MAX_VIDEO_REFERENCE_IMAGES:
                return f"Gemini Omni video generation supports at most {MAX_VIDEO_REFERENCE_IMAGES} reference images."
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


def resolve_saved_image(store: OperationStore, operation_id: str, artifact_id: str | None) -> dict:
    parent = store.get(operation_id)
    if (parent is None or not operation_account_matches(parent) or parent.media_type != "image"
            or parent.state != "completed"
            or (store.clock() - parent.created_at >= RETENTION_SECONDS and not parent.cleanup_protected)):
        raise MediaSourceUnavailable("Source must be a completed image operation available to this account.")
    matches: list[dict] = [
        item for item in store.get_media_artifacts(operation_id)
        if item["kind"] == "image" and (artifact_id is None or item["artifact_id"] == artifact_id)
    ]
    if not operation_account_matches(parent):
        raise MediaSourceUnavailable("Source must be a completed image operation available to this account.")
    if len(matches) > 1:
        raise MediaSourceUnavailable("Select the source image with source_artifact_id.")
    if not matches:
        raise MediaSourceUnavailable("The source operation has no matching saved image.")
    item = matches[0]
    try:
        # Completed rows are not enough if the original publication handoff
        # and the independently committed core ledger disagree.
        from .media_checkpoint import read_pending_media_checkpoint, verify_media_checkpoint_ledger
        pending = read_pending_media_checkpoint(store, parent)
        if pending is not None:
            verify_media_checkpoint_ledger(store, parent, pending)
        path = Path(item["local_path"])
        destination = Path(parent.output_dir or "")
        if (not parent.output_dir or destination != destination.resolve() or not path.is_absolute()
                or path != path.resolve() or not path.is_relative_to(destination)):
            raise ValueError("source artifact location changed")
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise MediaSourceUnavailable("The saved image location could not be verified.") from error
    return item


def verify_source_image(item: dict, path: Path) -> None:
    try:
        if item["size_bytes"] > MAX_IMAGE_ATTACHMENT_BYTES:
            raise ValueError("source exceeds attachment size limit")
        before = _media_file_snapshot(path, expected_size=item["size_bytes"], max_size=MAX_IMAGE_ATTACHMENT_BYTES)
        if before.digest != item["sha256"]:
            raise ValueError("source image bytes changed")
        _decode_generated_image(str(path))
        if _media_file_snapshot(path) != before:
            raise ValueError("source image changed during verification")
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
            before = _media_file_snapshot(source, expected_size=item["size_bytes"], max_size=MAX_IMAGE_ATTACHMENT_BYTES)
            if before.digest != item["sha256"]:
                raise ValueError("source image bytes changed")
            fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as original, upload.open("wb") as snapshot:
                opened = os.fstat(original.fileno())
                if (opened.st_dev, opened.st_ino) != before.identity[:2]:
                    raise ValueError("source image changed while opening")
                snapshot.write(original.read(min(item["size_bytes"], MAX_IMAGE_ATTACHMENT_BYTES) + 1))
            if _media_file_snapshot(source) != before:
                raise ValueError("source image changed during upload preparation")
        except (OSError, ValueError) as error:
            raise MediaSourceUnavailable("The saved source image could not be prepared for upload.") from error
        verify_source_image(item, upload)
        if resolve_saved_image(store, operation_id, artifact_id) != item:
            raise MediaSourceUnavailable("The saved source image changed during upload preparation.")
        yield str(upload)
