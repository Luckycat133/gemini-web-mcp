"""Complete Task answers as independently verified local artifacts before cleanup."""

import codecs
import hashlib
import os
import re
from pathlib import Path
import stat
import tempfile
from typing import Any

from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from gemini_web_core.infrastructure.account_identity import operation_account_matches
from .artifacts import artifact_id
from ..domain.operation_text import OPERATION_TEXT_PREVIEW_CHARS


class TaskResultUnavailable(RuntimeError):
    code = "VERIFICATION_FAILED"


def _destination(store: Any, record: Any) -> Path:
    handle: str = record.operation_id
    if not re.fullmatch(r"op_[A-Za-z0-9_-]{1,128}", handle):
        raise TaskResultUnavailable("The Task artifact handle is invalid.")
    root = Path(store.path).resolve().parent
    directory = root / "artifacts" / handle
    for parent in (directory.parent, directory):
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise TaskResultUnavailable("The Task artifact directory changed.")
    path = directory / "task-result.md"
    if path.is_symlink():
        raise TaskResultUnavailable("The Task artifact path is an alias.")
    return path


_PREVIEW_CHARS = OPERATION_TEXT_PREVIEW_CHARS + 1  # One extra character signals truncation to the caller.


def _snapshot_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verify_task_file_bytes(path: Path, expected_size: int, expected_digest: str, *, prefix_bytes: int = 0) -> bytes:
    """Rehash one regular file descriptor and reject aliases / changes during readback."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or expected_size <= 0 or before.st_size != expected_size:
        raise TaskResultUnavailable("Task artifact is not the expected nonempty regular file.")
    checksum = hashlib.sha256()
    prefix = bytearray()
    size = 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or _snapshot_identity(opened) != _snapshot_identity(before)):
            raise TaskResultUnavailable("Task artifact changed while opening.")
        while chunk := stream.read(128 * 1024):
            size += len(chunk)
            if size > expected_size:
                raise TaskResultUnavailable("Task artifact grew while reading.")
            checksum.update(chunk)
            if len(prefix) < prefix_bytes:
                prefix.extend(chunk[:prefix_bytes - len(prefix)])
        after_read = os.fstat(stream.fileno())
    after = path.lstat()
    if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1 or after_read.st_nlink != 1 or
            _snapshot_identity(before) != _snapshot_identity(after_read) or
            _snapshot_identity(before) != _snapshot_identity(after) or
            size != expected_size or checksum.hexdigest() != expected_digest):
        raise TaskResultUnavailable("Task artifact bytes changed.")
    return bytes(prefix)


def sync_task_directory(path: Path) -> None:
    """Persist the linked artifact's directory entry before publishing its locator."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _verified_preview(path: Path, item: Any, include_text: bool) -> tuple[str, str | None]:
    """Metadata, digest and bounded text refer to one verified snapshot."""
    size, digest = item["size_bytes"], item["sha256"]
    # UTF-8 uses at most four bytes per character, including the worst
    # case for universal-newline conversion (two for CRLF).
    prefix = verify_task_file_bytes(path, size, digest, prefix_bytes=4 * _PREVIEW_CHARS if include_text else 0)
    if not include_text:
        return digest, None
    # The bounded prefix can end inside a multibyte character.
    decoder = codecs.getincrementaldecoder("utf-8")()
    decoded = decoder.decode(prefix, final=len(prefix) == size)
    return digest, decoded.replace("\r\n", "\n").replace("\r", "\n")[:_PREVIEW_CHARS]


def _report_identity(path: Path, digest: str) -> str:
    # Bind new locators to the intended content as well as the operation path.
    # The store independently hashes the pathname when committing its row.
    return "artifact_" + hashlib.sha256(f"report|file:{path}|sha256:{digest}".encode()).hexdigest()[:24]


def _report_artifact(record: Any, path: Path, size: int, digest: str, identity: str) -> Artifact:
    return Artifact(id=identity, kind=ArtifactKind.REPORT, state=ArtifactState.LOCAL,
                    title="Task response", local_path=str(path), mime_type="text/markdown", size_bytes=size,
                    source_chat_id=record.upstream_chat_id, requested_backend=record.requested_model,
                    verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
                        methods=("file_exists", "size_checked", "size_nonzero", "sha256_checked"),
                        details={"sha256": digest}))


