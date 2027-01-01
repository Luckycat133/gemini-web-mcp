"""Gemini functionality: conversation, understanding, research and creation."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from pydantic import Field

from .. import __version__
from ..adapters import (
    Context,
    MCPServer,
    TextContent,
    domain_error_boundary,
    domain_failure_text,
    domain_text,
    make_progress_callback,
    report_tool_progress,
)
from ..adapters.registration import selected_tools
from gemini_web_core.client_wrapper import get_gemini_client, init_startup_infrastructure, initialize_client, server_lifespan
from ..domain import DomainErrorCode, DomainResult
from ..services.background import submit_media
from ..services.media_generation import (
    ImageOutputFormat, ImageResolution, MusicDuration, MusicGenre, MusicVocals, VideoOutputFormat,
    music_option_arguments, music_options_error, video_options_error,
)
from ..services.operations import MAX_RESULT_WAIT_SECONDS
from ..verification import VERIFICATION_SERVER_NAME, verification_requested
from ..services.media_inputs import image_workflow_options_error
from ..services.media_storage import _valid_media_filename
from gemini_web_core.services.quota import format_quota_markdown
from gemini_web_core.infrastructure.account_identity import current_account_key
from ..services.account import account_failure, account_scope_error
from ..services.quota_evidence import fetch_initialized_quota_summary
from ..tools.annotations import MUTATES_REMOTE, READS_PRIVATE_REMOTE
from ..tools.task_generation import register_lean_task_tool, register_task_generation_tools
from ..tools.operations import register_lean_operation_tool, register_operation_tools
from ..tools.utils import validate_optional_image_path, validate_optional_video_path
from .assist import register_assist_tools, register_lean_assist_tools
from .catalogs import FUNCTION_FULL_TOOLS

logger = logging.getLogger(__name__)
_MediaWait = Annotated[int, Field(ge=0, le=MAX_RESULT_WAIT_SECONDS)] | None
_INSTRUCTIONS = """
Tools: `ask-gemini` (chat, multi-turn sessions, Notebooks, and `inputs` up to 16 images/files/URLs),
`generate-image` (1K/2K, 5 ratios, GIF, multi-ref & multi-turn edits),
`generate-video` (10s/15s, 16:9/9:16, video/GIF, up to 5 reference photos or video edit),
`generate-music` (duration/vocals/18 genres + photo-to-music), `run-research`, `run-task`,
`get-operation`, `check-quota`.
Models: `helium` (default), `neon`, `carbon`, `auto`; thinking_level: `low`/`medium` (default)/`high`.
On RATE_LIMITED, follow the reported cooldown and use `check-quota` to check account balance.
For unconfirmed limits, wait before one retry or try off-peak. Resume pending or unverified work with the original
`get-operation` handle or the original chat session's recovery path.
Account admin (history, notebooks, skills, cleanup): `gemini-web-cli`.
""".strip()


def _invalid_media(message: str) -> list[TextContent]:
    result: DomainResult[Any] = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, message)
    return domain_text(result, domain_failure_text(result), use_result_data=True)


async def _submit(
    *, prompt: str, media_type: str, model: str | None, thinking_level: str, image_path: str | None,
    output_dir: str | None, filename: str | None,
    retain_chat: bool, delete_after_seconds: int | None, operation_id: str | None,
    operation: str, edit: bool, duration_seconds: int | None = None, aspect_ratio: str | None = None,
    resolution: ImageResolution | None = None,
    output_format: str | None = None,
    image_paths: list[str] | None = None, video_path: str | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    wait_seconds: int | None = 0,
    music_duration: MusicDuration | None = None, music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
    ctx: Context | None = None,
    compact: bool = False,
) -> list[TextContent]:
    if not prompt.strip():
        return _invalid_media("prompt must not be blank.")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        return _invalid_media("model must not be blank when provided.")
    resolved_wait = 0 if wait_seconds is None else wait_seconds
    if type(resolved_wait) is not int or not 0 <= resolved_wait <= MAX_RESULT_WAIT_SECONDS:
        return _invalid_media(f"wait_seconds must be a whole number from 0 through {MAX_RESULT_WAIT_SECONDS}.")
    if not _valid_media_filename(filename):
        return _invalid_media("filename must be a single nonempty file name.")
    invalid = image_workflow_options_error(
        media_type=media_type, image_path=image_path, image_paths=image_paths,
        source_operation_id=source_operation_id, source_artifact_id=source_artifact_id,
    )
    if invalid:
        return _invalid_media(invalid)
    invalid = video_options_error(
        media_type=media_type, model=model, thinking_level=thinking_level,
        duration_seconds=duration_seconds, delete_after_seconds=delete_after_seconds,
        background=True, aspect_ratio=aspect_ratio, image_path=image_path,
        image_paths=image_paths, video_path=video_path,
        output_format=output_format, resolution=resolution,
    )
    if invalid:
        return _invalid_media(invalid)
    invalid = music_options_error(
        media_type=media_type, music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
    )
    if invalid:
        return _invalid_media(invalid)
    if edit and not (image_path or image_paths or source_operation_id):
        return _invalid_media("Editing requires an image_path, image_paths, or source_operation_id.")
    valid, safe_path, message = validate_optional_image_path(image_path)
    if not valid:
        return _invalid_media(message or "Invalid image path.")
    valid_vid, safe_video_path, vid_message = validate_optional_video_path(video_path)
    if not valid_vid:
        return _invalid_media(vid_message or "Invalid video path.")
    request_payload: dict[str, Any] = {
        "prompt": prompt, "media_type": media_type, "model": model, "thinking_level": thinking_level,
        "image_path": safe_path, "output_dir": output_dir, "filename": filename,
        "retain_chat": retain_chat,
        "delete_after_seconds": delete_after_seconds, "edit": edit, "duration_seconds": duration_seconds,
        "aspect_ratio": aspect_ratio,
        "image_paths": image_paths, "source_operation_id": source_operation_id, "source_artifact_id": source_artifact_id,
        **music_option_arguments(music_duration, music_vocals, music_genre),
    }
    if safe_video_path is not None:
        request_payload["video_path"] = safe_video_path
    if output_format is not None:
        request_payload["output_format"] = output_format
    if resolution is not None:
        request_payload["resolution"] = resolution
    result = await submit_media(request_payload, operation=operation, operation_id=operation_id)
    handle = result.data.operation_id if result.data else None
    if result.ok and handle and resolved_wait > 0:
        from ..tools.operations import _present, _service

        service = _service()
        store = getattr(service, "store", None)
        if store is not None and store.get(handle) is not None:
            progress_cb = make_progress_callback(ctx)
            waited = await (
                service.get_result(handle, wait_seconds=resolved_wait, on_progress=progress_cb)
                if progress_cb is not None
                else service.get_result(handle, wait_seconds=resolved_wait)
            )
            return _present(waited, include_text=False, compact=compact)
    if result.ok and result.data is not None and handle:
        text = (f"Operation {handle}: {result.data.state.value}."
                if compact else f"Media operation handle: {handle}")
    else:
        text = domain_failure_text(result)
        if compact and handle:
            text += f"\nOperation {handle}"
    return domain_text(result, text, use_result_data=True)


@domain_error_boundary("generate-image", logger)
async def generate_image(
    prompt: str,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: ImageOutputFormat | None = None,
    image_paths: list[str] | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: _MediaWait = 0,
    retain_chat: bool = False,
    ctx: Context | None = None,
) -> list[TextContent]:
    """Generate a new image (or GIF) or edit/transform existing images.

    Accepts optional `resolution` (`"1K"` or `"2K"` for static images) and
    `output_format` (`"image"` or `"gif"`; GIF disables resolution and only
    allows `"16:9"`/`"9:16"`). Pass local `image_paths` (edit sources or
    style/character references) or `source_operation_id` (+ optional
    `source_artifact_id`) to iterate on a prior generated image. Returns an
    operation handle immediately. Use `get-operation` to resume, or pass
    `wait_seconds` to observe progress in this call.
    """
    is_op_edit = source_operation_id is not None
    return await _submit(
        prompt=prompt, media_type="image", model="helium", thinking_level="standard",
        image_path=None, output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=None,
        operation_id=None,
        operation="gemini_edit_image" if is_op_edit else "gemini_generate_image",
        edit=is_op_edit, aspect_ratio=aspect_ratio, resolution=resolution, output_format=output_format,
        image_paths=image_paths,
        source_operation_id=source_operation_id, source_artifact_id=source_artifact_id,
        wait_seconds=wait_seconds, ctx=ctx, compact=True,
    )


@domain_error_boundary("generate-video", logger)
async def generate_video(
    prompt: str,
    duration_seconds: Literal[10, 15] | None = None,
    aspect_ratio: Literal["16:9", "9:16"] | None = None,
    output_format: VideoOutputFormat | None = None,
    image_path: str | None = None,
    image_paths: list[str] | None = None,
    video_path: str | None = None,
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: _MediaWait = 0,
    retain_chat: bool = False,
    ctx: Context | None = None,
) -> list[TextContent]:
    """Generate or edit a video via Gemini Omni (10s/15s, 16:9/9:16, video/gif).

    Supports single `image_path` or up to 5 reference photos via `image_paths`
    (10s only), or `video_path` to edit/remix an existing local video clip
    (disables duration/aspect/format overrides). Returns an operation handle
    immediately. Use `get-operation` to resume, or pass `wait_seconds` to
    observe progress in this call.
    """
    return await _submit(
        prompt=prompt, media_type="video", model="helium", thinking_level="standard",
        image_path=image_path, image_paths=image_paths, video_path=video_path,
        output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=None,
        operation_id=None, operation="gemini_generate_video", edit=False,
        duration_seconds=duration_seconds, aspect_ratio=aspect_ratio, output_format=output_format,
        wait_seconds=wait_seconds, ctx=ctx, compact=True,
    )


@domain_error_boundary("generate-music", logger)
async def generate_music(
    prompt: str,
    duration: MusicDuration | None = None,
    vocals: MusicVocals | None = None,
    genre: MusicGenre | None = None,
    image_path: str | None = None,
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: _MediaWait = 0,
    retain_chat: bool = False,
    ctx: Context | None = None,
) -> list[TextContent]:
    """Generate music or songs via Lyria 3.5 (short/standard, instrumental/vocals/auto, 18 genres).

    Accepts an optional `image_path` photo reference for photo-to-music scoring.
    Returns an operation handle immediately. Use `get-operation` to resume, or
    pass `wait_seconds` to observe progress in this call.
    """
    return await _submit(
        prompt=prompt, media_type="music", model="helium", thinking_level="standard",
        image_path=image_path, output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=None,
        operation_id=None, operation="gemini_generate_music", edit=False,
        music_duration=duration, music_vocals=vocals, music_genre=genre,
        wait_seconds=wait_seconds, ctx=ctx, compact=True,
    )


@domain_error_boundary("check-quota", logger)
async def check_quota(ctx: Context | None = None) -> list[TextContent]:
    """Check Gemini Web 5-hour and weekly quota limits, remaining credits, and reset times."""
    previous_owner = current_account_key()
    await report_tool_progress(ctx, 0.0, 1.0, "Fetching Gemini Web quota...")
    if previous_owner is not None and current_account_key() != previous_owner:
        return domain_text(account_failure(account_scope_error()), "Gemini account changed or is unavailable.")
    result = await fetch_initialized_quota_summary(get_gemini_client, initialize_client)
    observed_owner = current_account_key()
    await report_tool_progress(ctx, 1.0, 1.0, "Completed")
    if (previous_owner is not None and observed_owner != previous_owner) or current_account_key() != observed_owner:
        result = account_failure(account_scope_error())
    text = format_quota_markdown(result.data, compact=True) if result.ok and result.data is not None else domain_failure_text(result)
    if result.meta.verification_status == "quota_cached":
        text = "Quota is cached.\n" + text
    return domain_text(result, text, use_result_data=True)


@domain_error_boundary("gemini_generate_image", logger)
async def gemini_generate_image(
    prompt: str,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: ImageOutputFormat | None = None,
    image_paths: list[str] | None = None,
    model: str | None = None,
    thinking_level: str = "standard",
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: int | None = None,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    operation_id: str | None = None,
) -> list[TextContent]:
    """Generate an image via Gemini Web (Nano Banana 3).

    Accepts optional ordered reference image_paths, aspect_ratio (16:9, 9:16,
    1:1, 4:3, 3:4), resolution ("1K" or "2K" for static images), and
    output_format ("image" or "gif"). Defaults to 4 Helium and returns an
    operation handle. Set wait_seconds to observe that operation for this call.
    """
    return await _submit(
        prompt=prompt, media_type="image", model=model, thinking_level=thinking_level,
        image_path=None, output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
        operation_id=operation_id, operation="gemini_generate_image", edit=False,
        aspect_ratio=aspect_ratio, resolution=resolution, output_format=output_format, image_paths=image_paths,
        wait_seconds=wait_seconds,
    )


@domain_error_boundary("gemini_edit_image", logger)
async def gemini_edit_image(
    prompt: str,
    image_path: str | None = None,
    image_paths: list[str] | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    aspect_ratio: Literal["16:9", "9:16", "1:1", "4:3", "3:4"] | None = None,
    resolution: ImageResolution | None = None,
    output_format: ImageOutputFormat | None = None,
    model: str | None = None,
    thinking_level: str = "standard",
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: int | None = None,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    operation_id: str | None = None,
) -> list[TextContent]:
    """Edit a local or previously generated image via Gemini Web (Nano Banana 3).

    Requires image_path, ordered image_paths, or source_operation_id (+ optional
    source_artifact_id). Supports aspect_ratio (16:9, 9:16, 1:1, 4:3, 3:4),
    resolution ("1K" or "2K" for static images), and output_format ("image" or
    "gif"), and returns an operation handle. Set wait_seconds to observe that
    operation.
    """
    return await _submit(
        prompt=prompt, media_type="image", model=model, thinking_level=thinking_level,
        image_path=image_path, output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
        operation_id=operation_id, operation="gemini_edit_image", edit=True,
        aspect_ratio=aspect_ratio, resolution=resolution, output_format=output_format, image_paths=image_paths,
        source_operation_id=source_operation_id, source_artifact_id=source_artifact_id,
        wait_seconds=wait_seconds,
    )


@domain_error_boundary("gemini_generate_video", logger)
async def gemini_generate_video(
    prompt: str,
    duration_seconds: Literal[10, 15] | int | None = None,
    aspect_ratio: Literal["16:9", "9:16"] | None = None,
    output_format: VideoOutputFormat | None = None,
    image_path: str | None = None,
    image_paths: list[str] | None = None,
    video_path: str | None = None,
    model: str | None = None,
    thinking_level: str = "standard",
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: int | None = None,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    operation_id: str | None = None,
) -> list[TextContent]:
    """Generate or edit a video via Gemini Web's native Create video composer (Gemini Omni).

    Accepts duration_seconds 10 or 15 (10s only when reference photos are
    attached), aspect_ratio 16:9 or 9:16, output_format "video" or "gif",
    single image_path or up to 5 reference photos via image_paths, or
    video_path to edit/remix an uploaded local video. Defaults to 4 Helium
    and returns an operation handle. Set wait_seconds to observe that operation.
    """
    return await _submit(
        prompt=prompt, media_type="video", model=model, thinking_level=thinking_level,
        image_path=image_path, image_paths=image_paths, video_path=video_path,
        output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
        operation_id=operation_id, operation="gemini_generate_video", edit=False,
        duration_seconds=duration_seconds, aspect_ratio=aspect_ratio, output_format=output_format,
        wait_seconds=wait_seconds,
    )


@domain_error_boundary("gemini_generate_music", logger)
async def gemini_generate_music(
    prompt: str,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
    image_path: str | None = None,
    model: str | None = None,
    thinking_level: str = "standard",
    output_dir: str | None = None,
    filename: str | None = None,
    wait_seconds: int | None = None,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    operation_id: str | None = None,
) -> list[TextContent]:
    """Generate music or songs via Gemini Web's native Create music composer (Lyria 3.5).

    Supports music_duration (short, standard), music_vocals (instrumental, vocals,
    auto), music_genre (18 genres), and optional image_path photo-to-music scoring.
    Defaults to 4 Helium and returns an operation handle.
    """
    return await _submit(
        prompt=prompt, media_type="music", model=model, thinking_level=thinking_level,
        image_path=image_path, output_dir=output_dir, filename=filename,
        retain_chat=retain_chat, delete_after_seconds=delete_after_seconds,
        operation_id=operation_id, operation="gemini_generate_music", edit=False,
        music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
        wait_seconds=wait_seconds,
    )


def build_server(*, full: bool = False, verification_only: bool = False) -> MCPServer:
    if verification_only and full:
        raise ValueError("Offline verification uses the unified function catalog only.")
    server = MCPServer(name=VERIFICATION_SERVER_NAME if verification_only else "gemini-web-mcp",
                       version=__version__, lifespan=None if verification_only else server_lifespan,
                       instructions=_INSTRUCTIONS, strict_arguments=not full,
                       domain_failures_as_tool_errors=not full, verification_only=verification_only)
    if full:
        from ..tools.chat import register_chat_tools
        from ..tools.research import register_research_tools

        register_assist_tools(selected_tools(server, set(FUNCTION_FULL_TOOLS)), notebook_context=True)
        register_chat_tools(selected_tools(server, {
            "gemini_start_chat", "gemini_send_message", "gemini_list_sessions", "gemini_reset_session",
        }))
        register_operation_tools(server)
        register_task_generation_tools(server)
        register_research_tools(selected_tools(server, {
            "gemini_list_research_report_actions", "gemini_create_from_research_report",
        }))
        for full_handler in (
            gemini_generate_image, gemini_edit_image, gemini_generate_video, gemini_generate_music,
        ):
            server.tool(annotations=MUTATES_REMOTE)(full_handler)
    else:
        register_lean_assist_tools(server)
        register_lean_operation_tool(server)
        register_lean_task_tool(server)
        lean_handlers: tuple[tuple[str, Any], ...] = (
            ("generate-image", generate_image),
            ("generate-video", generate_video),
            ("generate-music", generate_music),
        )
        for tool_name, lean_handler in lean_handlers:
            server.tool(name=tool_name, annotations=MUTATES_REMOTE, structured_output=False)(lean_handler)
        server.tool(name="check-quota", annotations=READS_PRIVATE_REMOTE, structured_output=False)(check_quota)
    return server


mcp = build_server()


def main(*, full: bool = False) -> None:
    logging.basicConfig(level=logging.INFO)
    if verification_requested():
        if full:
            raise ValueError("Offline verification uses the unified function catalog only.")
        logger.info("Starting verification-only Gemini Web MCP (blank-input probe only)")
        build_server(verification_only=True).run()
        return
    logger.info("Starting gemini-web-mcp (v%s)", __version__)
    init_startup_infrastructure()
    (build_server(full=True) if full else mcp).run()


if __name__ == "__main__":
    main()
