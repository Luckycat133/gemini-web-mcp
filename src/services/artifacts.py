"""Artifact extraction, identity, verification, and result helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..domain import (
    Artifact,
    ArtifactKind,
    ArtifactState,
    ArtifactVerification,
    ArtifactVerificationStatus,
)
from .artifact_probes import (
    _guess_mime_type as _guess_mime_type,
    _normalized_local_path as _normalized_local_path,
    _positive_float as _positive_float,
    _positive_int as _positive_int,
    _probe_image_dimensions as _probe_image_dimensions,
    _probe_media_metadata as _probe_media_metadata,
    detect_av_mime_type as detect_av_mime_type,
    detect_image_mime_type as detect_image_mime_type,
    probe_playable_av_tracks as probe_playable_av_tracks,
)
from .artifact_results import (
    _state_rank as _state_rank,
    artifact_exception_result as artifact_exception_result,
    artifact_result as artifact_result,
    artifact_save_failure_result as artifact_save_failure_result,
    classify_artifact_state as classify_artifact_state,
    is_response_queued as is_response_queued,
)


def artifact_id(
    kind: ArtifactKind,
    *,
    uri: str | None = None,
    local_path: str | None = None,
    source_chat_id: str | None = None,
    title: str | None = None,
    ordinal: int = 0,
) -> str:
    """Build a deterministic public identity from the strongest known location."""
    if uri:
        identity = f"uri:{uri.strip()}"
    elif local_path:
        identity = f"file:{_normalized_local_path(local_path)}"
    else:
        identity = f"fallback:{source_chat_id or ''}:{title or ''}:{ordinal}"
    digest = hashlib.sha256(f"{kind.value}|{identity}".encode()).hexdigest()[:24]
    return f"artifact_{digest}"


def response_chat_id(response: Any) -> str | None:
    cid = getattr(response, "cid", None)
    if isinstance(cid, str) and cid.startswith("c_"):
        return cid
    metadata = getattr(response, "metadata", None)
    if isinstance(metadata, list) and metadata:
        cid = metadata[0]
        if isinstance(cid, str) and cid.startswith("c_"):
            return cid
    return None


def observed_backend_from_response(response: Any) -> str | None:
    for name in ("observed_backend", "backend", "generator"):
        value = getattr(response, name, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for collection_name in ("images", "videos", "media"):
        for item in getattr(response, collection_name, None) or ():
            for name in ("observed_backend", "backend", "generator"):
                value = getattr(item, name, None)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def reusable_artifact_uri(value: Any) -> str | None:
    """Browser object URLs expire with their page and cannot locate delivered artifacts."""
    uri = value.strip() if isinstance(value, str) else ""
    return uri if uri and urlparse(uri).scheme.lower() != "blob" else None


def artifact_from_remote(
    kind: ArtifactKind,
    uri: str,
    *,
    title: str | None = None,
    source_chat_id: str | None = None,
    requested_backend: str | None = None,
    request_model: str | None = None,
    effective_backend: str | None = None,
    observed_backend: str | None = None,
    size_bytes: int | None = None,
    width: int | None = None,
    height: int | None = None,
    duration_seconds: float | None = None,
    verification_method: str = "response_uri_observed",
) -> Artifact:
    reusable_uri = reusable_artifact_uri(uri)
    available = reusable_uri is not None
    return Artifact(
        id=artifact_id(kind, uri=reusable_uri, source_chat_id=source_chat_id, title=title),
        kind=kind,
        state=ArtifactState.REMOTE if available else ArtifactState.FAILED,
        title=title,
        uri=reusable_uri,
        mime_type=_guess_mime_type(uri),
        size_bytes=_positive_int(size_bytes),
        width=_positive_int(width),
        height=_positive_int(height),
        duration_seconds=_positive_float(duration_seconds),
        source_chat_id=source_chat_id,
        requested_backend=requested_backend,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        verification=ArtifactVerification(
            ArtifactVerificationStatus.UNVERIFIED if available else ArtifactVerificationStatus.FAILED,
            methods=(verification_method,) if available else ("browser_object_uri_unavailable",),
        ),
    )


def _unavailable_local_artifact(
    *,
    identity: str,
    kind: ArtifactKind,
    path: str,
    title: str | None,
    uri: str | None,
    source_chat_id: str | None,
    requested_backend: str | None,
    request_model: str | None,
    effective_backend: str | None,
    observed_backend: str | None,
    method: str,
) -> Artifact:
    return Artifact(
        id=identity,
        kind=kind,
        state=ArtifactState.FAILED,
        title=title,
        uri=uri,
        local_path=path,
        mime_type=_guess_mime_type(path),
        source_chat_id=source_chat_id,
        requested_backend=requested_backend,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        verification=ArtifactVerification(
            ArtifactVerificationStatus.FAILED,
            methods=(method,),
        ),
    )


def artifact_from_local_path(
    kind: ArtifactKind,
    path: str,
    *,
    title: str | None = None,
    uri: str | None = None,
    source_chat_id: str | None = None,
    requested_backend: str | None = None,
    request_model: str | None = None,
    effective_backend: str | None = None,
    observed_backend: str | None = None,
    duration_probe: Callable[[str], float | None] | None = None,
    dimensions_probe: Callable[[str], tuple[int, int] | None] | None = None,
) -> Artifact:
    uri = reusable_artifact_uri(uri)
    resolved_path = _normalized_local_path(path)
    identity = artifact_id(kind, uri=uri, local_path=resolved_path)
    file_path = Path(resolved_path)
    if not file_path.is_file():
        return _unavailable_local_artifact(
            identity=identity,
            kind=kind,
            path=resolved_path,
            title=title,
            uri=uri,
            source_chat_id=source_chat_id,
            requested_backend=requested_backend,
            request_model=request_model,
            effective_backend=effective_backend,
            observed_backend=observed_backend,
            method="file_missing",
        )

    try:
        size_bytes = file_path.stat().st_size
    except OSError:
        return _unavailable_local_artifact(
            identity=identity,
            kind=kind,
            path=resolved_path,
            title=title,
            uri=uri,
            source_chat_id=source_chat_id,
            requested_backend=requested_backend,
            request_model=request_model,
            effective_backend=effective_backend,
            observed_backend=observed_backend,
            method="file_unreadable",
        )

    methods = ["file_exists", "size_checked"]
    status = ArtifactVerificationStatus.VERIFIED
    state = ArtifactState.LOCAL
    if size_bytes <= 0:
        status = ArtifactVerificationStatus.FAILED
        state = ArtifactState.FAILED
        methods.append("size_empty")
    else:
        methods.append("size_nonzero")

    width, height, duration_seconds = _probe_media_metadata(
        kind,
        resolved_path,
        methods,
        duration_probe,
        dimensions_probe,
    )

    detected_image_mime = detect_image_mime_type(file_path) if kind in {
        ArtifactKind.IMAGE, ArtifactKind.AUDIO, ArtifactKind.VIDEO
    } else None
    if detected_image_mime:
        methods.append("image_mime_signature")
        if kind in {ArtifactKind.AUDIO, ArtifactKind.VIDEO}:
            state = ArtifactState.FAILED
            status = ArtifactVerificationStatus.FAILED
            methods.append("media_type_mismatch")

    return Artifact(
        id=identity,
        kind=kind,
        state=state,
        title=title,
        uri=uri,
        local_path=resolved_path,
        mime_type=detected_image_mime or _guess_mime_type(resolved_path),
        size_bytes=size_bytes,
        width=width,
        height=height,
        duration_seconds=duration_seconds,
        source_chat_id=source_chat_id,
        requested_backend=requested_backend,
        request_model=request_model,
        effective_backend=effective_backend,
        observed_backend=observed_backend,
        verification=ArtifactVerification(status, methods=tuple(methods)),
    )


def response_image_items(response: Any, *, generated_only: bool = False) -> list[Any]:
    """Select generated images when the upstream exposes candidate provenance.

    Older adapters and test doubles expose only ``images``; preserve that
    compatibility when candidate provenance is unavailable.
    """
    candidates = getattr(response, "candidates", None)
    if generated_only and candidates is not None:
        chosen = getattr(response, "chosen", 0)
        if not isinstance(chosen, int) or chosen < 0 or chosen >= len(candidates):
            return []
        candidate = candidates[chosen]
        if hasattr(candidate, "generated_images"):
            return list(candidate.generated_images or ())
    return list(getattr(response, "images", None) or ())


def extract_response_artifacts(
    response: Any,
    *,
    media_type: str | None = None,
    requested_backend: str | None = None,
    request_model: str | None = None,
    effective_backend: str | None = None,
    observed_backend: str | None = None,
) -> tuple[Artifact, ...]:
    source_chat_id = response_chat_id(response)
    observed_backend = observed_backend or observed_backend_from_response(response)
    artifacts: list[Artifact] = []

    image_items = response_image_items(response, generated_only=media_type in {"image", "image_edit"})
    for item in image_items if media_type in {None, "image", "image_edit"} else ():
        uri = reusable_artifact_uri(_string_attr(item, "url"))
        if uri:
            artifacts.append(
                _remote_from_item(
                    ArtifactKind.IMAGE,
                    item,
                    uri,
                    source_chat_id=source_chat_id,
                    requested_backend=requested_backend,
                    request_model=request_model,
                    effective_backend=effective_backend,
                    observed_backend=observed_backend,
                )
            )
    for item in (getattr(response, "videos", None) or ()) if media_type in {None, "video"} else ():
        uri = reusable_artifact_uri(_string_attr(item, "url"))
        if uri:
            artifacts.append(
                _remote_from_item(
                    ArtifactKind.VIDEO,
                    item,
                    uri,
                    source_chat_id=source_chat_id,
                    requested_backend=requested_backend,
                    request_model=request_model,
                    effective_backend=effective_backend,
                    observed_backend=observed_backend,
                )
            )
    for item in (getattr(response, "media", None) or ()) if media_type in {None, "music"} else ():
        for attribute in ("mp3_url", "url"):
            uri = reusable_artifact_uri(_string_attr(item, attribute))
            if uri:
                kind = ArtifactKind.AUDIO if attribute == "mp3_url" else ArtifactKind.VIDEO
                artifacts.append(
                    _remote_from_item(
                        kind,
                        item,
                        uri,
                        source_chat_id=source_chat_id,
                        requested_backend=requested_backend,
                        request_model=request_model,
                        effective_backend=effective_backend,
                        observed_backend=observed_backend,
                    )
                )
    for attribute, kind in (
        ("image_url", ArtifactKind.IMAGE),
        ("video_url", ArtifactKind.VIDEO),
        ("audio_url", ArtifactKind.AUDIO),
    ):
        allowed = {"image_url": {None, "image", "image_edit"}, "video_url": {None, "video"},
                   "audio_url": {None, "music"}}
        if media_type not in allowed[attribute]:
            continue
        uri = reusable_artifact_uri(_string_attr(response, attribute))
        if uri:
            artifacts.append(
                artifact_from_remote(
                    kind,
                    uri,
                    source_chat_id=source_chat_id,
                    requested_backend=requested_backend,
                    request_model=request_model,
                    effective_backend=effective_backend,
                    observed_backend=observed_backend,
                )
            )
    return merge_artifacts(artifacts)


def merge_artifacts(*groups: Iterable[Artifact]) -> tuple[Artifact, ...]:
    """Merge remote and local observations without changing stable identities."""
    merged: dict[str, Artifact] = {}
    order: list[str] = []
    for artifact in (item for group in groups for item in group):
        current = merged.get(artifact.id)
        if current is None:
            merged[artifact.id] = artifact
            order.append(artifact.id)
            continue
        prefer = artifact if _state_rank(artifact.state) >= _state_rank(current.state) else current
        other = current if prefer is artifact else artifact
        merged[artifact.id] = replace(
            prefer,
            title=prefer.title or other.title,
            uri=prefer.uri or other.uri,
            local_path=prefer.local_path or (other.local_path if other.state == ArtifactState.LOCAL else None),
            mime_type=prefer.mime_type or other.mime_type,
            size_bytes=prefer.size_bytes or other.size_bytes,
            width=prefer.width or other.width,
            height=prefer.height or other.height,
            duration_seconds=prefer.duration_seconds or other.duration_seconds,
            source_chat_id=prefer.source_chat_id or other.source_chat_id,
            requested_backend=prefer.requested_backend or other.requested_backend,
            request_model=prefer.request_model or other.request_model,
            effective_backend=prefer.effective_backend or other.effective_backend,
            observed_backend=prefer.observed_backend or other.observed_backend,
        )
    return tuple(merged[item_id] for item_id in order)


def _remote_from_item(
    kind: ArtifactKind,
    item: Any,
    uri: str,
    **evidence: Any,
) -> Artifact:
    return artifact_from_remote(
        kind,
        uri,
        title=_string_attr(item, "title") or None,
        size_bytes=getattr(item, "size_bytes", None) or getattr(item, "size", None),
        width=getattr(item, "width", None),
        height=getattr(item, "height", None),
        duration_seconds=getattr(item, "duration_seconds", None) or getattr(item, "duration", None),
        **evidence,
    )


def _string_attr(value: Any, name: str) -> str:
    candidate = getattr(value, name, "")
    return candidate.strip() if isinstance(candidate, str) else ""
