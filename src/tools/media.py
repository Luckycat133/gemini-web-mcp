"""
媒体生成 MCP 工具
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Optional, cast

from ..adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup_from_response,
)
from ..constants import resolve_media_request
from ..domain import Artifact, ArtifactKind, ArtifactResultData, ArtifactState, DomainResult
from ..services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    extract_response_artifacts,
    is_response_queued,
    merge_artifacts,
    observed_backend_from_response,
    probe_playable_av_tracks,
    response_chat_id,
    response_image_items,
)
from ..services.media_generation import (
    MediaGenerationProgress,
    MusicDuration,
    MusicVocals,
    add_media_cleanup_evidence,
    compose_media_prompt,
    generate_media_response,
    music_option_arguments,
    music_options_error as music_options_error,  # noqa: F401 - compatibility import
    persist_interrupted_media_cleanup,
    settle_media_response_cleanup,
    video_empty_suggested_action,
    video_options_error as video_options_error,  # noqa: F401 - compatibility import
)
from ..services.media_inputs import (
    image_workflow_options_error as image_workflow_options_error,  # noqa: F401 - compatibility import
    validate_media_generation_options,
)
from ..services.media_storage import (
    _MediaSaveOutcome,
    _normalize_saved_image_extension as _normalize_saved_image_extension,
    _normalize_saved_paths as _normalize_saved_paths,
    _probe_duration,
    _response_media_items as _response_media_items,
    _safe_media_filename as _safe_media_filename,
    _save_generated_media as _shared_save_generated_media,
    _saved_artifact_kind as _saved_artifact_kind,
    _saved_artifact_uri as _saved_artifact_uri,
    _unused_media_filename as _unused_media_filename,
    _valid_media_filename as _valid_media_filename,
    classify_generated_media,
    reconcile_remote_media_types,
)
from ..services.music_recovery import (
    fetch_music_media_from_chat as _fetch_music_media_from_chat,
    media_from_music_card as _media_from_music_card,  # noqa: F401 - compatibility import
    music_response_identity,
)
from ..services.native_media_generation import native_media_enabled
from ..services.native_media_inline import submit_and_wait_native_media
from .annotations import MUTATES_REMOTE
from .utils import parse_response, validate_optional_image_path

logger = logging.getLogger(__name__)


async def _save_generated_media(*args: Any, **kwargs: Any) -> _MediaSaveOutcome:
    return await _shared_save_generated_media(
        *args, **kwargs, duration_probe=_probe_duration, track_probe=probe_playable_av_tracks,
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
    error: Exception, job: _MediaJob, message: str, progress: MediaGenerationProgress | None = None,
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
        recovered_media = await _fetch_music_media_from_chat(client, remote_chat_id, rid=rid, rcid=rcid)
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
    parsed = parse_response(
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
    recovered_media, recovered_artifacts = await _recover_music_media(client, response, job)
    save_outcome = await _save_generated_media(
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
        reconcile_remote_media_types(remote_artifacts, save_outcome.artifacts),
        reconcile_remote_media_types(recovered_artifacts, save_outcome.artifacts),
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
    artifact_state = classify_generated_media(response, artifacts, job.media_type, save_outcome.failures)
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
    result = artifact_result(
        data,
        save_failures=save_outcome.failures,
        empty_suggested_action=video_empty_suggested_action(job.media_type, artifact_state, remote_chat_id),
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
        DomainResult.input_rejected(
            image_error or "Invalid image path.",
            suggested_action="Correct the image path and retry.",
        ),
        f"❌ {image_error}",
    )


def _invalid_media_argument(message: str) -> list[TextContent]:
    return domain_text(
        DomainResult.input_rejected(
            message,
            suggested_action="Correct the media request and retry.",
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


def register_media_tools(mcp: MCPServer):

    @mcp.tool(annotations=MUTATES_REMOTE)
    async def gemini_generate_media(
        prompt: str,
        media_type: Literal["image", "video", "music"],
        model: str = "flash",
        thinking_level: str = "standard",
        image_path: Optional[str] = None,
        retain_chat: bool = False,
        delete_after_seconds: Optional[int] = None,
        output_dir: Optional[str] = None,
        filename: Optional[str] = None,
        background: bool = True,
        operation_id: Optional[str] = None,
        duration_seconds: Optional[int] = None,
        aspect_ratio: Literal["16:9", "9:16"] | None = None,
        image_paths: list[str] | None = None,
        source_operation_id: str | None = None,
        source_artifact_id: str | None = None,
        music_duration: MusicDuration | None = None,
        music_vocals: MusicVocals | None = None,
    ) -> list[TextContent]:
        """生成媒体；默认后台运行，以 operation_id 查询任务状态和结果。

        使用 gemini_get_operation_status / gemini_get_operation_result 查询；
        background=false 显式选择同步模式，不接受 operation_id。
        同步网页视频和音乐会等待原任务，未取得可验证结果时可继续查询返回的任务句柄。
        后台生图支持有序 image_paths，也可用 source_operation_id 和可选
        source_artifact_id 续编已保存的图片。源图排在本地参考图前。
        视频可显式使用付费 API 模型 gemini-omni-1.2-flash，需 GEMINI_API_KEY
        及后台模式。此路线接受 3 至 15 秒的 duration_seconds。
        网页视频支持 duration_seconds=10 或 15，以及 aspect_ratio="16:9" 或 "9:16"。
        网页音乐支持 music_duration（short、standard）及
        music_vocals（instrumental、vocals、auto）。
        """
        validation_error = validate_media_generation_options(
            prompt=prompt,
            media_type=media_type,
            model=model,
            thinking_level=thinking_level,
            background=background,
            operation_id=operation_id,
            filename=filename,
            image_path=image_path,
            duration_seconds=duration_seconds,
            delete_after_seconds=delete_after_seconds,
            aspect_ratio=aspect_ratio,
            image_paths=image_paths,
            source_operation_id=source_operation_id,
            source_artifact_id=source_artifact_id,
            music_duration=music_duration,
            music_vocals=music_vocals,
        )
        if validation_error is not None:
            return _invalid_media_argument(validation_error[1])
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
        if not valid_image:
            return _invalid_image_response(image_error)

        request = {
            "prompt": prompt, "media_type": media_type, "model": model, "thinking_level": thinking_level,
            "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds, "edit": False, "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "image_paths": image_paths, "source_operation_id": source_operation_id,
            "source_artifact_id": source_artifact_id,
            **music_option_arguments(music_duration, music_vocals),
        }
        if background:
            from ..services.background import submit_media

            result = await submit_media(request, operation="gemini_generate_media", operation_id=operation_id)
            return domain_text(
                result,
                "媒体任务已提交，可用任务句柄查询状态和结果。" if result.ok else domain_failure_text(result),
                use_result_data=True,
            )

        media_request = resolve_media_request(model, media_type, thinking_level)
        job = _MediaJob(
            prompt=prompt,
            media_type=media_type,
            requested_model=model,
            request_model=media_request["request_model"],
            backend_label=media_request["backend_label"],
            effective_alias=media_request["effective_alias"],
            note=media_request["note"],
            files=[safe_image_path] if safe_image_path else None,
            safe_image_path=safe_image_path,
            input_artifacts=_initial_input_artifacts(
                safe_image_path,
                model,
                media_request["request_model"],
                media_request["backend_label"],
            ),
        )
        logger.info(
            "正在生成 %s，requested_model=%s effective_model=%s backend=%s",
            media_type,
            model,
            media_request["effective_alias"],
            media_request["backend_label"],
        )
        progress = MediaGenerationProgress()
        source_prefix = f"gemini_generate_media:{job.media_type}"
        response = None
        cleanup_finalized = False
        try:
            try:
                client = get_gemini_client()
                if native_media_enabled(client, media_type):
                    waited = await submit_and_wait_native_media(request, operation="gemini_generate_media")
                    inline_data = waited.data
                    summary = (f"媒体任务 {inline_data.operation_id}，状态 {inline_data.state.value}。"
                               if inline_data and inline_data.operation_id else "")
                    text = summary if waited.ok else f"{domain_failure_text(waited)}\n{summary}".rstrip()
                    content = domain_text(waited, text, use_result_data=True)
                    cleanup_finalized = True
                    return append_artifact_block(content, getattr(inline_data, "artifacts", ()))
                await initialize_client()
                await cleanup_due_remote_chats(client)
                response = await generate_media_response(
                    client,
                    arguments=dict(
                        prompt=_generation_prompt(job),
                        files=job.files,
                        model=job.request_model,
                        thinking_level=thinking_level,
                    ),
                    schedule_cleanup=schedule_remote_chat_cleanup_from_response,
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                    source=source_prefix,
                    media_type=job.media_type,
                    duration_seconds=duration_seconds,
                    aspect_ratio=aspect_ratio,
                    progress=progress,
                    **music_option_arguments(music_duration, music_vocals),
                )
            except Exception as e:
                return _media_failure_response(
                    e,
                    job,
                    (
                        f"后端: {job.backend_label}\n"
                        f"❌ {job.media_type} 生成失败，请查看结构化错误详情。\n"
                        "说明: 上游可能中止请求或长时间排队；请检查清理状态再决定是否重试。"
                    ),
                    progress,
                )

            outcome = await _build_media_outcome(client, response, job, output_dir, filename)
            content = _finalize_media_content(outcome.parsed, job, outcome.artifacts_data, response, outcome.save_outcome)
            settled_result = await settle_media_response_cleanup(
                response,
                state=outcome.artifacts_data.state,
                has_save_failures=bool(outcome.save_outcome.failures),
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=source_prefix,
                result=outcome.result,
                progress=progress,
                finalize_fn=finalize_remote_chat_cleanup_from_response,
            )
            finalized = attach_domain_result(content, settled_result, use_result_data=True)
            cleanup_finalized = True
            return finalized
        finally:
            if not cleanup_finalized:
                persist_interrupted_media_cleanup(
                    response,
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                    source=source_prefix,
                    schedule_fn=schedule_remote_chat_cleanup_from_response,
                    is_queued_fn=is_response_queued,
                    logger=logger,
                    warning_message="Could not persist interrupted media cleanup",
                    progress=progress,
                )

    @mcp.tool(annotations=MUTATES_REMOTE)
    async def gemini_generate_music(
        prompt: str,
        model: str = "flash",
        thinking_level: str = "standard",
        retain_chat: bool = False,
        delete_after_seconds: Optional[int] = None,
        output_dir: Optional[str] = None,
        filename: Optional[str] = None,
        background: bool = True,
        operation_id: Optional[str] = None,
        music_duration: MusicDuration | None = None,
        music_vocals: MusicVocals | None = None,
    ) -> list[TextContent]:
        """生成音乐；默认后台运行，以操作句柄查询状态和结果。

        使用 gemini_get_operation_status / gemini_get_operation_result 查询；
        background=false 显式选择同步模式，不接受 operation_id。
        同步网页音乐未取得可验证结果时，可继续查询返回的原任务句柄。
        可选 music_duration（short、standard）及 music_vocals（instrumental、vocals、auto）。
        """
        result = await gemini_generate_media(
            prompt=prompt,
            media_type="music",
            model=model,
            thinking_level=thinking_level,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            output_dir=output_dir,
            filename=filename,
            background=background,
            operation_id=operation_id,
            music_duration=music_duration,
            music_vocals=music_vocals,
        )
        return cast(list[TextContent], result)
