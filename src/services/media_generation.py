"""Consume a media generation stream while protecting observed conversations."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import inspect
import mimetypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Literal, TypedDict

from gemini_web_core.constants import LYRIA_4_MODEL, NANO_BANANA_3_MODEL, resolve_media_request
from gemini_web_core.services import gemini_api_models
from gemini_web_core.services.cleanup_scope import observe_cleanup_frames
from gemini_web_core.services.model_policy import model_policy_scope
from ..domain import CleanupObservation, CleanupState, DomainResult, DomainWarning
from .artifacts import detect_image_mime_type, response_chat_id

IN_PROGRESS_CLEANUP_SECONDS = 1800
ImageOutputFormat = Literal["image", "gif"]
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
    image_path: str | None = None, output_format: str | None = None,
) -> str | None:
    if media_type == "image":
        if duration_seconds is not None:
            return "duration_seconds is only supported for video generation."
        if aspect_ratio is not None and aspect_ratio not in ("16:9", "9:16", "1:1", "4:3", "3:4"):
            return "aspect_ratio for images must be one of '16:9', '9:16', '1:1', '4:3', or '3:4'."
        if output_format is not None and output_format not in ("image", "gif"):
            return "output_format for images must be 'image' or 'gif'."
        return None
    if media_type != "video":
        if duration_seconds is not None or aspect_ratio is not None:
            return "duration_seconds and aspect_ratio are only supported for video or image generation."
        if output_format is not None:
            return "output_format is only supported for image or video generation."
        return None
    if duration_seconds is not None and (type(duration_seconds) is not int or duration_seconds not in (10, 15)):
        return "Gemini Web duration_seconds must be 10 or 15."
    if image_path is not None and duration_seconds == 15:
        return "Reference-image video generation only supports duration_seconds=10."
    if aspect_ratio is not None and aspect_ratio not in ("16:9", "9:16"):
        return "aspect_ratio for videos must be '16:9' or '9:16'."
    if output_format is not None and output_format not in ("video", "gif"):
        return "output_format for videos must be 'video' or 'gif'."
    return None


class OfficialApiMediaError(RuntimeError):
    def __init__(self, message: str, *, code: str = "AUTH_REQUIRED"):
        super().__init__(message)
        self.code = code


def is_official_api_media_request(model: str | None, media_type: str) -> bool:
    """Return True only for explicit opt-in official Gemini API image/music models."""
    if not isinstance(model, str) or not model.strip() or media_type not in {"image", "music"}:
        return False
    settings = resolve_media_request(model, media_type)
    return (
        (media_type == "image" and settings["request_model"] == NANO_BANANA_3_MODEL)
        or (media_type == "music" and settings["request_model"] == LYRIA_4_MODEL)
    )


def official_api_media_error(
    model: str | None, media_type: str, *, api_key: str | None = None,
) -> str | None:
    """Require GEMINI_API_KEY before dispatching an explicit opt-in official API model."""
    if not is_official_api_media_request(model, media_type):
        return None
    try:
        gemini_api_models.gemini_api_key(api_key)
    except ValueError as exc:
        return str(exc)
    return None


class _OfficialApiBytesMedia:
    """Expose official Gemini API bytes to the existing media-storage verifier."""

    def __init__(self, data: bytes, mime_type: str, *, media_type: str, observed_backend: str):
        self._data = data
        self.mime_type = mime_type
        self._media_type = media_type
        self.observed_backend = observed_backend
        self.url = ""
        # Use a non-reusable blob: marker so extract_response_artifacts does not emit
        # a fake remote URI while _save_generated_media still invokes save(download_type="audio").
        self.mp3_url = "blob:inline-official-api" if media_type == "music" else ""
        self.title = None

    async def save(
        self, *, path: str, filename: str, download_type: str | None = None, **_: Any,
    ) -> dict[str, str] | str:
        destination = Path(path) / filename
        destination.write_bytes(self._data)
        resolved = str(destination.absolute())
        if self._media_type == "music":
            return {download_type or "audio": resolved}
        return resolved


def _load_reference_images(files: list[str] | None) -> list[tuple[bytes, str]]:
    loaded: list[tuple[bytes, str]] = []
    for raw_path in files or ():
        path = Path(raw_path)
        data = path.read_bytes()
        mime_type = detect_image_mime_type(path) or mimetypes.guess_type(str(path))[0] or "image/png"
        loaded.append((data, mime_type))
    return loaded


async def generate_official_api_media_response(
    *,
    prompt: str,
    media_type: str,
    model: str,
    aspect_ratio: str | None = None,
    files: list[str] | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    api_key: str | None = None,
) -> Any:
    """Dispatch opt-in Gemini API media (Nano Banana 3 / Lyria 4) via GEMINI_API_KEY."""
    settings = resolve_media_request(model, media_type)
    request_model = settings["request_model"]
    if media_type == "image" and request_model == NANO_BANANA_3_MODEL:
        try:
            key = gemini_api_models.gemini_api_key(api_key)
        except ValueError as exc:
            raise OfficialApiMediaError(str(exc), code="AUTH_REQUIRED") from None
        reference_images = _load_reference_images(files)
        payload = await gemini_api_models.call_gemini_image_api(
            prompt,
            model=request_model,
            aspect_ratio=aspect_ratio,
            reference_images=reference_images or None,
            api_key=key,
        )
        observed = str(payload.get("model") or request_model)
        images = [
            _OfficialApiBytesMedia(bytes(raw_bytes), mime_type, media_type="image", observed_backend=observed)
            for raw_bytes, mime_type in (payload.get("images") or ())
            if isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes
        ]
        return SimpleNamespace(
            metadata=[],
            candidates=None,
            chosen=0,
            rcid="",
            text=str(payload.get("text") or ""),
            images=images,
            videos=[],
            media=[],
            observed_backend=observed,
            _mcp_official_api=True,
        )
    if media_type == "music" and request_model == LYRIA_4_MODEL:
        try:
            key = gemini_api_models.gemini_api_key(api_key)
        except ValueError as exc:
            raise OfficialApiMediaError(str(exc), code="AUTH_REQUIRED") from None
        duration_seconds = 45 if music_duration == "short" else None
        instrumental = music_vocals == "instrumental"
        payload = await gemini_api_models.call_gemini_music_api(
            prompt,
            model=request_model,
            duration_seconds=duration_seconds,
            instrumental=instrumental,
            api_key=key,
        )
        observed = str(payload.get("model") or request_model)
        tracks = [
            _OfficialApiBytesMedia(bytes(raw_bytes), mime_type, media_type="music", observed_backend=observed)
            for raw_bytes, mime_type in (payload.get("audio") or ())
            if isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes
        ]
        return SimpleNamespace(
            metadata=[],
            candidates=None,
            chosen=0,
            rcid="",
            text="",
            images=[],
            videos=[],
            media=tracks,
            observed_backend=observed,
            _mcp_official_api=True,
        )
    raise OfficialApiMediaError(
        f"Unsupported official Gemini API media model {model!r} for {media_type!r}.",
        code="CAPABILITY_UNAVAILABLE",
    )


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


def add_media_cleanup_evidence(
    result: DomainResult[Any], progress: MediaGenerationProgress, cleanup: CleanupObservation | None = None,
) -> DomainResult[Any]:
    from dataclasses import replace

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


def _identity(response: Any) -> tuple[str, str, str] | None:
    metadata = getattr(response, "metadata", None)
    if not isinstance(metadata, (list, tuple)) or len(metadata) < 2:
        return None
    cid = response_chat_id(response)
    rid = metadata[1]
    try:
        rcid = getattr(response, "rcid", None)
    except (IndexError, AttributeError):
        rcid = None
    if not rcid and len(metadata) > 2:
        rcid = metadata[2]
    if not cid or not isinstance(rid, str) or not rid or not isinstance(rcid, str) or not rcid:
        return None
    return cid, rid, rcid


def _distinct(items: list[Any], key: Callable[[Any], Any]) -> list[Any]:
    seen: set[Any] = set()
    result = []
    for item in items:
        identity = key(item)
        if identity in seen:
            continue
        seen.add(identity)
        result.append(item)
    return result


def _selected_generated_images(response: Any) -> list[Any]:
    candidates = getattr(response, "candidates", None)
    chosen = getattr(response, "chosen", 0)
    if not isinstance(candidates, (list, tuple)) or not isinstance(chosen, int) or not 0 <= chosen < len(candidates):
        return []
    return list(getattr(candidates[chosen], "generated_images", None) or ())


def _selected_generated_videos(response: Any) -> list[Any]:
    candidates = getattr(response, "candidates", None)
    chosen = getattr(response, "chosen", 0)
    if not isinstance(candidates, (list, tuple)) or not isinstance(chosen, int) or not 0 <= chosen < len(candidates):
        return []
    return list(getattr(candidates[chosen], "generated_videos", None) or ())


class _CandidateView:
    def __init__(self, candidate: Any, generated_images: list[Any], generated_videos: list[Any]):
        self._candidate = candidate
        self.generated_images = generated_images
        self.generated_videos = generated_videos

    def __getattr__(self, name: str) -> Any:
        return getattr(self._candidate, name)


class _ResponseView:
    def __init__(self, final: Any, earlier: list[Any], fallback_metadata: Any):
        self._final = final
        self.metadata = getattr(final, "metadata", None) if response_chat_id(final) else fallback_metadata
        self.media = _distinct(
            [item for chunk in (*earlier, final) for item in (getattr(chunk, "media", None) or ())],
            lambda item: (getattr(item, "mp3_url", ""), getattr(item, "url", ""))
            if getattr(item, "mp3_url", "") or getattr(item, "url", "") else id(item),
        )
        self.images = list(getattr(final, "images", None) or ())
        self.videos = list(getattr(final, "videos", None) or ())
        self.candidates = getattr(final, "candidates", None)
        chosen = getattr(final, "chosen", 0)
        if isinstance(self.candidates, (list, tuple)) and isinstance(chosen, int) and 0 <= chosen < len(self.candidates):
            selected = self.candidates[chosen]
            if hasattr(selected, "generated_images") or hasattr(selected, "generated_videos"):
                generated = _distinct(
                    [item for chunk in (*earlier, final) for item in _selected_generated_images(chunk)],
                    lambda item: getattr(item, "url", None) or id(item),
                )
                self.images = _distinct([*self.images, *generated], lambda item: getattr(item, "url", None) or id(item))
                videos = _distinct(
                    [item for chunk in (*earlier, final) for item in _selected_generated_videos(chunk)],
                    lambda item: getattr(item, "url", None) or id(item),
                )
                self.videos = _distinct([*self.videos, *videos], lambda item: getattr(item, "url", None) or id(item))
                self.candidates = list(self.candidates)
                self.candidates[chosen] = _CandidateView(selected, generated, videos)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._final, name)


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
    output_format: str | None = None,
    music_duration: MusicDuration | None = None,
    music_vocals: MusicVocals | None = None,
    music_genre: MusicGenre | None = None,
    progress: MediaGenerationProgress | None = None,
    checkpoint: Callable[[Any], None] | None = None,
) -> Any:
    """Keep the CID durable as soon as a stream yields it; do not restart work."""
    observed: set[str] = set()
    seen_cids: set[str] = set()
    progress = progress or MediaGenerationProgress()
    responses: list[Any] = []
    last_identified: Any = None

    def observe(response: Any) -> None:
        nonlocal last_identified
        cid = response_chat_id(response)
        if cid and checkpoint is not None:
            checkpoint(response)
        if cid:
            last_identified = response
            progress.last_chat_id = cid
            seen_cids.add(cid)
        if cid and cid not in observed:
            try:
                protected_inline = checkpoint is None
                registration = schedule_cleanup(
                    response, retain_chat=retain_chat or protected_inline,
                    delete_after_seconds=(delete_after_seconds if retain_chat or protected_inline else
                                          max(IN_PROGRESS_CLEANUP_SECONDS, delete_after_seconds or 0)),
                    source=f"{source}:in_progress",
                )
                observation = getattr(registration, "cleanup_observation", registration)
                if not isinstance(observation, CleanupObservation) or observation.state in {
                    CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.NOT_APPLICABLE,
                }:
                    progress.registration_failures[cid] = (
                        observation if isinstance(observation, CleanupObservation) else CleanupObservation(
                            state=CleanupState.FAILED, upstream_chat_id=cid, source=f"{source}:in_progress",
                        )
                    )
                    return
            except Exception:
                progress.registration_failures[cid] = CleanupObservation(
                    state=CleanupState.FAILED, upstream_chat_id=cid, source=f"{source}:in_progress",
                )
                return
            progress.registration_failures.pop(cid, None)
            observed.add(cid)

    from .native_media_generation import NativeMediaGenerationError, generate_native_media_response, native_media_enabled

    arguments = {**arguments, "timeout": 0}
    transport = arguments.pop("web_media_transport", None)
    if output_format is not None and video_options_error(
        media_type=media_type, model=arguments.get("model"), thinking_level=arguments.get("thinking_level", "standard"),
        duration_seconds=None, delete_after_seconds=None, output_format=output_format,
    ):
        raise NativeMediaGenerationError("INVALID_ARGUMENT")
    if music_options_error(
        media_type=media_type, music_duration=music_duration, music_vocals=music_vocals, music_genre=music_genre,
    ):
        raise NativeMediaGenerationError("INVALID_ARGUMENT")
    if is_official_api_media_request(arguments.get("model"), media_type):
        return await generate_official_api_media_response(
            prompt=str(arguments.get("prompt") or ""),
            media_type=media_type,
            model=str(arguments.get("model")),
            aspect_ratio=aspect_ratio,
            files=arguments.get("files"),
            music_duration=music_duration,
            music_vocals=music_vocals,
        )
    if native_media_enabled(client, media_type, transport):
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
        return await generate_native_media_response(client, **native_kwargs)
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
        for name, value in (("aspect_ratio", aspect_ratio), ("output_format", output_format)):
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
                    responses.append(response)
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
                responses.append(response)
    except BaseException:
        # Preserve the original failure or cancellation even if the final
        # best-effort observation cannot be durably registered.
        if chat is not None:
            try:
                observe(chat)
            except BaseException:
                pass
        raise
    if not responses:
        raise RuntimeError("Media generation returned no response.")
    final = responses[-1]
    identity = _identity(final)
    matches = [response for response in responses[:-1] if identity is not None and _identity(response) == identity]
    metadata = getattr(last_identified, "metadata", None) if len(seen_cids) == 1 else None
    if not matches and (response_chat_id(final) or not metadata):
        return final
    return _ResponseView(final, matches, metadata)
