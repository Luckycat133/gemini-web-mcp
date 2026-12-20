"""Media generation and image editing tool handlers for skill_server."""

from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Optional

from .adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from .adapters.mcp_sdk import TextContent
from .domain import (
    Artifact,
    ArtifactKind,
    ArtifactResultData,
    ArtifactState,
)
from .services import (
    artifact_exception_result,
    artifact_from_local_path,
    artifact_result,
    extract_response_artifacts,
    is_response_queued,
    merge_artifacts,
    observed_backend_from_response,
    response_chat_id,
)
from .services.media_generation import (
    ImageResolution,
    MediaGenerationProgress,
    MediaOutputFormat,
    MusicDuration,
    MusicGenre,
    MusicVocals,
    add_media_cleanup_evidence,
    compose_media_prompt,
    music_option_arguments,
    music_options_error,
    video_options_error,
)
from .services.media_inputs import image_workflow_options_error
from .services.media_storage import (
    _MediaSaveOutcome,
    _valid_media_filename,
)
from .services.music_recovery import music_response_identity
from .tools.annotations import MUTATES_REMOTE
from .skill_server_helpers import _s, _tool_if


import logging
from types import SimpleNamespace
from .skill_server_helpers import (
    _error_text,
    _invalid_argument_result,
    _normalize_media_type,
    _normalize_model,
)
logger = logging.getLogger(__name__)






def _skill_input_artifacts(
    safe_image_path: Optional[str],
    requested_model: str,
    request_model: Optional[str],
    effective_backend: Optional[str],
    *,
    observed_backend: Optional[str] = None,
    source_chat_id: Optional[str] = None,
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
            observed_backend=observed_backend,
            source_chat_id=source_chat_id,
        ),
    )


def _skill_media_result(
    response: Any,
    input_artifacts: tuple[Artifact, ...],
    *,
    requested_model: str,
    request_model: Optional[str],
    effective_backend: Optional[str],
    media_type: str,
    recovered_media: Optional[list] = None,
    saved_media: Optional[_MediaSaveOutcome] = None,
) -> tuple[ArtifactResultData, Any]:
    observed_backend = observed_backend_from_response(response)
    artifacts = extract_response_artifacts(
        response,
        media_type=media_type,
        requested_backend=requested_model,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
    )
    if recovered_media:
        artifacts = merge_artifacts(artifacts, extract_response_artifacts(
            SimpleNamespace(media=recovered_media, metadata=getattr(response, "metadata", [])),
            media_type=media_type, requested_backend=requested_model, request_model=request_model,
            effective_backend=effective_backend, observed_backend=observed_backend,
        ))
    if saved_media:
        artifacts = merge_artifacts(_s().reconcile_remote_media_types(artifacts, saved_media.artifacts), saved_media.artifacts)
    data = ArtifactResultData(
        state=_s().classify_generated_media(response, artifacts, media_type, saved_media.failures if saved_media else ()),
        artifacts=artifacts,
        input_artifacts=input_artifacts,
        requested_model=requested_model,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        source_chat_id=response_chat_id(response),
        media_type=media_type,
    )
    video_empty_action = (
        (
            "Review the cleanup status before retrying. "
            if data.source_chat_id
            else "No upstream chat ID was observed. "
        )
        + "No usable video was returned. Do not duplicate the request until its state is known."
        if media_type == "video" and data.state == ArtifactState.EMPTY
        else None
    )
    return data, artifact_result(
        data,
        save_failures=saved_media.failures if saved_media else (),
        empty_suggested_action=video_empty_action,
        empty_retryable=media_type != "video",
    )