def load_task_result(store: Any, record: Any, *, include_text: bool) -> tuple[Artifact, str | None] | None:
    saved = store.get_media_artifacts(record.operation_id)
    if not saved:
        return None
    reports = [item for item in saved if item['kind'] == 'report']
    if len(reports) != 1 or not operation_account_matches(record):
        raise TaskResultUnavailable("Task artifact ownership could not be verified.")
    item = reports[0]
    expected = _destination(store, record)
    path = Path(item["local_path"])
    if path != expected or item["kind"] != "report" or item["mime_type"] != "text/markdown":
        raise TaskResultUnavailable("Task artifact was removed or changed.")
    digest, text = _verified_preview(path, item, include_text)
    identity = item["artifact_id"]
    # Preserve all valid pre-existing path-only locators on upgrade.
    if identity not in {_report_identity(path, digest), artifact_id(ArtifactKind.REPORT, local_path=str(path))}:
        raise TaskResultUnavailable("Task artifact identity changed.")
    artifact = _report_artifact(record, path, item["size_bytes"], digest, identity)
    if _destination(store, record) != path or not operation_account_matches(record):
        raise TaskResultUnavailable("Task artifact account changed.")
    return artifact, text


def load_task_files(store: Any, record: Any) -> tuple[Artifact, ...]:
    """Revalidate every committed file without contacting the upstream service."""
    if not store.task_files_committed(record.operation_id) or not operation_account_matches(record):
        raise TaskResultUnavailable('Task file manifest unavailable.')
    root = _destination(store, record).parent
    artifacts = []
    for item in store.get_media_artifacts(record.operation_id):
        if item['kind'] != 'file':
            continue
        path = Path(item['local_path'])
        if path.parent != root or not path.name.startswith('task-file-'):
            raise TaskResultUnavailable('Task file was removed or changed.')
        digest = item['sha256']
        verify_task_file_bytes(path, item['size_bytes'], digest)
        artifacts.append(Artifact(id=item['artifact_id'], kind=ArtifactKind.FILE, state=ArtifactState.LOCAL,
                                  local_path=str(path), mime_type=item['mime_type'], size_bytes=item['size_bytes'],
                                  source_chat_id=record.upstream_chat_id,
                                  verification=ArtifactVerification(ArtifactVerificationStatus.VERIFIED,
                                      methods=('exact_candidate_file_card', 'sha256_checked'),
                                      details={'sha256': digest})))
    if _destination(store, record).parent != root or not operation_account_matches(record):
        raise TaskResultUnavailable('Task file account changed.')
    return tuple(artifacts)


def save_task_result(store: Any, record: Any, text: str) -> Artifact:
    if not text.strip() or not operation_account_matches(record):
        raise TaskResultUnavailable("A same-account nonempty Task answer is required.")
    encoded = text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    previous = load_task_result(store, record, include_text=False)
    if previous is not None:
        expected_hash = previous[0].verification.details["sha256"]
        if digest != expected_hash:
            raise TaskResultUnavailable("The Task answer differs from its saved artifact.")
        return previous[0]
    path = _destination(store, record)
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _destination(store, record)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".task-result-", delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            # An interrupted writer may already have published the same bytes.
            # Never replace a conflicting or aliased destination.
            pass
        # The publication link now owns the durable bytes. Remove our
        # temporary name before enforcing the unaliased readback invariant.
        temporary.unlink(missing_ok=True)
        temporary = None
        if _destination(store, record) != path:
            raise TaskResultUnavailable("The Task output destination changed.")
        verify_task_file_bytes(path, len(encoded), digest)
        for parent in (directory, directory.parent, directory.parent.parent):
            sync_task_directory(parent)
        artifact = _report_artifact(record, path, len(encoded), digest, _report_identity(path, digest))
        store.save_task_result_artifact(record.operation_id, artifact)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    loaded = load_task_result(store, record, include_text=False)
    if loaded is None or loaded[0].verification.details["sha256"] != digest:
        raise TaskResultUnavailable("The Task result could not be read back.")
    return loaded[0]
