"""
媒体生成 MCP 工具
"""

from dataclasses import replace
import logging
from typing import Literal, Optional, cast

from gemini_web_core.client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup_from_response,
)
from gemini_web_core.constants import resolve_media_request

from ..adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..domain import (
    Artifact as Artifact,
    ArtifactKind as ArtifactKind,
    ArtifactResultData as ArtifactResultData,
    ArtifactState,
    DomainErrorCode as DomainErrorCode,
    DomainResult as DomainResult,
)
from ..services import (
    artifact_exception_result as artifact_exception_result,
    artifact_from_local_path as artifact_from_local_path,
    artifact_result as artifact_result,
    extract_response_artifacts as extract_response_artifacts,
    is_response_queued,
    merge_artifacts as merge_artifacts,
    observed_backend_from_response as observed_backend_from_response,
    probe_playable_av_tracks as probe_playable_av_tracks,
    response_chat_id as response_chat_id,
    response_image_items as response_image_items,
)
from ..services.media_generation import (
    ImageResolution,
    MediaGenerationProgress,
    MediaOutputFormat,
    MusicDuration,
    MusicGenre,
    MusicVocals,
    add_media_cleanup_evidence,
    compose_media_prompt as compose_media_prompt,
    generate_media_response,
    music_option_arguments,
    music_options_error,
    video_options_error,
)
from ..services.media_inputs import image_workflow_options_error
from ..services.media_storage import (
    _MediaSaveOutcome as _MediaSaveOutcome,
    _normalize_saved_image_extension as _normalize_saved_image_extension,
    _normalize_saved_paths as _normalize_saved_paths,
    _probe_duration as _probe_duration,
    _response_media_items as _response_media_items,
    _safe_media_filename as _safe_media_filename,
    _save_generated_media as _shared_save_generated_media,  # noqa: F401
    _saved_artifact_kind as _saved_artifact_kind,
    _saved_artifact_uri as _saved_artifact_uri,
    _unused_media_filename as _unused_media_filename,
    _valid_media_filename,
    classify_generated_media as classify_generated_media,
    reconcile_remote_media_types as reconcile_remote_media_types,
)
from ..services.music_recovery import (
    fetch_music_media_from_chat as _fetch_music_media_from_chat,  # noqa: F401
    media_from_music_card as _media_from_music_card,  # noqa: F401 - compatibility import
    music_response_identity as music_response_identity,
)
from ..services.native_media_generation import native_media_enabled
from ..services.native_media_inline import submit_and_wait_native_media
from .annotations import MUTATES_REMOTE
from .media_helpers import (  # noqa: F401
    _MediaJob as _MediaJob,
    _MediaOutcome as _MediaOutcome,
    _build_media_outcome as _build_media_outcome,
    _finalize_media_content as _finalize_media_content,
    _generation_prompt as _generation_prompt,
    _initial_input_artifacts as _initial_input_artifacts,
    _invalid_image_response as _invalid_image_response,
    _invalid_media_argument as _invalid_media_argument,
    _media_failure_response as _media_failure_response,
    _prepend_backend_note as _prepend_backend_note,
    _recover_music_media as _recover_music_media,
    _save_generated_media as _save_generated_media,
)
from .utils import (
    parse_response as parse_response,
    validate_optional_image_path,
    validate_optional_video_path,
)

logger = logging.getLogger(__name__)


