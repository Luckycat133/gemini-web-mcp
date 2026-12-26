"""Offline security and I/O regression tests for artifact storage helpers."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from src.services.media_storage import (
    _reserve_music_filename,
    _valid_media_filename,
)


def test_valid_media_filename_rejects_traversal_and_control_chars() -> None:
    assert _valid_media_filename(None) is True
    assert _valid_media_filename("output_1.png") is True
    assert _valid_media_filename("..") is False
    assert _valid_media_filename(".") is False
    assert _valid_media_filename("../etc/passwd") is False
    assert _valid_media_filename("sub/file.png") is False
    assert _valid_media_filename("file\x00.png") is False
    assert _valid_media_filename("file\n.png") is False


def test_reserve_music_filename_creates_mode_0600_file(tmp_path: Path) -> None:
    reserved = _reserve_music_filename(tmp_path, "track.mp3")
    target = tmp_path / reserved
    assert target.is_file()
    mode = stat.S_IMODE(target.lstat().st_mode)
    assert mode == 0o600


def test_reserve_music_filename_avoids_overwrite(tmp_path: Path) -> None:
    first = _reserve_music_filename(tmp_path, "track.mp3")
    second = _reserve_music_filename(tmp_path, "track.mp3")
    assert first != second
    assert (tmp_path / first).exists()
    assert (tmp_path / second).exists()


def test_reserve_music_filename_rejects_symlink_destination(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link_dir = tmp_path / "linkdir"
    os.symlink(tmp_path, link_dir)
    reserved = _reserve_music_filename(link_dir, "outside.txt")
    assert reserved != "outside.txt"
    assert outside.read_text(encoding="utf-8") == "secret"
