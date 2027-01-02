"""Common human-readable artifact formatting for MCP adapters."""

from __future__ import annotations

from collections.abc import Sequence
import html
import unicodedata

from .mcp_sdk import TextContent
from .literal_text import literal_media_label

from ..domain import Artifact, ArtifactKind, DomainResult
from ..services.web_urls import observed_http_url
from gemini_web_core.domain.artifacts import ArtifactState, ArtifactVerificationStatus
from ..domain.operation_text import without_saved_preview
from gemini_web_core.domain.operations import OperationReadData


def omit_saved_preview(
    result: DomainResult[OperationReadData],
) -> tuple[DomainResult[OperationReadData], bool]:
    """Omit only the exact preview bound to the verified full output."""
    return without_saved_preview(result)


def _single_line(value: str, *, identifier: bool = False) -> str:
    """Keep each artifact as one row; the structured payload retains exact values."""
    def render(char: str) -> str:
        if char == "\n":
            return r"\n"
        if char == "\r":
            return r"\r"
        if char == "\t":
            return r"\t"
        if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} or (identifier and char == "`"):
            return f"\\u{ord(char):04x}" if ord(char) <= 0xffff else f"\\U{ord(char):08x}"
        return char
    return "".join(map(render, value))


def _display_local_path(value: str) -> str:
    """Unshortened local path; escape only ambiguous row/markup delimiters."""
    return html.escape(_single_line(value), quote=False).replace("|", r"\|")


_MEDIA_KINDS = {ArtifactKind.IMAGE, ArtifactKind.VIDEO, ArtifactKind.AUDIO}


def _display_uri(artifact: Artifact) -> str | None:
    if not artifact.uri:
        return None
    if artifact.kind in _MEDIA_KINDS or artifact.state is ArtifactState.REMOTE:
        # A historical or local artifact may still carry the raw browser
        # observation. Retain exact structured data but do not offer an
        # unusable locator as a human-readable remote link.
        return observed_http_url(artifact.uri) or "(URI unavailable)"
    return _single_line(artifact.uri)


def format_artifact_block(
    artifacts: Sequence[Artifact],
    *,
    heading: str = "Artifacts",
    compact: bool = False,
) -> str:
    if not artifacts:
        return ""
    lines = [f"{_single_line(heading)}:"]
    for artifact in artifacts:
        if compact:
            entry = f"- [{artifact.kind.value}] `{_single_line(artifact.id, identifier=True)}`"
            location = _display_local_path(artifact.local_path) if artifact.local_path else _display_uri(artifact)
            if location:
                entry += f": {location}"
            if (artifact.state is not ArtifactState.LOCAL or not artifact.local_path
                    or artifact.verification.status is not ArtifactVerificationStatus.VERIFIED):
                entry += f" ({artifact.state.value}, {artifact.verification.status.value})"
            lines.append(entry)
            continue
        summary = [f"- [{artifact.kind.value}] `{_single_line(artifact.id, identifier=True)}`", f"state={artifact.state.value}"]
        if artifact.title:
            summary.append(literal_media_label(artifact.title))
        if location := _display_uri(artifact):
            summary.append(f"uri={location}")
        if artifact.local_path:
            summary.append(f"file={_display_local_path(artifact.local_path)}")
        if artifact.mime_type:
            summary.append(f"mime={_single_line(artifact.mime_type)}")
        if artifact.size_bytes is not None:
            summary.append(f"bytes={artifact.size_bytes}")
        if artifact.width is not None and artifact.height is not None:
            summary.append(f"dimensions={artifact.width}x{artifact.height}")
        if artifact.duration_seconds is not None:
            summary.append(f"duration={artifact.duration_seconds:.2f}s")
        summary.append(f"verification={artifact.verification.status.value}")
        lines.append(" | ".join(summary))
    return "\n".join(lines)


def append_artifact_block(
    content: list[TextContent],
    artifacts: Sequence[Artifact],
    *,
    heading: str = "Artifacts",
    compact: bool = False,
) -> list[TextContent]:
    block = format_artifact_block(artifacts, heading=heading, compact=compact)
    if not block:
        return content
    if not content:
        return [TextContent(type="text", text=block)]
    first = content[0]
    separator = "\n\n" if first.text.strip() else ""
    return [first.model_copy(update={"text": f"{first.text}{separator}{block}"}), *content[1:]]



def saved_files_text(artifacts: Sequence[Artifact]) -> str:
    """Present only already verified local save receipts; never reopen a path."""
    lines = [
        f"{artifact.kind.value}: {_display_local_path(artifact.local_path)}"
        + (f" ({artifact.duration_seconds:.2f}s)" if artifact.duration_seconds is not None else "")
        for artifact in artifacts
        if artifact.state is ArtifactState.LOCAL and artifact.local_path
        and artifact.verification.status is ArtifactVerificationStatus.VERIFIED
    ]
    return "Saved files:\n" + "\n".join(lines) if lines else ""