def register_media_tools(mcp: MCPServer) -> None:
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
        aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
        resolution: ImageResolution | None = None,
        output_format: MediaOutputFormat | None = None,
        image_paths: list[str] | None = None,
        video_path: Optional[str] = None,
        source_operation_id: str | None = None,
        source_artifact_id: str | None = None,
        music_duration: MusicDuration | None = None,
        music_vocals: MusicVocals | None = None,
        music_genre: MusicGenre | None = None,
    ) -> list[TextContent]:
        """生成媒体；默认后台运行，以 operation_id 查询任务状态和结果。

        使用 gemini_get_operation_status / gemini_get_operation_result 查询；
        background=false 显式选择同步模式，不接受 operation_id。
        同步网页视频和音乐会等待原任务，未取得可验证结果时可继续查询返回的任务句柄。
        后台生图支持有序 image_paths，也可用 source_operation_id 和可选
        source_artifact_id 续编已保存的图片。源图排在本地参考图前。
        图片支持 aspect_ratio（16:9、9:16、1:1、4:3、3:4）、resolution（1K、2K）及 output_format="image" 或 "gif"（GIF 不支持 resolution 且仅支持 16:9/9:16）。
        网页视频支持 duration_seconds=10 或 15，aspect_ratio="16:9" 或 "9:16"，
        以及 output_format="video" 或 "gif"（GIF 不支持 duration_seconds）。
        网页音乐支持 music_duration（short、standard）、music_vocals
        （instrumental、vocals、auto）及 music_genre。
        """
        if not background and operation_id is not None:
            return _invalid_media_argument("operation_id requires background=true.")
        if not prompt.strip():
            return _invalid_media_argument("prompt must not be blank.")
        if not _valid_media_filename(filename):
            return _invalid_media_argument("filename must be a single non-empty file name.")
        invalid = video_options_error(
            media_type=media_type,
            model=model,
            thinking_level=thinking_level,
            duration_seconds=duration_seconds,
            delete_after_seconds=delete_after_seconds,
            background=background,
            aspect_ratio=aspect_ratio,
            image_path=image_path,
            image_paths=image_paths,
            video_path=video_path,
            output_format=output_format,
            resolution=resolution,
        )
        if invalid:
            return _invalid_media_argument(invalid)
        invalid = music_options_error(
            media_type=media_type,
            music_duration=music_duration,
            music_vocals=music_vocals,
            music_genre=music_genre,
        )
        if invalid:
            return _invalid_media_argument(invalid)
        invalid = image_workflow_options_error(
            media_type=media_type,
            image_path=image_path,
            image_paths=image_paths,
            background=background,
            source_operation_id=source_operation_id,
            source_artifact_id=source_artifact_id,
        )
        if invalid:
            return _invalid_media_argument(invalid)
        valid_image, safe_image_path, image_error = validate_optional_image_path(image_path)
        if not valid_image:
            return _invalid_image_response(image_error)
        valid_video, safe_video_path, video_error = validate_optional_video_path(video_path)
        if not valid_video:
            return _invalid_media_argument(video_error or "Invalid video path.")

        request: dict[str, object] = {
            "prompt": prompt,
            "media_type": media_type,
            "model": model,
            "thinking_level": thinking_level,
            "image_path": safe_image_path,
            "output_dir": output_dir,
            "filename": filename,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds,
            "edit": False,
            "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "image_paths": image_paths,
            "source_operation_id": source_operation_id,
            "source_artifact_id": source_artifact_id,
            **music_option_arguments(music_duration, music_vocals, music_genre),
        }
        if safe_video_path is not None:
            request["video_path"] = safe_video_path
        if output_format is not None:
            request["output_format"] = output_format
        if resolution is not None:
            request["resolution"] = resolution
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
            files=[p for p in (safe_image_path, safe_video_path) if p] or None,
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
        try:
            client = get_gemini_client()
            if native_media_enabled(client, media_type):
                waited = await submit_and_wait_native_media(request, operation="gemini_generate_media")
                inline_data = waited.data
                summary = (
                    f"媒体任务 {inline_data.operation_id}，状态 {inline_data.state.value}。"
                    if inline_data and inline_data.operation_id
                    else ""
                )
                text = summary if waited.ok else f"{domain_failure_text(waited)}\n{summary}".rstrip()
                content = domain_text(waited, text, use_result_data=True)
                return append_artifact_block(content, getattr(inline_data, "artifacts", ()))
            await initialize_client()
            await cleanup_due_remote_chats(client)
            media_kwargs: dict[str, object] = {
                "arguments": dict(
                    prompt=_generation_prompt(job),
                    files=job.files,
                    model=job.request_model,
                    thinking_level=thinking_level,
                ),
                "schedule_cleanup": schedule_remote_chat_cleanup_from_response,
                "retain_chat": retain_chat,
                "delete_after_seconds": delete_after_seconds,
                "source": f"gemini_generate_media:{job.media_type}",
                "media_type": job.media_type,
                "duration_seconds": duration_seconds,
                "aspect_ratio": aspect_ratio,
                "progress": progress,
                **music_option_arguments(music_duration, music_vocals, music_genre),
            }
            if output_format is not None:
                media_kwargs["output_format"] = output_format
            if resolution is not None:
                media_kwargs["resolution"] = resolution
            response = await generate_media_response(client, **cast("dict", media_kwargs))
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
        cleanup_finalized = False
        try:
            outcome = await _build_media_outcome(client, response, job, output_dir, filename)
            content = _finalize_media_content(
                outcome.parsed,
                job,
                outcome.artifacts_data,
                response,
                outcome.save_outcome,
            )
            deferred = not retain_chat and (
                outcome.artifacts_data.state == ArtifactState.QUEUED or bool(outcome.save_outcome.failures)
            )
            cleanup = await finalize_remote_chat_cleanup_from_response(
                response,
                retain_chat=retain_chat or deferred,
                delete_after_seconds=delete_after_seconds,
                source=f"gemini_generate_media:{job.media_type}" + (":deferred" if deferred else ""),
            )
            result = replace(
                outcome.result,
                meta=replace(outcome.result.meta, details={**outcome.result.meta.details, "cleanup": cleanup}),
            )
            result = add_media_cleanup_evidence(result, progress, cleanup)
            finalized = attach_domain_result(content, result, use_result_data=True)
            cleanup_finalized = True
            return finalized
        finally:
            if not cleanup_finalized:
                try:
                    deferred = is_response_queued(response) and not retain_chat
                    schedule_remote_chat_cleanup_from_response(
                        response,
                        retain_chat=True,
                        delete_after_seconds=delete_after_seconds,
                        source=f"gemini_generate_media:{job.media_type}:interrupted" + (":deferred" if deferred else ""),
                    )
                except Exception as cleanup_error:
                    logger.warning(
                        "Could not persist interrupted media cleanup error_type=%s",
                        type(cleanup_error).__name__,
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
        music_genre: MusicGenre | None = None,
        image_path: Optional[str] = None,
    ) -> list[TextContent]:
        """生成音乐（Lyria 3.5）；默认后台运行，以操作句柄查询状态和结果。

        使用 gemini_get_operation_status / gemini_get_operation_result 查询；
        background=false 显式选择同步模式，不接受 operation_id。
        同步网页音乐未取得可验证结果时，可继续查询返回的原任务句柄。
        可选 music_duration（short、standard）、music_vocals（instrumental、vocals、auto）、
        music_genre 及 image_path（照片配乐）。
        """
        result = await gemini_generate_media(
            prompt=prompt,
            media_type="music",
            model=model,
            thinking_level=thinking_level,
            image_path=image_path,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            output_dir=output_dir,
            filename=filename,
            background=background,
            operation_id=operation_id,
            music_duration=music_duration,
            music_vocals=music_vocals,
            music_genre=music_genre,
        )
        return cast(list[TextContent], result)
