"""Thin MCP adapter for bounded Task browser observation and input."""

from __future__ import annotations

import base64
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters import append_artifact_block, domain_failure_text, domain_text
from ..adapters.mcp_sdk import ImageContent, MCPServer, TextContent
from gemini_web_core.client_wrapper import get_gemini_client, initialize_client
from ..domain import DomainErrorCode, DomainResult, DomainWarning
from ..domain.task_browser import TaskBrowserObservation
from gemini_web_core.domain.artifacts import Artifact, ArtifactKind, ArtifactState, ArtifactVerificationStatus
from ..services.browser_frame_storage import MAX_INLINE_FRAME_BYTES, read_verified_browser_frame
from ..services.task_browser import TaskBrowserDependencies, TaskBrowserService
from gemini_web_core.services.web_context_transport import fetch_task_metadata, fetch_task_browser_turn
from .annotations import DESTRUCTIVE_REMOTE


def _service() -> TaskBrowserService:
    return TaskBrowserService(TaskBrowserDependencies(
        client_initializer=initialize_client,
        client_provider=get_gemini_client,
        read_turn=fetch_task_browser_turn,
        read_task=fetch_task_metadata,
    ))


def _inline_image(artifact: Artifact) -> ImageContent | None:
    if (artifact.kind is not ArtifactKind.IMAGE or artifact.state is not ArtifactState.LOCAL
            or artifact.verification.status is not ArtifactVerificationStatus.VERIFIED
            or artifact.mime_type != 'image/png' or not artifact.local_path):
        return None
    expected = artifact.verification.details.get("sha256")
    if not isinstance(expected, str):
        return None
    dimensions = None
    if artifact.width is not None or artifact.height is not None:
        if type(artifact.width) is not int or type(artifact.height) is not int:
            return None
        dimensions = (artifact.width, artifact.height)
    try:
        frame = read_verified_browser_frame(
            Path(artifact.local_path), expected_size=artifact.size_bytes, expected_digest=expected,
            dimensions=dimensions, maximum=MAX_INLINE_FRAME_BYTES,
        )
    except (OSError, ValueError, RuntimeError):
        return None
    return ImageContent(type="image", data=base64.b64encode(frame.data).decode("ascii"), mimeType="image/png")  # type: ignore[call-arg]



def _checked_receipt(result: DomainResult[TaskBrowserObservation], chat_id: str,
                     response_id: str | None, candidate_id: str | None) -> DomainResult[TaskBrowserObservation]:
    data = result.data
    if data is None:
        return result
    if (data.chat_id != chat_id or response_id is not None and data.response_id != response_id
            or candidate_id is not None and data.candidate_id != candidate_id):
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
            "The browser receipt belongs to another or unverified turn; inspect existing action state before retrying.",
            verification_status="browser_receipt_unverified")
    artifacts = data.artifacts
    if (len(artifacts) > 1 or any(artifact.source_chat_id not in (None, data.chat_id)
            or artifact.state is ArtifactState.LOCAL and artifact.verification.status is ArtifactVerificationStatus.VERIFIED
            and (not data.frame_sha256 or artifact.verification.details.get("sha256") != data.frame_sha256)
            for artifact in artifacts)):
        # Do not publish a foreign/ambiguous file locator in either the JSON
        # metadata or the human text. Preserve the original consumed action.
        return DomainResult.failure(DomainErrorCode.VERIFICATION_FAILED,
            "The browser frame receipt does not match this observation; do not repeat a consumed action.",
            data=replace(data, state="outcome_unverified", artifacts=(), frame_sha256=None),
            warnings=result.warnings, verification_status="browser_receipt_unverified")
    return result


def register_task_browser_tools(mcp: MCPServer) -> None:
    @mcp.tool(annotations=DESTRUCTIVE_REMOTE)
    async def gemini_task_browser(
        chat_id: str,
        response_id: str | None = None,
        candidate_id: str | None = None,
        browser_input: dict[str, Any] | None = None,
        action_id: str | None = None,
        expected_frame_sha256: str | None = None,
        known_frame_sha256: str | None = None,
        include_image: bool = True,
    ) -> list[TextContent | ImageContent]:
        """Capture a verified Task browser frame or send one explicitly requested input.

        Read the latest frame or provide exact response_id and candidate_id.
        For observation only, pass the last frame hash as known_frame_sha256 to
        receive metadata when unchanged. Set include_image=false for file only.
        Input requires both IDs, expected_frame_sha256, a unique action_id (20+
        characters), and a completed or waiting Task. Use click/scroll/key/type
        and frame x/y. Actions never replay. Verify website effects independently;
        exclusive pause is unavailable. Requires the browser-control extra.
        """
        try:
            result = await _service().observe(
                chat_id, response_id=response_id, candidate_id=candidate_id,
                browser_input=browser_input, action_id=action_id,
                expected_frame_sha256=expected_frame_sha256,
                known_frame_sha256=known_frame_sha256,
            )
        except Exception:
            result = DomainResult.failure(
                DomainErrorCode.INTERNAL_ERROR, 'Task browser request could not be completed.',
                verification_status='browser_adapter_unverified',
            )
        result = _checked_receipt(result, chat_id, response_id, candidate_id)
        artifacts = result.data.artifacts if result.data is not None else ()
        image = _inline_image(artifacts[0]) if include_image and len(artifacts) == 1 else None
        if (include_image and artifacts and image is None and
                artifacts[0].verification.status is ArtifactVerificationStatus.VERIFIED
                and type(artifacts[0].size_bytes) is int and 0 < artifacts[0].size_bytes <= MAX_INLINE_FRAME_BYTES):
            result = replace(result, warnings=(*result.warnings, DomainWarning(
                code="browser_inline_frame_unverified", message="The optional inline frame could not be independently re-read.",
            )))
        text = "Task browser observation returned." if result.ok else domain_failure_text(result)
        if result.data is not None and result.data.state == "frame_unchanged":
            text = "Task browser frame unchanged."
        content: list[TextContent | ImageContent] = list(append_artifact_block(
            domain_text(result, text, use_result_data=True), artifacts,
        ))
        if image is not None:
            content.append(image)
        return content
