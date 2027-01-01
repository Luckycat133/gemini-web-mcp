"""Outcome construction, recovery, and response formatting helpers for src.tools.media."""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Optional, cast

from ..adapters import append_artifact_block, attach_domain_result, domain_text
from ..adapters.mcp_sdk import TextContent
from ..domain import Artifact, ArtifactKind, ArtifactResultData, ArtifactState, DomainErrorCode, DomainResult
from ..services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    extract_response_artifacts,
    merge_artifacts,
    observed_backend_from_response,
    response_chat_id,
    response_image_items,
)
from ..services.media_generation import (
    MediaGenerationProgress,
    add_media_cleanup_evidence,
    compose_media_prompt,
)
from ..services.media_storage import _MediaSaveOutcome
from ..services.music_recovery import music_response_identity

logger = logging.getLogger(__name__)


def _media() -> Any:
    mod = sys.modules.get("src.tools.media")
    return mod if mod is not None else importlib.import_module("src.tools.media")


async def _save_generated_media(*args: Any, **kwargs: Any) -> Any:
    facade = _media()
    return await facade._shared_save_generated_media(
        *args,
        **kwargs,
        duration_probe=facade._probe_duration,
        track_probe=facade.probe_playable_av_tracks,
    )


def _prepend_backend_note(parsed: list[TextContent], note_lines: list[str]) -> list[TextContent]:
    if not parsed or not note_lines:
        return parsed
    first = parsed[0]
    prefix = "\n".join(note_lines).strip()
    if not prefix:
        return parsed
    return [TextContent(type="text", text=f"{prefix}\n\n{first.text}".strip()), *parsed[1:]]


@dataclass(frozen=True)
class _MediaJob:
    """Immutable request context shared across media generation phases."""

    prompt: str
    media_type: str
    requested_model: str
    request_model: str | None
    backend_label: str
    effective_alias: str
    note: str
    files: list[str] | None
    safe_image_path: str | None
    input_artifacts: tuple[Artifact, ...]


def _generation_prompt(job: _MediaJob) -> str:
    return compose_media_prompt(job.media_type, job.prompt)


def _media_failure_response(
    error: Exception,
    job: _MediaJob,
    message: str,
    progress: MediaGenerationProgress | None = None,
) -> list[TextContent]:
    failure_data = ArtifactResultData(
        state=ArtifactState.FAILED,
        requested_model=job.requested_model,
        request_model=job.request_model,
        effective_backend=job.backend_label,
        input_artifacts=job.input_artifacts,
        media_type=job.media_type,
        source_chat_id=progress.last_chat_id if progress else None,
    )
    result = artifact_exception_result(
        error,
        failure_data,
        logger=logger,
        operation=f"gemini_generate_media:{job.media_type}",
    )
    if progress is not None:
        result = add_media_cleanup_evidence(result, progress)
    return attach_domain_result([TextContent(type="text", text=message)], result, use_result_data=True)


async def _recover_music_media(client: object, response: object, job: _MediaJob) -> tuple[list, tuple[Artifact, ...]]:
    if job.media_type != "music" or (getattr(response, "media", None) or []):
        return [], ()
    remote_chat_id, rid, rcid = music_response_identity(response)
    if not rid:
        return [], ()
    try:
        recovered_media = await _media()._fetch_music_media_from_chat(client, remote_chat_id, rid=rid, rcid=rcid)
    except Exception as e:
        logger.warning("无法从远端 chat 恢复音乐媒体 error_type=%s", type(e).__name__)
        return [], ()
    recovered_artifacts = extract_response_artifacts(
        SimpleNamespace(
            images=[],
            videos=[],
            media=recovered_media,
            metadata=[remote_chat_id] if remote_chat_id else [],
        ),
        media_type=job.media_type,
        requested_backend=job.requested_model,
        request_model=job.request_model,
        effective_backend=job.backend_label,
        observed_backend=observed_backend_from_response(response),
    )
    return recovered_media, recovered_artifacts


@dataclass(frozen=True)
class _MediaOutcome:
    parsed: list[TextContent]
    artifacts_data: ArtifactResultData
    result: DomainResult
    save_outcome: "_MediaSaveOutcome"