@_tool_if("create", annotations=MUTATES_REMOTE)
async def create(
    prompt: str,
    type: Literal["image", "video", "music"] = "image",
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
    """Generate image/video/music in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    Synchronous Web video and music wait on the original job. Use the returned
    handle to recover a result if no verified artifact is available yet.
    Background images accept ordered image_paths and can edit a verified saved
    image by source_operation_id and optional source_artifact_id. The saved
    image is attached before any other references.
    Images accept aspect_ratio (16:9, 9:16, 1:1, 4:3, 3:4), resolution ("1K" or
    "2K" for static images), and output_format="image" or "gif" (GIF disables
    resolution and only allows 16:9/9:16).
    Web video accepts duration_seconds=10 or 15, aspect_ratio="16:9" or "9:16",
    and output_format="video" or "gif" (GIF disables duration_seconds).
    Web music accepts music_duration (short, standard), music_vocals
    (instrumental, vocals, auto), and music_genre.
    """
    if not background and operation_id is not None:
        return domain_text(_invalid_argument_result("operation_id requires background=true."),
                           "operation_id requires background=true.")
    if not prompt.strip():
        return domain_text(_invalid_argument_result("prompt must not be blank."), "Error: prompt must not be blank.")
    if not _valid_media_filename(filename):
        return domain_text(_invalid_argument_result("filename must be a single non-empty file name."),
                           "Error: filename must be a single non-empty file name.")
    requested_model = model
    media_type = _normalize_media_type(type)
    invalid = video_options_error(media_type=media_type, model=model, thinking_level=thinking_level,
                                  duration_seconds=duration_seconds, delete_after_seconds=delete_after_seconds,
                                  background=background, aspect_ratio=aspect_ratio, image_path=image_path,
                                  image_paths=image_paths, video_path=video_path, output_format=output_format,
                                  resolution=resolution)
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    invalid = music_options_error(
        media_type=media_type, music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    invalid = image_workflow_options_error(
        media_type=media_type, image_path=image_path, image_paths=image_paths, background=background,
        source_operation_id=source_operation_id, source_artifact_id=source_artifact_id,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    request_model: str | None = None
    effective_backend: str | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    response = None
    cleanup_finalized = False
    progress = MediaGenerationProgress()
    try:
        valid_image, safe_image_path, image_error = _s().validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )
        from .tools.utils import validate_optional_video_path
        valid_video, safe_video_path, video_error = validate_optional_video_path(video_path)
        if not valid_video:
            return domain_text(
                _invalid_argument_result(video_error or "Invalid video path."),
                f"Error: {video_error}",
            )

        request: dict[str, Any] = {
            "prompt": prompt, "media_type": media_type, "model": model, "thinking_level": thinking_level,
            "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds, "edit": False, "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "image_paths": image_paths, "source_operation_id": source_operation_id,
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
            from .services.background import submit_media
            submission = await submit_media(request, operation="create", operation_id=operation_id)
            return domain_text(submission, "Media task submitted." if submission.ok else "Media task submission failed.",
                               use_result_data=True)

        client = _s().get_gemini_client()
        if _s().native_media_enabled(client, media_type):
            waited = await _s().submit_and_wait_native_media(request, operation="create")
            inline_data = waited.data
            summary = (f"Media operation {inline_data.operation_id}: {inline_data.state.value}."
                       if inline_data and inline_data.operation_id else "")
            text = summary if waited.ok else f"{domain_failure_text(waited)}\n{summary}".rstrip()
            content = domain_text(waited, text, use_result_data=True)
            return append_artifact_block(content, getattr(inline_data, "artifacts", ()))
        await _s().initialize_client()
        await _s().cleanup_due_remote_chats(client)

        model = _normalize_model(model)
        media_request = _s().resolve_media_request(model, media_type, thinking_level)
        request_model = media_request["request_model"]
        effective_backend = media_request["backend_label"]

        media_prompt = compose_media_prompt(media_type, prompt)
        files = [p for p in (safe_image_path, safe_video_path) if p] or None
        input_artifacts = _skill_input_artifacts(safe_image_path, requested_model, request_model, effective_backend)

        media_kwargs: dict[str, Any] = {
            "arguments": dict(prompt=media_prompt, files=files, model=request_model, thinking_level=thinking_level),
            "schedule_cleanup": _s().schedule_remote_chat_cleanup_from_response,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds,
            "source": f"skill_create:{media_type}",
            "media_type": media_type,
            "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            "progress": progress,
            **music_option_arguments(music_duration, music_vocals, music_genre),
        }
        if output_format is not None:
            media_kwargs["output_format"] = output_format
        if resolution is not None:
            media_kwargs["resolution"] = resolution
        response = await _s().generate_media_response(client, **media_kwargs)
        input_artifacts = _skill_input_artifacts(
            safe_image_path,
            requested_model,
            request_model,
            effective_backend,
            observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
        )
        recovered_media = []
        if media_type == "music" and not getattr(response, "media", None):
            cid, rid, rcid = music_response_identity(response)
            if rid:
                try:
                    recovered_media = await _s().fetch_music_media_from_chat(client, cid, rid=rid, rcid=rcid)
                except Exception:
                    logger.warning("Music read-back failed")
        saved_media = await _s()._save_generated_media(
            response, media_type=media_type, output_dir=output_dir, filename=filename, prompt=prompt,
            media_items=recovered_media or None, requested_model=requested_model, request_model=request_model,
            effective_backend=effective_backend, observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
        )
        data, result = _skill_media_result(
            response,
            input_artifacts,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            media_type=media_type,
            recovered_media=recovered_media,
            saved_media=saved_media,
        )
        content = _s()._format_response(
            response,
            media_type,
            backend_label=effective_backend,
            backend_note=media_request["note"],
        )
        if data.state == ArtifactState.EMPTY:
            content[0].text += "\n\nArtifact state: empty (no usable media URI was returned)."
            if media_type == "video":
                content[0].text += " Review cleanup status before retrying."
        elif data.state == ArtifactState.QUEUED:
            content[0].text += "\n\nArtifact state: queued (no completed media is available yet)."
        content = append_artifact_block(content, data.artifacts)
        if saved_media.lines:
            content[0].text += "\n\nSaved files:\n" + "\n".join(saved_media.lines)
        deferred = not retain_chat and (data.state == ArtifactState.QUEUED or bool(saved_media.failures))
        cleanup = await _s().finalize_remote_chat_cleanup_from_response(
            response, retain_chat=retain_chat or deferred,
            delete_after_seconds=delete_after_seconds,
            source=f"skill_create:{media_type}" + (":deferred" if deferred else ""),
        )
        result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
        result = add_media_cleanup_evidence(result, progress, cleanup)
        finalized = attach_domain_result(content, result, use_result_data=True)
        cleanup_finalized = True
        return finalized

    except Exception as e:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            input_artifacts=input_artifacts,
            media_type=media_type,
            source_chat_id=progress.last_chat_id,
        )
        result = artifact_exception_result(
            e,
            data,
            logger=logger,
            operation=f"skill_create:{media_type}",
        )
        result = add_media_cleanup_evidence(result, progress)
        return attach_domain_result(
            _error_text(e, "Create"),
            result,
            use_result_data=True,
        )
    finally:
        if response is not None and not cleanup_finalized:
            try:
                deferred = is_response_queued(response) and not retain_chat
                _s().schedule_remote_chat_cleanup_from_response(
                    response, retain_chat=True,
                    delete_after_seconds=delete_after_seconds,
                    source=f"skill_create:{media_type}:interrupted" + (":deferred" if deferred else ""),
                )
            except Exception:
                logger.exception("Could not persist interrupted compact create cleanup")


@_tool_if("edit", annotations=MUTATES_REMOTE)
async def edit(
    image_path: str,
    prompt: str,
    model: str = "flash",
    thinking_level: str = "standard",
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    output_dir: Optional[str] = None,
    filename: Optional[str] = None,
    background: bool = True,
    operation_id: Optional[str] = None,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: Literal["image", "gif"] | None = None,
) -> list[TextContent]:
    """Edit an image in the background by default.

    Use session(action="operation_status" or "operation_result", session_id=handle)
    to check the returned handle. Synchronous mode does not accept operation_id.
    """
    if not background and operation_id is not None:
        return domain_text(_invalid_argument_result("operation_id requires background=true."),
                           "operation_id requires background=true.")
    if not prompt.strip():
        return domain_text(_invalid_argument_result("prompt must not be blank."), "Error: prompt must not be blank.")
    if not image_path.strip():
        return domain_text(_invalid_argument_result("image_path must not be blank."), "Error: image_path must not be blank.")
    if not _valid_media_filename(filename):
        return domain_text(_invalid_argument_result("filename must be a single non-empty file name."),
                           "Error: filename must be a single non-empty file name.")
    invalid = video_options_error(
        media_type="image", model=model, thinking_level=thinking_level,
        duration_seconds=None, delete_after_seconds=delete_after_seconds,
        background=background, aspect_ratio=aspect_ratio, output_format=output_format,
        resolution=resolution,
    )
    if invalid:
        return domain_text(_invalid_argument_result(invalid), invalid, use_result_data=True)
    requested_model = model
    request_model: str | None = None
    effective_backend: str | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    response = None
    cleanup_finalized = False
    progress = MediaGenerationProgress()
    try:
        valid_image, safe_image_path, image_error = _s().validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )

        if background:
            from .services.background import submit_media
            edit_request: dict[str, Any] = {
                "prompt": prompt, "media_type": "image", "model": model, "thinking_level": thinking_level,
                "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
                "retain_chat": retain_chat,
                "delete_after_seconds": delete_after_seconds, "edit": True,
                "aspect_ratio": aspect_ratio,
            }
            if resolution is not None:
                edit_request["resolution"] = resolution
            if output_format is not None:
                edit_request["output_format"] = output_format
            submission = await submit_media(edit_request, operation="edit", operation_id=operation_id)
            return domain_text(submission, "Media edit submitted." if submission.ok else "Media edit submission failed.",
                               use_result_data=True)

        client = _s().get_gemini_client()
        await _s().initialize_client()
        await _s().cleanup_due_remote_chats(client)

        model = _normalize_model(model)
        media_request = _s().resolve_media_request(model, "image", thinking_level)
        request_model = media_request["request_model"]
        effective_backend = media_request["backend_label"]
        input_artifacts = _skill_input_artifacts(
            safe_image_path or image_path,
            requested_model,
            request_model,
            effective_backend,
        )

        edit_media_kwargs: dict[str, Any] = {
            "arguments": dict(prompt=f"Edit this image: {prompt}", files=[safe_image_path], model=request_model,
                              thinking_level=thinking_level),
            "schedule_cleanup": _s().schedule_remote_chat_cleanup_from_response,
            "retain_chat": retain_chat, "delete_after_seconds": delete_after_seconds,
            "source": "skill_edit",
            "media_type": "image",
            "aspect_ratio": aspect_ratio,
            "progress": progress,
        }
        if resolution is not None:
            edit_media_kwargs["resolution"] = resolution
        if output_format is not None:
            edit_media_kwargs["output_format"] = output_format
        response = await _s().generate_media_response(client, **edit_media_kwargs)
        input_artifacts = _skill_input_artifacts(
            safe_image_path or image_path,
            requested_model,
            request_model,
            effective_backend,
            observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
        )
        saved_media = await _s()._save_generated_media(
            response, media_type="image", output_dir=output_dir, filename=filename, prompt=prompt,
            requested_model=requested_model, request_model=request_model, effective_backend=effective_backend,
            observed_backend=observed_backend_from_response(response), source_chat_id=response_chat_id(response),
        )
        data, result = _skill_media_result(
            response,
            input_artifacts,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            media_type="image_edit",
            saved_media=saved_media,
        )
        content = _s()._format_response(
            response,
            "image",
            backend_label=effective_backend,
            backend_note=media_request["note"],
        )
        content = append_artifact_block(content, data.artifacts)
        if saved_media.lines:
            content[0].text += "\n\nSaved files:\n" + "\n".join(saved_media.lines)
        deferred = not retain_chat and (data.state == ArtifactState.QUEUED or bool(saved_media.failures))
        cleanup = await _s().finalize_remote_chat_cleanup_from_response(
            response, retain_chat=retain_chat or deferred,
            delete_after_seconds=delete_after_seconds,
            source="skill_edit" + (":deferred" if deferred else ""),
        )
        result = replace(result, meta=replace(result.meta, details={**result.meta.details, "cleanup": cleanup}))
        result = add_media_cleanup_evidence(result, progress, cleanup)
        finalized = attach_domain_result(content, result, use_result_data=True)
        cleanup_finalized = True
        return finalized

    except Exception as e:
        data = ArtifactResultData(
            state=ArtifactState.FAILED,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            input_artifacts=input_artifacts,
            media_type="image_edit",
            source_chat_id=progress.last_chat_id,
        )
        result = artifact_exception_result(
            e,
            data,
            logger=logger,
            operation="skill_edit",
        )
        result = add_media_cleanup_evidence(result, progress)
        return attach_domain_result(
            _error_text(e, "Edit"),
            result,
            use_result_data=True,
        )
    finally:
        if response is not None and not cleanup_finalized:
            try:
                deferred = is_response_queued(response) and not retain_chat
                _s().schedule_remote_chat_cleanup_from_response(
                    response, retain_chat=True,
                    delete_after_seconds=delete_after_seconds,
                    source="skill_edit:interrupted" + (":deferred" if deferred else ""),
                )
            except Exception:
                logger.exception("Could not persist interrupted compact edit cleanup")


