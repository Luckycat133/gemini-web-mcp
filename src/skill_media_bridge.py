"""Media generation and editing bridge for the compact skill MCP server."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Optional

from .adapters import append_artifact_block, attach_domain_result, domain_failure_text, domain_text
from .adapters.mcp_sdk import TextContent
from .client_wrapper import (
    cleanup_due_remote_chats,
    finalize_remote_chat_cleanup_from_response,
    get_gemini_client,
    initialize_client,
    schedule_remote_chat_cleanup_from_response,
)
from .constants import resolve_media_request
from .domain import Artifact, ArtifactKind, ArtifactResultData, ArtifactState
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
    MediaGenerationProgress,
    MusicDuration,
    MusicVocals,
    add_media_cleanup_evidence,
    compose_media_prompt,
    generate_media_response,
    music_option_arguments,
    persist_interrupted_media_cleanup,
    settle_media_response_cleanup,
    video_empty_suggested_action,
)
from .services.media_inputs import MediaValidationKind, validate_media_generation_options
from .services.media_storage import (
    _MediaSaveOutcome,
    _save_generated_media,
    classify_generated_media,
    reconcile_remote_media_types,
)
from .services.music_recovery import fetch_music_media_from_chat, music_response_identity
from .services.native_media_generation import native_media_enabled
from .services.native_media_inline import submit_and_wait_native_media
from .skill_session_bridge import (
    _default_normalize_model,
    _error_text,
    _format_response,
    _invalid_argument_result,
    _skill_sym,
    _validate_skill_image_input,
    logger,
)


def _default_normalize_media_type(media_type: str) -> str:
    aliases = {"img": "image", "picture": "image", "photo": "image"}
    return aliases.get(media_type.lower(), media_type)


def _reject_skill_media_option(kind: MediaValidationKind, message: str) -> list[TextContent]:
    if kind == "operation_id":
        return domain_text(_invalid_argument_result(message), message)
    if kind in {"blank_field", "filename"}:
        return domain_text(_invalid_argument_result(message), f"Error: {message}")
    return domain_text(_invalid_argument_result(message), message, use_result_data=True)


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
            reconcile_remote_media_types(artifacts, saved_media.artifacts),
            saved_media.artifacts,
        )
    source_chat_id = response_chat_id(response)
    state = classify_generated_media(response, artifacts, media_type, saved_media.failures if saved_media else ())
    data = ArtifactResultData(
        state=state,
        artifacts=artifacts,
        input_artifacts=input_artifacts,
        requested_model=requested_model,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        source_chat_id=source_chat_id,
        media_type=media_type,
    )
    return data, artifact_result(
        data,
        save_failures=saved_media.failures if saved_media else (),
        empty_suggested_action=video_empty_suggested_action(media_type, state, source_chat_id),
        empty_retryable=media_type != "video",
    )


async def _execute_sync_skill_media_validation_failure(
    exc: Exception, *, requested_model: str, media_type: str, cleanup_source: str, error_label: str,
) -> list[TextContent]:
    failure_data = ArtifactResultData(
        state=ArtifactState.FAILED,
        requested_model=requested_model,
        request_model=None,
        effective_backend=None,
        input_artifacts=(),
        media_type=media_type,
        source_chat_id=None,
    )
    result = artifact_exception_result(exc, failure_data, logger=logger, operation=cleanup_source)
    return attach_domain_result(_error_text(exc, error_label), result, use_result_data=True)


async def _execute_sync_skill_media(
    *,
    prompt: str,
    generation_prompt: str,
    requested_model: str,
    thinking_level: str,
    resolve_media_type: str,
    artifact_media_type: str,
    save_media_type: str,
    format_media_type: str,
    safe_image_path: Optional[str],
    input_artifact_path: Optional[str],
    retain_chat: bool,
    delete_after_seconds: Optional[int],
    output_dir: Optional[str],
    filename: Optional[str],
    cleanup_source: str,
    error_label: str,
    interrupted_log: str,
    include_state_notice: bool,
    native_request: Optional[dict[str, Any]] = None,
    duration_seconds: Optional[int] = None,
    aspect_ratio: Literal["16:9", "9:16"] | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    pass_media_generation_options: bool = False,
) -> list[TextContent]:
    """Shared synchronous media execution, artifact persistence, and interrupted-cleanup protection."""
    request_model: str | None = None
    effective_backend: str | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    response = None
    cleanup_finalized = False
    progress = MediaGenerationProgress()

    get_client_fn = _skill_sym("get_gemini_client", get_gemini_client)
    init_fn = _skill_sym("initialize_client", initialize_client)
    cleanup_due_fn = _skill_sym("cleanup_due_remote_chats", cleanup_due_remote_chats)
    normalize_model_fn = _skill_sym("_normalize_model", _default_normalize_model)
    resolve_req_fn = _skill_sym("resolve_media_request", resolve_media_request)
    sched_resp_fn = _skill_sym("schedule_remote_chat_cleanup_from_response", schedule_remote_chat_cleanup_from_response)
    finalize_resp_fn = _skill_sym(
        "finalize_remote_chat_cleanup_from_response", finalize_remote_chat_cleanup_from_response
    )
    fetch_music_fn = _skill_sym("fetch_music_media_from_chat", fetch_music_media_from_chat)
    format_fn = _skill_sym("_format_response", _format_response)
    gen_media_fn = _skill_sym("generate_media_response", generate_media_response)
    save_media_fn = _skill_sym("_save_generated_media", _save_generated_media)
    native_enabled_fn = _skill_sym("native_media_enabled", native_media_enabled)
    submit_native_fn = _skill_sym("submit_and_wait_native_media", submit_and_wait_native_media)

    try:
        client = get_client_fn()
        if native_request is not None and native_enabled_fn(client, resolve_media_type):
            waited = await submit_native_fn(native_request, operation="create")
            inline_data = waited.data
            summary = (
                f"Media operation {inline_data.operation_id}: {inline_data.state.value}."
                if inline_data and inline_data.operation_id
                else ""
            )
            text = summary if waited.ok else f"{domain_failure_text(waited)}\n{summary}".rstrip()
            content = domain_text(waited, text, use_result_data=True)
            cleanup_finalized = True
            return append_artifact_block(content, getattr(inline_data, "artifacts", ()))

        await init_fn()
        await cleanup_due_fn(client)

        normalized_model = normalize_model_fn(requested_model)
        media_request = resolve_req_fn(normalized_model, resolve_media_type, thinking_level)
        request_model = media_request["request_model"]
        effective_backend = media_request["backend_label"]
        files = [safe_image_path] if safe_image_path else None
        input_artifacts = _skill_input_artifacts(
            input_artifact_path, requested_model, request_model, effective_backend,
        )

        extra_gen_kwargs: dict[str, Any] = {}
        if pass_media_generation_options:
            extra_gen_kwargs = {
                "media_type": resolve_media_type,
                "duration_seconds": duration_seconds,
                "aspect_ratio": aspect_ratio,
                **music_option_arguments(music_duration, music_vocals),
            }

        response = await gen_media_fn(
            client,
            arguments=dict(
                prompt=generation_prompt,
                files=files,
                model=request_model,
                thinking_level=thinking_level,
            ),
            schedule_cleanup=sched_resp_fn,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=cleanup_source,
            progress=progress,
            **extra_gen_kwargs,
        )
        observed_backend = observed_backend_from_response(response)
        source_chat_id = response_chat_id(response)
        input_artifacts = _skill_input_artifacts(
            input_artifact_path,
            requested_model,
            request_model,
            effective_backend,
            observed_backend=observed_backend,
            source_chat_id=source_chat_id,
        )

        recovered_media = []
        if resolve_media_type == "music" and not getattr(response, "media", None):
            cid, rid, rcid = music_response_identity(response)
            if rid:
                try:
                    recovered_media = await fetch_music_fn(client, cid, rid=rid, rcid=rcid)
                except Exception:
                    logger.warning("Music read-back failed")

        saved_media = await save_media_fn(
            response,
            media_type=save_media_type,
            output_dir=output_dir,
            filename=filename,
            prompt=prompt,
            media_items=recovered_media or None,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            observed_backend=observed_backend,
            source_chat_id=source_chat_id,
        )
        data, result = _skill_media_result(
            response,
            input_artifacts,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            media_type=artifact_media_type,
            recovered_media=recovered_media or None,
            saved_media=saved_media,
        )
        content = format_fn(
            response,
            format_media_type,
            backend_label=effective_backend,
            backend_note=media_request["note"],
        )
        if include_state_notice:
            if data.state == ArtifactState.EMPTY:
                content[0].text += "\n\nArtifact state: empty (no usable media URI was returned)."
                if resolve_media_type == "video":
                    content[0].text += " Review cleanup status before retrying."
            elif data.state == ArtifactState.QUEUED:
                content[0].text += "\n\nArtifact state: queued (no completed media is available yet)."
        content = append_artifact_block(content, data.artifacts)
        if saved_media.lines:
            content[0].text += "\n\nSaved files:\n" + "\n".join(saved_media.lines)

        settled_result = await settle_media_response_cleanup(
            response,
            state=data.state,
            has_save_failures=bool(saved_media.failures),
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=cleanup_source,
            result=result,
            progress=progress,
            finalize_fn=finalize_resp_fn,
        )
        finalized = attach_domain_result(content, settled_result, use_result_data=True)
        cleanup_finalized = True
        return finalized
    except Exception as e:
        failure_data = ArtifactResultData(
            state=ArtifactState.FAILED,
            requested_model=requested_model,
            request_model=request_model,
            effective_backend=effective_backend,
            input_artifacts=input_artifacts,
            media_type=artifact_media_type,
            source_chat_id=progress.last_chat_id,
        )
        result = artifact_exception_result(
            e,
            failure_data,
            logger=logger,
            operation=cleanup_source,
        )
        result = add_media_cleanup_evidence(result, progress)
        return attach_domain_result(_error_text(e, error_label), result, use_result_data=True)
    finally:
        if not cleanup_finalized:
            persist_interrupted_media_cleanup(
                response,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=cleanup_source,
                schedule_fn=sched_resp_fn,
                is_queued_fn=is_response_queued,
                logger=logger,
                warning_message=interrupted_log,
                log_exception=True,
                progress=progress,
            )


async def create_bridge(
    *,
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
    aspect_ratio: Literal["16:9", "9:16"] | None = None,
    image_paths: list[str] | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
) -> list[TextContent]:
    norm_type_fn = _skill_sym("_normalize_media_type", _default_normalize_media_type)
    media_type = norm_type_fn(type)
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
        return _reject_skill_media_option(*validation_error)

    try:
        safe_image_path, image_err = _validate_skill_image_input(image_path)
    except Exception as e:
        return await _execute_sync_skill_media_validation_failure(
            e, requested_model=model, media_type=media_type, cleanup_source=f"skill_create:{media_type}", error_label="Create",
        )
    if image_err is not None:
        return image_err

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
        try:
            from .services.background import submit_media

            submission = await submit_media(request, operation="create", operation_id=operation_id)
            return domain_text(
                submission,
                "Media task submitted." if submission.ok else "Media task submission failed.",
                use_result_data=True,
            )
        except Exception as e:
            return await _execute_sync_skill_media_validation_failure(
                e, requested_model=model, media_type=media_type, cleanup_source=f"skill_create:{media_type}", error_label="Create",
            )

    return await _execute_sync_skill_media(
        prompt=prompt,
        generation_prompt=compose_media_prompt(media_type, prompt),
        requested_model=model,
        thinking_level=thinking_level,
        resolve_media_type=media_type,
        artifact_media_type=media_type,
        save_media_type=media_type,
        format_media_type=media_type,
        safe_image_path=safe_image_path,
        input_artifact_path=safe_image_path,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        output_dir=output_dir,
        filename=filename,
        cleanup_source=f"skill_create:{media_type}",
        error_label="Create",
        interrupted_log="Could not persist interrupted compact create cleanup",
        include_state_notice=True,
        native_request=request,
        duration_seconds=duration_seconds,
        aspect_ratio=aspect_ratio,
        music_duration=music_duration,
        music_vocals=music_vocals,
        pass_media_generation_options=True,
    )


async def edit_bridge(
    *,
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
) -> list[TextContent]:
    validation_error = validate_media_generation_options(
        prompt=prompt,
        media_type="image",
        model=model,
        thinking_level=thinking_level,
        background=background,
        operation_id=operation_id,
        filename=filename,
        image_path=image_path,
        require_image_path=True,
        check_workflow_options=False,
    )
    if validation_error is not None:
        return _reject_skill_media_option(*validation_error)

    try:
        safe_image_path, image_err = _validate_skill_image_input(image_path)
    except Exception as e:
        return await _execute_sync_skill_media_validation_failure(
            e, requested_model=model, media_type="image_edit", cleanup_source="skill_edit", error_label="Edit",
        )
    if image_err is not None:
        return image_err

    if background:
        try:
            from .services.background import submit_media

            submission = await submit_media(
                {
                    "prompt": prompt, "media_type": "image", "model": model, "thinking_level": thinking_level,
                    "image_path": safe_image_path, "output_dir": output_dir, "filename": filename,
                    "retain_chat": retain_chat,
                    "delete_after_seconds": delete_after_seconds, "edit": True,
                },
                operation="edit",
                operation_id=operation_id,
            )
            return domain_text(
                submission,
                "Media edit submitted." if submission.ok else "Media edit submission failed.",
                use_result_data=True,
            )
        except Exception as e:
            return await _execute_sync_skill_media_validation_failure(
                e, requested_model=model, media_type="image_edit", cleanup_source="skill_edit", error_label="Edit",
            )

    return await _execute_sync_skill_media(
        prompt=prompt,
        generation_prompt=f"Edit this image: {prompt}",
        requested_model=model,
        thinking_level=thinking_level,
        resolve_media_type="image",
        artifact_media_type="image_edit",
        save_media_type="image",
        format_media_type="image",
        safe_image_path=safe_image_path,
        input_artifact_path=safe_image_path or image_path,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        output_dir=output_dir,
        filename=filename,
        cleanup_source="skill_edit",
        error_label="Edit",
        interrupted_log="Could not persist interrupted compact edit cleanup",
        include_state_notice=False,
    )
