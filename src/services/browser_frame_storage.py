"""Account/turn-bound Task browser PNG evidence and durable local publication."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import re
import secrets
import stat
import zlib

from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from .artifacts import artifact_id

MAX_FRAME_BYTES = 20 * 1024 * 1024
MAX_INLINE_FRAME_BYTES = 2 * 1024 * 1024
_MAX_DIMENSION = 4096
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_HASH = re.compile(r"[0-9a-f]{64}\Z")


class BrowserFrameError(ValueError):
    """A raw PNG or saved locator could not be independently verified."""


@dataclass(frozen=True)
class BrowserFrame:
    data: bytes
    sha256: str
    width: int
    height: int


def _png_complete(data: bytes) -> None:
    """Require one complete PNG, not just a signature or a valid leading image."""
    offset = len(_PNG_MAGIC)
    seen_data = False
    first = True
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(data) or (first and (kind != b"IHDR" or length != 13)):
            break
        if zlib.crc32(memoryview(data)[offset + 4:end - 4]) != int.from_bytes(data[end - 4:end], "big"):
            break
        first = False
        if kind == b"IDAT":
            seen_data = True
        if kind == b"IEND":
            if length == 0 and end == len(data) and seen_data:
                return
            break
        offset = end
    raise BrowserFrameError("The browser frame is not one complete PNG.")


def verify_browser_frame(data: bytes, *, dimensions: tuple[int, int] | None = None,
                         maximum: int = MAX_FRAME_BYTES) -> BrowserFrame:
    """Decode a bounded immutable frame before any hash shortcut or input."""
    from PIL import Image, ImageFile

    if (not isinstance(data, bytes) or not 0 < len(data) <= maximum
            or not data.startswith(_PNG_MAGIC)):
        raise BrowserFrameError("The browser frame size or format is invalid.")
    _png_complete(data)
    # Do not temporarily change process-global Pillow decoder behavior.
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise BrowserFrameError("Full browser PNG decoding is unavailable.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if (image.format != "PNG" or getattr(image, "n_frames", 1) != 1
                    or not 1 <= width <= _MAX_DIMENSION or not 1 <= height <= _MAX_DIMENSION):
                raise BrowserFrameError("The browser frame is not a bounded single PNG.")
            if dimensions is not None and (any(type(value) is not int for value in dimensions)
                                            or dimensions != (width, height)):
                raise BrowserFrameError("The browser framebuffer dimensions did not match its PNG.")
            image.verify()
        # verify() checks the container, not complete pixel decompression.
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.size != (width, height):
                raise BrowserFrameError("The browser frame dimensions changed while decoding.")
    except BrowserFrameError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise BrowserFrameError("The browser frame pixels did not decode.") from None
    return BrowserFrame(data, hashlib.sha256(data).hexdigest(), width, height)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _directory_identity(info: os.stat_result) -> tuple[int, int]:
    if not stat.S_ISDIR(info.st_mode):
        raise BrowserFrameError("The browser artifact directory is not an ordinary directory.")
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class _FrameFile:
    data: bytes
    identity: tuple[int, int, int, int, int]


def _read_frame_bytes(path: Path | str, *, expected_size: int | None, expected_digest: str,
                      maximum: int, directory_fd: int | None = None, durable: bool = False,
                      private: bool = False) -> _FrameFile:
    if (not isinstance(expected_digest, str) or not _HASH.fullmatch(expected_digest)
            or expected_size is not None and (type(expected_size) is not int or not 0 < expected_size <= maximum)):
        raise BrowserFrameError("The browser frame receipt is malformed.")
    before = os.stat(path, dir_fd=directory_fd, follow_symlinks=False)
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size <= maximum
            or expected_size is not None and before.st_size != expected_size
            or private and stat.S_IMODE(before.st_mode) & 0o077):
        raise BrowserFrameError("The saved browser frame is not the expected private, unaliased regular file.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                 dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or _file_identity(opened) != _file_identity(before):
            raise BrowserFrameError("The saved browser frame changed while opening.")
        raw = stream.read(before.st_size + 1)
        if durable:
            os.fsync(stream.fileno())
        after_read = os.fstat(stream.fileno())
    after = os.stat(path, dir_fd=directory_fd, follow_symlinks=False)
    if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1 or after_read.st_nlink != 1
            or _file_identity(before) != _file_identity(after_read) or _file_identity(before) != _file_identity(after)
            or len(raw) != before.st_size or hashlib.sha256(raw).hexdigest() != expected_digest):
        raise BrowserFrameError("The saved browser frame changed during readback.")
    return _FrameFile(raw, _file_identity(before))


def read_verified_browser_frame(path: Path, *, expected_size: int | None, expected_digest: str,
                                dimensions: tuple[int, int] | None = None,
                                maximum: int = MAX_FRAME_BYTES) -> BrowserFrame:
    """Revalidate optional inline bytes without following file or parent aliases."""
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise BrowserFrameError("The browser frame locator is an alias.")
    saved = _read_frame_bytes(path, expected_size=expected_size, expected_digest=expected_digest,
                              maximum=maximum)
    frame = verify_browser_frame(saved.data, dimensions=dimensions, maximum=maximum)
    after = path.lstat()
    if (path.resolve(strict=True) != path or not stat.S_ISREG(after.st_mode) or after.st_nlink != 1
            or _file_identity(after) != saved.identity):
        raise BrowserFrameError("The browser frame locator changed.")
    return frame


@dataclass
class _FrameDirectory:
    path: Path
    fd: int
    identities: list[tuple[Path, tuple[int, int]]]
    fds: tuple[int, ...]

    def sync(self) -> None:
        for fd in reversed(self.fds):
            os.fsync(fd)

    def check(self) -> None:
        for path, identity in self.identities:
            if _directory_identity(path.lstat()) != identity:
                raise BrowserFrameError("The browser artifact directory changed.")
        if _directory_identity(os.fstat(self.fd)) != self.identities[-1][1]:
            raise BrowserFrameError("The browser artifact directory changed.")


@contextmanager
def _owned_directory(root: Path, identity: str) -> Iterator[_FrameDirectory]:
    # Root is the configured operation-ledger directory, resolved once by the
    # caller. Every repository-owned descendant is opened relative to its
    # verified parent, so a replaced symlink cannot redirect screenshot bytes.
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or not {os.open, os.mkdir, os.stat, os.link, os.unlink} <= os.supports_dir_fd):
        raise BrowserFrameError("Safe browser frame publication is unavailable on this filesystem.")
    root = root.resolve()
    missing = []
    ancestor = root
    while not ancestor.exists():
        missing.append(ancestor)
        ancestor = ancestor.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # The ledger root can be absent for the first read-only observation.
    # Persist newly created ancestor entries as well.
    for created in reversed(missing):
        parent_fd = os.open(created.parent, flags)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    fds: list[int] = []
    paths: list[tuple[Path, tuple[int, int]]] = []
    try:
        fd = os.open(root, flags)
        fds.append(fd)
        path = root
        paths.append((path, _directory_identity(os.fstat(fd))))
        for name in ("artifacts", "task-browser", identity):
            try:
                os.mkdir(name, mode=0o700, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
            parent_fd = fd
            fd = os.open(name, flags, dir_fd=parent_fd)
            fds.append(fd)
            path = path / name
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) & 0o022:
                raise BrowserFrameError("The browser artifact directory is writable by another user.")
            paths.append((path, _directory_identity(info)))
        directory = _FrameDirectory(path, fd, paths, tuple(fds))
        directory.check()
        yield directory
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _artifact_root(ledger_path: Path) -> Path:
    # A read-only observation may precede the creation of any action row.
    # It still binds to the configured ledger directory, never to a leaf
    # symlink's foreign database parent.
    try:
        info = ledger_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BrowserFrameError("The browser action ledger locator is an alias.")
    return ledger_path.parent.resolve()


def persist_browser_frame(frame: BrowserFrame, chat_id: str, rid: str, rcid: str, owner: str, ledger_path: Path,
                          *, guard: Callable[[], None]) -> Artifact:
    """Stage privately, link without clobbering, fsync and independently re-read."""
    root = _artifact_root(ledger_path)

    def current() -> None:
        guard()
        if _artifact_root(ledger_path) != root:
            raise BrowserFrameError("The browser artifact ledger root changed.")

    identity = hashlib.sha256("\0".join((owner, chat_id, rid, rcid)).encode()).hexdigest()[:24]
    filename = frame.sha256 + ".png"
    current()
    with _owned_directory(root, identity) as directory:
        path = directory.path / filename
        try:
            os.stat(filename, dir_fd=directory.fd, follow_symlinks=False)
        except FileNotFoundError:
            stage = ".frame-" + secrets.token_hex(16)
            fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory.fd)
            try:
                with os.fdopen(fd, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(frame.data)
                    stream.flush()
                    os.fsync(stream.fileno())
                directory.check()
                current()
                try:
                    os.link(stage, filename, src_dir_fd=directory.fd, dst_dir_fd=directory.fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                os.unlink(stage, dir_fd=directory.fd)
        current()
        directory.check()
        staged = _read_frame_bytes(filename, expected_size=len(frame.data), expected_digest=frame.sha256,
                                   maximum=MAX_FRAME_BYTES, directory_fd=directory.fd, durable=True, private=True)
        directory.sync()
        directory.check()
        current()
        locator = artifact_id(ArtifactKind.IMAGE, local_path=str(path))
        # Final independent read after all publication barriers must describe
        # the same durable inode, not a replacement made during directory fsync.
        saved = _read_frame_bytes(filename, expected_size=len(frame.data), expected_digest=frame.sha256,
                                  maximum=MAX_FRAME_BYTES, directory_fd=directory.fd, private=True)
        if saved != staged or saved.data != frame.data or path.resolve(strict=True) != path:
            raise BrowserFrameError("The saved browser frame did not verify.")
        result = Artifact(
            id=locator, kind=ArtifactKind.IMAGE, state=ArtifactState.LOCAL,
            title="Task browser", source_chat_id=chat_id, local_path=str(path),
            mime_type="image/png", size_bytes=len(saved.data), width=frame.width, height=frame.height,
            verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
                methods=("rfb_complete_frame", "png_decoded", "sha256_checked", "file_identity_readback", "durable_publication"),
                details={"sha256": frame.sha256}),
        )
        directory.check()
        current()
        final = os.stat(filename, dir_fd=directory.fd, follow_symlinks=False)
        if (not stat.S_ISREG(final.st_mode) or final.st_nlink != 1
                or _file_identity(final) != saved.identity):
            raise BrowserFrameError("The browser frame locator changed before publication.")
        return result
