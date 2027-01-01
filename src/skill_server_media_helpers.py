"""Media artifact result helpers and image edit implementation for skill_server."""

from dataclasses import replace
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Optional

from .adapters import append_artifact_block, attach_domain_result, domain_text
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
    add_media_cleanup_evidence,
    video_options_error,
)
from .services.media_storage import (
    _MediaSaveOutcome,
    _valid_media_filename,
)
from .skill_server_helpers import (
    _error_text,
    _invalid_argument_result,
    _normalize_model,
    _s,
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
        artifacts = merge_artifacts(
            artifacts,
            extract_response_artifacts(
                SimpleNamespace(media=recovered_media, metadata=getattr(response, "metadata", [])),
                media_type=media_type,
                requested_backend=requested_model,
                request_model=request_model,
                effective_backend=effective_backend,
                observed_backend=observed_backend,
            ),
        )
    if saved_media:
        artifacts = merge_artifacts(
            _s().reconcile_remote_media_types(artifacts, saved_media.artifacts),
            saved_media.artifacts,
        )
    data = ArtifactResultData(
        state=_s().classify_generated_media(
            response,
            artifacts,
            media_type,
            saved_media.failures if saved_media else (),
        ),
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


async def _edit_media_impl(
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
    if not background and operation_id is not None:
        return domain_text(
            _invalid_argument_result("operation_id requires background=true."),
            "operation_id requires background=true.",
        )
    if not prompt.strip():
        return domain_text(_invalid_argument_result("prompt must not be blank."), "Error: prompt must not be blank.")
    if not image_path.strip():
        return domain_text(
            _invalid_argument_result("image_path must not be blank."),
            "Error: image_path must not be blank.",
        )
    if not _valid_media_filename(filename):
        return domain_text(
            _invalid_argument_result("filename must be a single non-empty file name."),
            "Error: filename must be a single non-empty file name.",
        )
    invalid = video_options_error(
        media_type="image",
        model=model,
        thinking_level=thinking_level,
        duration_seconds=None,
        delete_after_seconds=delete_after_seconds,
        background=background,
        aspect_ratio=aspect_ratio,
        output_format=output_format,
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
                "prompt": prompt,
                "media_type": "image",
                "model": model,
                "thinking_level": thinking_level,
                "image_path": safe_image_path,
                "output_dir": output_dir,
                "filename": filename,
                "retain_chat": retain_chat,
                "delete_after_seconds": delete_after_seconds,
                "edit": True,
                "aspect_ratio": aspect_ratio,
            }
            if resolution is not None:
                edit_request["resolution"] = resolution
            if output_format is not None:
                edit_request["output_format"] = output_format
            submission = await submit_media(edit_request, operation="edit", operation_id=operation_id)
            return domain_text(
                submission,
                "Media edit submitted." if submission.ok else "Media edit submission failed.",
                use_result_data=True,
            )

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
            "arguments": dict(
                prompt=f"Edit this image: {prompt}",
                files=[safe_image_path],
                model=request_model,
                thinking_level=thinking_level,
            ),
            "schedule_cleanup": _s().schedule_remote_chat_cleanup_from_response,
            "retain_chat": retain_chat,
            "delete_after_seconds": delete_after_seconds,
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
            response,
            media_type="image",
            output_dir=output_dir,
            filename=filename,
            prompt=prompt,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            observed_backend=observed_backend_from_response(response),
            source_chat_id=response_chat_id(response),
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
            response,
            retain_chat=retain_chat or deferred,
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
                    response,
                    retain_chat=True,
                    delete_after_seconds=delete_after_seconds,
                    source="skill_edit:interrupted" + (":deferred" if deferred else ""),
                )
            except Exception:
                logger.exception("Could not persist interrupted compact edit cleanup")
