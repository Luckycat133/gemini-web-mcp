"""Save a same-candidate generated Task file before remote cleanup."""

import hashlib
import os
import re
from pathlib import Path
import tempfile
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerification, ArtifactVerificationStatus
from gemini_web_core.domain.task_files import TaskFile
from .task_result_storage import TaskResultUnavailable, sync_task_directory, verify_task_file_bytes

MAX_TASK_FILE_BYTES = 50_000_000


async def save_task_file(client: Any, item: TaskFile, *, output_dir: Path, chat_id: str,
                         rid: str, rcid: str, account_matches: Callable[[], bool] = lambda: True) -> Artifact:
    """Download the structured card without redirects and save under a stable identity."""
    url = urlsplit(item.download_url)
    if (url.scheme != "https" or url.hostname != "contribution.usercontent.google.com"
            or url.path != "/download" or url.username or url.password or url.port):
        raise ValueError("Unverified Task download endpoint")
    identity = hashlib.sha256(f"{chat_id}\0{rid}\0{rcid}\0{item.card_id}".encode()).hexdigest()[:24]
    suffix = Path(item.name).suffix.lower()
    if not suffix or len(suffix) > 12 or not suffix[1:].isalnum():
        suffix = ".bin"
    if output_dir.is_symlink() or (output_dir.parent.name == "artifacts" and output_dir.parent.is_symlink()):
        raise ValueError("Task file destination is an alias")
    directory = output_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory_stat = directory.stat()
    path = directory / f"task-file-{identity}{suffix}"

    def verify_directory() -> None:
        current = directory.stat()
        if (output_dir.is_symlink() or (output_dir.parent.name == "artifacts" and output_dir.parent.is_symlink())
                or output_dir.resolve() != directory
                or (current.st_dev, current.st_ino) != (directory_stat.st_dev, directory_stat.st_ino)):
            raise ValueError("Task file destination changed")

    temporary = None
    try:
        if not account_matches():
            raise ValueError("Task account changed")
        async with client.stream("GET", item.download_url, allow_redirects=False, timeout=60) as response:
            if not account_matches():
                raise ValueError("Task account changed")
            if response.status_code != 200:
                raise ValueError("Task file download failed")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type and content_type not in {item.mime_type.lower(), "application/octet-stream"}:
                raise ValueError("Task file content type differs from card")
            # For identity (uncompressed) responses the HTTP length is
            # independent evidence against a silently truncated download.
            # Encoded responses expose decoded chunks, so their wire length
            # is not a statement about the saved byte count.
            declared = response.headers.get("content-length")
            encoding = response.headers.get("content-encoding", "").strip().lower()
            expected_size = None
            if declared is not None:
                if not isinstance(declared, str) or not re.fullmatch(r"[0-9]{1,12}", declared.strip()):
                    raise ValueError("Invalid Task file content length")
                if not encoding or encoding == "identity":
                    expected_size = int(declared)
                    if expected_size > MAX_TASK_FILE_BYTES:
                        raise ValueError("Task file content length exceeds the download limit")
            size = 0
            hasher = hashlib.sha256()
            verify_directory()
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".task-file-", delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                async for chunk in response.aiter_content():
                    if not account_matches():
                        raise ValueError("Task account changed")
                    if not isinstance(chunk, bytes):
                        raise ValueError("Invalid Task file bytes")
                    size += len(chunk)
                    if size > MAX_TASK_FILE_BYTES:
                        raise ValueError("Task file exceeds the download limit")
                    if expected_size is not None and size > expected_size:
                        raise ValueError("Task file content length differs from download")
                    hasher.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if expected_size is not None and size != expected_size:
                raise ValueError("Task file content length differs from download")
            if not size:
                raise ValueError("Task file is empty")
            digest = hasher.hexdigest()
        if not account_matches():
            raise ValueError("Task account changed")
        verify_directory()
        try:
            os.link(temporary, path)
        except FileExistsError:
            # An identical orphan from an interrupted save is reusable, but
            # an alias or mismatched byte stream is not.
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    verify_directory()
    try:
        verify_task_file_bytes(path, size, digest)
        sync_task_directory(directory)
        verify_directory()
        verify_task_file_bytes(path, size, digest)
    except TaskResultUnavailable as error:
        raise ValueError("Task file readback failed") from error
    if not account_matches():
        raise ValueError("Task account changed")
    return Artifact(id=f"artifact_{identity}", kind=ArtifactKind.FILE, state=ArtifactState.LOCAL,
                    title=item.name, local_path=str(path), mime_type=item.mime_type, size_bytes=size,
                    source_chat_id=chat_id, verification=ArtifactVerification(
                        ArtifactVerificationStatus.VERIFIED,
                        methods=("exact_candidate_file_card", "downloaded", "sha256_checked"),
                        details={"sha256": digest}))
