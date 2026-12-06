"""Local file primitives for independently verified operation artifacts."""

import hashlib
import os
from pathlib import Path
import tempfile


def link_artifact_bytes(path: Path, data: bytes, *, prefix: str, sync_file: bool = False) -> None:
    """Publish complete bytes without replacing an existing result, including a racing writer's."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            if sync_file:
                stream.flush()
                os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def matches_artifact_bytes(path: Path, size_bytes: int, sha256: str) -> bool:
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size != size_bytes:
            return False
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest == sha256 and path.stat().st_size == size_bytes