async def _build_media_outcome(
    client: object,
    response: object,
    job: _MediaJob,
    output_dir: Optional[str],
    filename: Optional[str],
) -> _MediaOutcome:
    facade = _media()
    parsed = facade.parse_response(
        response,
        job.effective_alias,
        image_items=response_image_items(response, generated_only=True) if job.media_type == "image" else None,
    )
    remote_chat_id = response_chat_id(response)
    observed_backend = observed_backend_from_response(response)
    remote_artifacts = extract_response_artifacts(
        response,
        media_type=job.media_type,
        requested_backend=job.requested_model,
        request_model=job.request_model,
        effective_backend=job.backend_label,
        observed_backend=observed_backend,
    )
    recovered_media, recovered_artifacts = await facade._recover_music_media(client, response, job)
    save_outcome = await facade._save_generated_media(
        response,
        media_type=job.media_type,
        output_dir=output_dir,
        filename=filename,
        prompt=job.prompt,
        media_items=recovered_media or None,
        requested_model=job.requested_model,
        request_model=cast("str", job.request_model),
        effective_backend=job.backend_label,
        observed_backend=observed_backend,
        source_chat_id=remote_chat_id,
    )
    if save_outcome.lines:
        parsed[0].text = f"{parsed[0].text}\n\nSaved files:\n" + "\n".join(save_outcome.lines)
    artifacts = merge_artifacts(
        facade.reconcile_remote_media_types(remote_artifacts, save_outcome.artifacts),
        facade.reconcile_remote_media_types(recovered_artifacts, save_outcome.artifacts),
        save_outcome.artifacts,
    )
    input_artifacts = job.input_artifacts
    if job.safe_image_path:
        input_artifacts = (
            artifact_from_local_path(
                ArtifactKind.IMAGE,
                job.safe_image_path,
                title=Path(job.safe_image_path).name,
                requested_backend=job.requested_model,
                request_model=job.request_model,
                effective_backend=job.backend_label,
                observed_backend=observed_backend,
                source_chat_id=remote_chat_id,
            ),
        )
    artifact_state = facade.classify_generated_media(response, artifacts, job.media_type, save_outcome.failures)
    data = ArtifactResultData(
        state=artifact_state,
        artifacts=artifacts,
        input_artifacts=input_artifacts,
        requested_model=job.requested_model,
        request_model=job.request_model,
        effective_backend=job.backend_label,
        observed_backend=observed_backend,
        source_chat_id=remote_chat_id,
        media_type=job.media_type,
    )
    video_empty_action = (
        ("Review the cleanup status before retrying. " if remote_chat_id else "No upstream chat ID was observed. ")
        + "No usable video was returned. Do not duplicate the request until its state is known."
        if job.media_type == "video" and artifact_state == ArtifactState.EMPTY
        else None
    )
    result = artifact_result(
        data,
        save_failures=save_outcome.failures,
        empty_suggested_action=video_empty_action,
        empty_retryable=job.media_type != "video",
    )
    return _MediaOutcome(parsed=parsed, artifacts_data=data, result=result, save_outcome=save_outcome)


def _finalize_media_content(
    parsed: list[TextContent],
    job: _MediaJob,
    data: ArtifactResultData,
    response: object,
    save_outcome: "_MediaSaveOutcome",
) -> list[TextContent]:
    if save_outcome.failures and data.state != ArtifactState.FAILED:
        parsed[0].text = (
            f"{parsed[0].text}\n\n"
            "⚠️ Local artifact save was incomplete; use the remote URI or retry with another output directory."
        )
    note_lines = [f"后端: {job.backend_label}"]
    if job.note:
        note_lines.append(job.note)
    if job.media_type == "image":
        note_lines.append("说明: Pro redo 属于网页生成后的二次操作，不是独立首轮生成模型。")
    content = _prepend_backend_note(parsed, note_lines)
    if data.state == ArtifactState.FAILED:
        content[0].text = (
            f"{content[0].text}\n\n"
            f"❌ {job.media_type} 产物未能保存或通过本地验证。请检查输出目录后重试。"
        )
        return append_artifact_block(content, data.artifacts)
    if data.state == ArtifactState.EMPTY:
        empty_message = (
            f"⚠️ {job.media_type} 请求已完成，但没有返回可验证的媒体产物。"
            if (getattr(response, "text", "") or "").strip()
            else f"⚠️ {job.media_type} 请求已完成，但没有返回文本、图片、视频或音乐资源。"
        )
        next_step = (
            "尚未取得可验证的视频产物。"
            + ("请先检查清理状态；" if data.source_chat_id else "未取得上游聊天 ID；")
            + "确认任务状态后再决定是否重试。"
            if job.media_type == "video"
            else "请检查清理状态，再决定是否重试。"
        )
        content[0].text = f"{content[0].text}\n\n{empty_message}{next_step}"
        return content
    if data.state == ArtifactState.QUEUED:
        content[0].text = (
            f"{content[0].text}\n\n"
            f"⏳ {job.media_type} 请求已进入上游队列，尚未返回可验证产物。"
        )
        return content
    return append_artifact_block(content, data.artifacts)


def _invalid_image_response(image_error: str | None) -> list[TextContent]:
    return domain_text(
        DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            image_error or "Invalid image path.",
            suggested_action="Correct the image path and retry.",
            verification_status="input_rejected",
        ),
        f"❌ {image_error}",
    )


def _invalid_media_argument(message: str) -> list[TextContent]:
    return domain_text(
        DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            message,
            suggested_action="Correct the media request and retry.",
            verification_status="input_rejected",
        ),
        f"❌ {message}",
    )


def _initial_input_artifacts(
    safe_image_path: str | None,
    requested_model: str,
    request_model: str | None,
    effective_backend: str,
) -> tuple[Artifact, ...]:
    if not safe_image_path:
        return ()
    return (
        artifact_from_local_path(
            ArtifactKind.IMAGE,
            safe_image_path,
            title=Path(safe_image_path).name,
            requested_backend=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
        ),
    )
