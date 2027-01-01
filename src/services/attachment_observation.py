"""Local attachment identity observations; no file contents or paths are uploaded here."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
import stat

from ..domain import Artifact, ArtifactState, ArtifactVerification, ArtifactVerificationStatus


@dataclass(frozen=True)
class AttachmentObservation:
    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def observe(cls, path: str) -> "AttachmentObservation":
        info = Path(path).stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise OSError("Attachment is not a nonempty regular file")
        return cls(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def matches(self) -> bool:
        try:
            return self == self.observe(self.path)
        except OSError:
            return False


def attachments_match(files: Sequence[str], observations: Sequence[AttachmentObservation]) -> bool:
    """An optional fence; callers that supplied evidence must bind every path."""
    return not observations or (
        tuple(files) == tuple(item.path for item in observations)
        and all(item.matches() for item in observations)
    )


def invalidate_attachment_artifact(artifact: Artifact) -> Artifact:
    return replace(artifact, state=ArtifactState.FAILED, verification=ArtifactVerification(
        ArtifactVerificationStatus.FAILED, methods=(*artifact.verification.methods, "input_file_identity_changed"),
    ))
