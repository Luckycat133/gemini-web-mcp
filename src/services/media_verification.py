"""Local checks on saved media bytes and decoded image or audio/video content."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import ModuleType

from ..domain import Artifact, ArtifactKind
from .artifacts import detect_image_mime_type


class _ImageVerificationError(ValueError):
    pass


class ImageDecoderUnavailable(_ImageVerificationError):
    pass


def require_image_decoder() -> ModuleType:
    """Fail before generation when the optional decoder is unavailable."""
    try:
        from PIL import Image
    except ImportError:
        raise ImageDecoderUnavailable("image_decoder_unavailable") from None
    return Image


def _decode_generated_image(path: str) -> tuple[int, int]:
    mime = detect_image_mime_type(path)
    if mime is None:
        raise _ImageVerificationError("image_signature_unrecognized")
    decoder = require_image_decoder()
    try:
        with decoder.open(path) as image:
            if decoder.MIME.get(image.format) != mime:
                raise _ImageVerificationError("image_signature_mismatch")
            image.verify()
        # verify() validates the container without decoding its pixels.
        with decoder.open(path) as image:
            image.load()
            return int(image.width), int(image.height)
    except _ImageVerificationError:
        raise
    except (OSError, ValueError, SyntaxError, decoder.DecompressionBombError):
        raise _ImageVerificationError("image_decode_failed") from None


def _mark_image_decoded(artifact: Artifact) -> Artifact:
    return replace(artifact, verification=replace(
        artifact.verification, methods=(*artifact.verification.methods, "image_pixels_decoded"),
    ))


def verify_saved_media_file(path: Path, *, size_bytes: int, sha256: str) -> None:
    if not path.is_file() or path.stat().st_size != size_bytes:
        raise ValueError("saved artifact changed")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
            raise ValueError("saved artifact changed")


def _playable_music_format(container: str | None, tracks: frozenset[str]) -> tuple[str, str, ArtifactKind] | None:
    """Classify a music download by its signature and observed playable tracks."""
    if container == "audio/mpeg" and "audio" in tracks:
        return "audio/mpeg", ".mp3", ArtifactKind.AUDIO
    if container == "video/mp4":
        if "video" in tracks:
            return "video/mp4", ".mp4", ArtifactKind.VIDEO
        if "audio" in tracks:
            return "audio/mp4", ".m4a", ArtifactKind.AUDIO
    return None


def _probe_duration(path: str) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return float(completed.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
