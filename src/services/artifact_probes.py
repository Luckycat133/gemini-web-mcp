"""Byte-level media probing, path normalization, and numeric validation helpers."""

from __future__ import annotations

import json
import math
import mimetypes
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..domain import ArtifactKind


def _guess_mime_type(location: str) -> str | None:
    path = urlparse(location).path if "://" in location else location
    mime_type, _encoding = mimetypes.guess_type(path)
    return mime_type


def detect_image_mime_type(path: str | Path) -> str | None:
    """Identify common image formats from bytes, independent of file suffix."""
    try:
        with Path(path).open("rb") as image_file:
            header = image_file.read(16)
    except OSError:
        return None
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def detect_av_mime_type(path: str | Path) -> str | None:
    """Recognize MP3 frames, WAV containers, or an ISO BMFF container from local bytes."""
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(12)
            if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                return "audio/wav"
            if len(head) >= 8 and head[4:8] == b"ftyp" and int.from_bytes(head[:4], "big") >= 8:
                return "video/mp4"
            if len(head) >= 10 and head[:3] == b"ID3":
                sizes = head[6:10]
                if any(size & 0x80 for size in sizes):
                    return None
                offset = 10 + sum(byte << shift for byte, shift in zip(sizes, (21, 14, 7, 0)))
                stream.seek(offset)
                head = stream.read(4)
            if len(head) >= 4 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
                version, layer, bitrate, sample_rate = (
                    (head[1] >> 3) & 3,
                    (head[1] >> 1) & 3,
                    head[2] >> 4,
                    (head[2] >> 2) & 3,
                )
                if version != 1 and layer != 0 and bitrate not in {0, 15} and sample_rate != 3:
                    return "audio/mpeg"
    except (OSError, ValueError):
        return None
    return None


def probe_playable_av_tracks(path: str | Path) -> frozenset[str] | None:
    """Inspect playable tracks with an available platform tool, if any."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        command = [ffprobe, "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(path)]
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=20)
            payload = json.loads(result.stdout)
            return frozenset(
                item.get("codec_type")
                for item in payload.get("streams", [])
                if item.get("codec_type") in {"audio", "video"}
            )
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
            return None
    swift = shutil.which("swift") if sys.platform == "darwin" else None
    if swift:
        script = (
            'import Foundation; import AVFoundation; '
            'let a = AVURLAsset(url: URL(fileURLWithPath: CommandLine.arguments[1])); '
            'let x = try await a.loadTracks(withMediaType: .audio); '
            'let y = try await a.loadTracks(withMediaType: .video); '
            'print("\\(x.count),\\(y.count)")'
        )
        try:
            result = subprocess.run(
                [swift, "-e", script, str(path)],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
            audio, video = (int(item) for item in result.stdout.strip().split(","))
            return frozenset(name for name, count in (("audio", audio), ("video", video)) if count > 0)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    return None


def _normalized_local_path(path: str) -> str:
    candidate = Path(path)
    try:
        candidate = candidate.expanduser()
    except RuntimeError:
        pass
    try:
        return str(candidate.resolve(strict=False))
    except (OSError, RuntimeError):
        return str(candidate.absolute())


def _positive_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _positive_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _probe_image_dimensions(path: str) -> tuple[int, int] | None:
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as image:
            width, height = image.size
            return int(width), int(height)
    except (OSError, ValueError):
        return None


def _probe_media_metadata(
    kind: ArtifactKind,
    resolved_path: str,
    methods: list[str],
    duration_probe: Callable[[str], float | None] | None,
    dimensions_probe: Callable[[str], tuple[int, int] | None] | None,
) -> tuple[int | None, int | None, float | None]:
    width = height = None
    if kind == ArtifactKind.IMAGE:
        probe = dimensions_probe or _probe_image_dimensions
        dimensions = probe(resolved_path)
        if dimensions is not None:
            width, height = dimensions
            methods.append("image_dimensions")

    duration_seconds = None
    if kind in {ArtifactKind.AUDIO, ArtifactKind.VIDEO} and duration_probe is not None:
        duration_seconds = _positive_float(duration_probe(resolved_path))
        if duration_seconds is not None:
            methods.append("duration_probe")
    return width, height, duration_seconds
