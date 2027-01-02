"""Common human-readable artifact formatting for MCP adapters."""

from __future__ import annotations

from collections.abc import Sequence
import unicodedata

from .mcp_sdk import TextContent

from ..domain import Artifact, DomainResult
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
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} or (identifier and char == "`"):
            return f"\\u{ord(char):04x}" if ord(char) <= 0xffff else f"\\U{ord(char):08x}"
        return char
    return "".join(map(render, value))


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
            location = artifact.local_path or artifact.uri
            if location:
                entry += f": {_single_line(location)}"
            if (artifact.state is not ArtifactState.LOCAL or not artifact.local_path
                    or artifact.verification.status is not ArtifactVerificationStatus.VERIFIED):
                entry += f" ({artifact.state.value}, {artifact.verification.status.value})"
            lines.append(entry)
            continue
        summary = [f"- [{artifact.kind.value}] `{_single_line(artifact.id, identifier=True)}`", f"state={artifact.state.value}"]
        if artifact.title:
            summary.append(_single_line(artifact.title))
        if artifact.uri:
            summary.append(f"uri={_single_line(artifact.uri)}")
        if artifact.local_path:
            summary.append(f"file={_single_line(artifact.local_path)}")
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
