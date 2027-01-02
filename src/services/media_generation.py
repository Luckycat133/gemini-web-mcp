"""Consume a media generation stream while protecting observed conversations."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import inspect
from typing import Any, Callable, Literal, TypedDict

from ..domain import CleanupObservation, CleanupState, DomainResult, DomainWarning
from .media_reply_evidence import (
    MediaAccount, MediaFrame, MediaReplyCollector, MediaReplyUnverified, checkpoint_identity, media_identity,
)
from .reply_collection import ReplyIdentity
from .artifacts import is_response_queued
from types import SimpleNamespace
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.model_policy import model_policy_scope

IN_PROGRESS_CLEANUP_SECONDS = 1800
ImageOutputFormat = Literal["image", "gif"]
ImageResolution = Literal["1K", "2K"]
VideoOutputFormat = Literal["video", "gif"]
MediaOutputFormat = Literal["image", "video", "gif"]
MusicDuration = Literal["short", "standard"]
MusicVocals = Literal["instrumental", "vocals", "auto"]
MusicGenre = Literal[
    "auto", "pop", "hip_hop", "rock", "kpop", "latin", "electronic", "rnb", "country",
    "afrobeats", "reggae", "jazz_blues", "classical", "folk", "lofi", "acoustic", "cinematic", "ambient",
]
MUSIC_GENRES: tuple[str, ...] = (
    "auto", "pop", "hip_hop", "rock", "kpop", "latin", "electronic", "rnb", "country",
    "afrobeats", "reggae", "jazz_blues", "classical", "folk", "lofi", "acoustic", "cinematic", "ambient",
)


class MusicOptionArguments(TypedDict, total=False):
    music_duration: MusicDuration
    music_vocals: MusicVocals
    music_genre: MusicGenre


def music_option_arguments(
    music_duration: MusicDuration | None, music_vocals: MusicVocals | None, music_genre: MusicGenre | None = None,
) -> MusicOptionArguments:
    options: MusicOptionArguments = {}
    if music_duration is not None:
        options["music_duration"] = music_duration
    if music_vocals is not None:
        options["music_vocals"] = music_vocals
    if music_genre is not None:
        options["music_genre"] = music_genre
    return options


_MEDIA_PROMPT_PREFIXES = {
    "image": "Generate an image. Prompt: ",
    "video": "Generate a video using Gemini's video generation capability. Prompt: ",
    "music": "Create music/audio using Gemini's music generation capability. Prompt: ",
}


def compose_media_prompt(media_type: str, prompt: str) -> str:
    prefix = _MEDIA_PROMPT_PREFIXES[media_type]
    stripped = prompt.strip()
    return stripped if stripped.startswith(prefix) else prefix + stripped


def video_options_error(
    *, media_type: str, model: str | None, thinking_level: str, duration_seconds: int | None,
    delete_after_seconds: int | None, background: bool = True, aspect_ratio: str | None = None,
    image_path: str | None = None, image_paths: list[str] | None = None, video_path: str | None = None,
    output_format: str | None = None, resolution: str | None = None,
) -> str | None:
    if media_type == "image":
        if video_path is not None:
            return "video_path is only supported for video generation."
        if duration_seconds is not None:
            return "duration_seconds is only supported for video generation."
        if aspect_ratio is not None and aspect_ratio not in ("16:9", "9:16", "1:1", "4:3", "3:4"):
            return "aspect_ratio for images must be one of '16:9', '9:16', '1:1', '4:3', or '3:4'."
        if resolution is not None and resolution not in ("1K", "2K"):
            return "resolution for images must be '1K' or '2K'."
        if output_format is not None and output_format not in ("image", "gif"):
            return "output_format for images must be 'image' or 'gif'."
        if output_format == "gif":
            if resolution is not None:
                return "resolution is not supported when output_format is 'gif'."
            if aspect_ratio is not None and aspect_ratio not in ("16:9", "9:16"):
                return "aspect_ratio for GIF images must be '16:9' or '9:16'."
        return None
    if resolution is not None:
        return "resolution is only supported for image generation."
    if media_type != "video":
        if video_path is not None:
            return "video_path is only supported for video generation."
        if duration_seconds is not None or aspect_ratio is not None:
            return "duration_seconds and aspect_ratio are only supported for video or image generation."
        if output_format is not None:
            return "output_format is only supported for image or video generation."
        return None
    if duration_seconds is not None and (type(duration_seconds) is not int or duration_seconds not in (10, 15)):
        return "Gemini Web duration_seconds must be 10 or 15."
    if (image_path is not None or bool(image_paths)) and duration_seconds == 15:
        return "Reference-image video generation only supports duration_seconds=10."
    if aspect_ratio is not None and aspect_ratio not in ("16:9", "9:16"):
        return "aspect_ratio for videos must be '16:9' or '9:16'."
    if output_format is not None and output_format not in ("video", "gif"):
        return "output_format for videos must be 'video' or 'gif'."
    if output_format == "gif" and duration_seconds is not None:
        return "duration_seconds is not supported when output_format is 'gif'."
    if video_path is not None and (image_path is not None or bool(image_paths)):
        return "Cannot combine video_path with image_path or image_paths."
    if video_path is not None and (duration_seconds is not None or aspect_ratio is not None or output_format is not None):
        return "duration_seconds, aspect_ratio, and output_format are disabled when editing an uploaded video."
    return None


def music_options_error(
    *, media_type: str, music_duration: MusicDuration | None = None, music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
) -> str | None:
    if media_type != "music" and (music_duration is not None or music_vocals is not None or music_genre is not None):
        return "music_duration, music_vocals and music_genre are only supported for music generation."
    if music_duration is not None and music_duration not in ("short", "standard"):
        return "music_duration must be 'short' or 'standard'."
    if music_vocals is not None and music_vocals not in ("instrumental", "vocals", "auto"):
        return "music_vocals must be 'instrumental', 'vocals' or 'auto'."
    if music_genre is not None and music_genre not in MUSIC_GENRES:
        return f"music_genre must be one of {', '.join(MUSIC_GENRES)}."
    return None


class VideoModeUnavailable(RuntimeError):
    code = "MODEL_UNAVAILABLE"


@dataclass
class MediaGenerationProgress:
    """Public-safe cleanup evidence retained even when the upstream stream fails."""
    last_chat_id: str | None = None
    registration_failures: dict[str, CleanupObservation] = field(default_factory=dict)
    account: MediaAccount | None = field(default=None, repr=False)
    response_identity: ReplyIdentity | None = field(default=None, repr=False)
    response_queued: bool = False
    response_native: bool = False

    def bind_response(self, response: Any) -> Any:
        self.check_account()
        self.response_identity = media_identity(response)
        self.response_queued = is_response_queued(response)
        self.response_native = bool(getattr(response, "_mcp_native_media", False))
        return response

    def response_matches(self, response: Any) -> bool:
        if self.response_identity is None:
            return True  # Compatibility callers without a generation receipt.
        try:
            return (media_identity(response) == self.response_identity
                    and is_response_queued(response) == self.response_queued
                    and bool(getattr(response, "_mcp_native_media", False)) == self.response_native)
        except MediaReplyUnverified:
            return False

    def check_response(self, response: Any) -> None:
        self.check_account()
        if not self.response_matches(response):
            raise MediaReplyUnverified("The original media reply changed while saving.")

    def interrupted_response(self, response: Any) -> Any:
        if self.response_matches(response):
            return response
        # A changed mutable one-shot DTO cannot add a new retention target.
        # Keep only the original opaque conversation; never finalize deletion.
        cid = self.last_chat_id
        return SimpleNamespace(cid=cid, metadata=[cid] if cid else [],
                               queued=self.response_queued, _mcp_native_media=self.response_native)

    def account_matches(self) -> bool:
        return self.account is None or self.account.matches()

    @property
    def public_chat_id(self) -> str | None:
        return self.last_chat_id if self.account_matches() else None

    def check_account(self) -> None:
        if self.account is not None:
            self.account.check()

    async def finalize(self, callback: Callable[..., Any], response: Any, **kwargs: Any) -> Any:
        self.check_response(response)
        # Current core accepts an explicit owner. Preserve older injected
        # callbacks' signatures; the surrounding account fence still applies.
        if self.account is not None and self.account.owner:
            try:
                parameters = dict(inspect.signature(callback).parameters)
            except (TypeError, ValueError):
                parameters = {}
            if "expected_account" in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                kwargs["expected_account"] = self.account.owner
        result = await callback(response, **kwargs)
        self.check_response(response)
        return result


def add_media_cleanup_evidence(
    result: DomainResult[Any], progress: MediaGenerationProgress, cleanup: CleanupObservation | None = None,
) -> DomainResult[Any]:
    from dataclasses import replace

    if not progress.account_matches():
        return result
    failures = dict(progress.registration_failures)
    if cleanup is not None and cleanup.upstream_chat_id and cleanup.state not in {
        CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE,
    }:
        failures.pop(cleanup.upstream_chat_id, None)
    if not failures:
        return result
    warning = DomainWarning(
        code="cleanup_registration_unverified",
        message="A media chat could not be registered for automatic cleanup.",
        suggested_action="Use the reported chat ID to inspect or clean it up.",
    )
    return replace(result, warnings=(*result.warnings, warning), meta=replace(
        result.meta, details={**result.meta.details, "cleanup_registration_failures": tuple(failures.values())},
    ))


async def generate_media_response(
    client: Any,
    *,
    arguments: dict[str, Any],
    schedule_cleanup: Callable[..., Any],
    retain_chat: bool,
    delete_after_seconds: int | None,
    source: str,
    media_type: str = "",
    duration_seconds: int | None = None,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    output_format: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
    progress: MediaGenerationProgress | None = None,
    checkpoint: Callable[[Any], None] | None = None,
) -> Any:
    """Keep the CID durable as soon as a stream yields it; do not restart work."""
    account = MediaAccount.observe(client)
    observed: set[str] = set()
    progress = progress or MediaGenerationProgress()
    progress.account = account
    collector = MediaReplyCollector()
    original_cid: str | None = None
    native_mode = False
    active = True

    def observe(response: Any) -> None:
        nonlocal original_cid
        identity = checkpoint_identity(response)
        cid = identity.cid
        if not active:
            if cid and checkpoint is not None and original_cid in (None, cid):
                # A late protected-worker receipt may still preserve the
                # opaque original CID; never register cleanup or assets.
                original_cid = cid
                checkpoint(SimpleNamespace(cid=cid, metadata=[cid],
                                           _mcp_native_media=getattr(response, "_mcp_native_media", False)))
            return
        if cid:
            if original_cid is not None and cid != original_cid:
                raise MediaReplyUnverified("The generated media conversation changed.")
            original_cid = cid
        # Checkpoint immutable routing rather than a mutable SDK reply.
        # The original CID is still safe for the existing protected operation
        # when account/worker ownership is lost, not for a new cleanup queue.
        routing = SimpleNamespace(
            cid=cid or "", rid=identity.rid or "", rcid=identity.rcid or "",
            metadata=[cid, identity.rid, identity.rcid] if identity.rcid else
                     [cid, identity.rid] if identity.rid else [cid] if cid else [],
            _mcp_native_media=getattr(response, "_mcp_native_media", False),
            _mcp_model_selection=getattr(response, "_mcp_model_selection", None),
        )
        if not account.matches():
            if cid and checkpoint is not None:
                checkpoint(SimpleNamespace(cid=cid, metadata=[cid], _mcp_native_media=routing._mcp_native_media))
            raise MediaReplyUnverified("The original media account changed.")
        if cid and checkpoint is not None:
            checkpoint(routing)
        if cid:
            progress.last_chat_id = cid
        if cid and cid not in observed:
            try:
                protected_inline = checkpoint is None
                registration = schedule_cleanup(
                    routing, retain_chat=retain_chat or protected_inline,
                    delete_after_seconds=(delete_after_seconds if retain_chat or protected_inline else
                                          max(IN_PROGRESS_CLEANUP_SECONDS, delete_after_seconds or 0)),
                    source=f"{source}:in_progress",
                )
                observation = getattr(registration, "cleanup_observation", registration)
                if (not isinstance(observation, CleanupObservation)
                        or observation.upstream_chat_id not in (None, cid)
                        or observation.state in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE}):
                    progress.registration_failures[cid] = (
                        observation if isinstance(observation, CleanupObservation) and observation.upstream_chat_id == cid
                        else CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=f"{source}:in_progress")
                    )
                else:
                    progress.registration_failures.pop(cid, None)
                    observed.add(cid)
            except Exception:
                progress.registration_failures[cid] = CleanupObservation(
                    state=CleanupState.FAILED, upstream_chat_id=cid, source=f"{source}:in_progress",
                )
        if not account.matches():
            raise MediaReplyUnverified("The original media account changed.")
        if not native_mode and getattr(response, "candidates", None):
            collector.observe(MediaFrame.observe(response), terminal=False)

    from .native_media_generation import NativeMediaGenerationError, generate_native_media_response, native_media_enabled

    arguments = {**arguments, "timeout": 0}
    transport = arguments.pop("web_media_transport", None)
    if (output_format is not None or resolution is not None) and video_options_error(
        media_type=media_type, model=arguments.get("model"), thinking_level=arguments.get("thinking_level", "standard"),
        duration_seconds=duration_seconds, delete_after_seconds=None, aspect_ratio=aspect_ratio,
        output_format=output_format, resolution=resolution,
    ):
        raise NativeMediaGenerationError("INVALID_ARGUMENT")
    if music_options_error(
        media_type=media_type, music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
    ):
        raise NativeMediaGenerationError("INVALID_ARGUMENT")
    if native_media_enabled(client, media_type, transport):
        native_mode = True
        native_kwargs: dict[str, Any] = {
            "arguments": arguments,
            "media_type": media_type,
            "observe": observe,
            "duration_seconds": duration_seconds,
            "aspect_ratio": aspect_ratio,
            **music_option_arguments(music_duration, music_vocals, music_genre),
        }
        if output_format is not None:
            native_kwargs["output_format"] = output_format
        try:
            return progress.bind_response(await generate_native_media_response(client, **native_kwargs))
        finally:
            active = False
    if music_duration is not None or music_vocals is not None or music_genre is not None:
        raise NativeMediaGenerationError("CAPABILITY_UNAVAILABLE")

    scope_factory = getattr(client, "video_generation_scope", None)
    if media_type == "video":
        if not callable(scope_factory):
            raise VideoModeUnavailable("Dedicated video model unavailable for this client.")
        scope_options: dict[str, Any] = {}
        for name, value in (
            ("duration_seconds", duration_seconds),
            ("aspect_ratio", aspect_ratio),
            ("output_format", output_format),
        ):
            if value is None:
                continue
            try:
                scope_parameters: dict[str, inspect.Parameter] = dict(inspect.signature(scope_factory).parameters)
            except (TypeError, ValueError):
                scope_parameters = {}
            if name not in scope_parameters and not any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in scope_parameters.values()
            ):
                raise VideoModeUnavailable(f"The video client does not support {name}.")
            scope_options[name] = value
        scope = scope_factory(**scope_options)
    elif media_type == "image" and callable(image_scope := getattr(type(client), "image_generation_scope", None)):
        try:
            image_params: dict[str, inspect.Parameter] = dict(inspect.signature(image_scope).parameters)
        except (TypeError, ValueError):
            image_params = {}
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in image_params.values())
        image_scope_options: dict[str, Any] = {}
        for name, value in (
            ("aspect_ratio", aspect_ratio),
            ("resolution", resolution),
            ("output_format", output_format),
        ):
            if value is not None and (name in image_params or has_var_kw):
                image_scope_options[name] = value
        scope = image_scope(client, **image_scope_options)
    elif media_type == "music" and callable(music_scope := getattr(type(client), "music_generation_scope", None)):
        scope = music_scope(client)
    else:
        scope = nullcontext()
    arguments = dict(arguments)
    chat = arguments.get("chat")
    factory = getattr(type(client), "create_cleanup_chat", None)
    if chat is None and callable(factory):
        chat = factory(client)
        arguments["chat"] = chat
    if callable(factory) or checkpoint is not None:
        # SDK 2.1.1's decorated _generate defaults to five retries, which can
        # duplicate a request after its CID has already been observed.
        arguments.setdefault("current_retry", 0)
    try:
        with scope, observe_cleanup_frames(observe), model_policy_scope("media"):
            stream_method = getattr(client, "generate_content_stream", None)
            if callable(stream_method):
                async for response in stream_method(**arguments):
                    observe(response)
                    collector.observe(MediaFrame.observe(response))
            else:
                fallback_arguments = arguments
                try:
                    parameters = inspect.signature(client.generate_content).parameters
                    if "timeout" not in parameters and not any(
                        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
                    ):
                        fallback_arguments = {key: value for key, value in arguments.items() if key != "timeout"}
                except (TypeError, ValueError):
                    pass
                response = await client.generate_content(**fallback_arguments)
                observe(response)
                frame = MediaFrame.observe(response)
                collector.observe(frame)
                # An older single-response adapter has no native candidate
                # provenance. Preserve its direct return/saver and cleanup
                # compatibility; no earlier media is promoted into it.
                if not frame.selected and frame.identity.rcid is None and checkpoint is None:
                    account.check()
                    try:
                        response._mcp_media_owner = account.owner
                    except (AttributeError, TypeError, ValueError):
                        return progress.bind_response(collector.result())
                    return progress.bind_response(response)
    except BaseException:
        # Preserve the original failure or cancellation even if the final
        # best-effort observation cannot be durably registered.
        if chat is not None:
            try:
                observe(chat)
            except BaseException:
                pass
        raise
    finally:
        active = False
    if not account.matches():
        raise MediaReplyUnverified("The original media account changed.")
    result = collector.result()
    account.check()
    return progress.bind_response(result)
