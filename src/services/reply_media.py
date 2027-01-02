"""Read-only media presentation evidence from an already selected reply.

This is not a download or generation interface. A locator is an unverified
observation, not proof of remote access, file contents or a completed job.
The same exact observations feed human text and remote artifact extraction.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from ..domain import ArtifactKind
from .reply_collection import ReplyMedia, ReplySnapshot
from .web_urls import observed_http_url


MediaCategory = Literal["image", "video", "music", "audio"]


@dataclass(frozen=True)
class MediaLocator:
    kind: ArtifactKind
    label: str
    uri: str


@dataclass(frozen=True)
class MediaCard:
    category: MediaCategory
    item: ReplyMedia
    locators: tuple[MediaLocator, ...]
    unavailable: bool


def media_observations(
    reply: ReplySnapshot, *, media_type: str | None = None, generated_only: bool = False,
    image_items: Sequence[Any] | None = None,
) -> tuple[MediaCard, ...]:
    """Project the selected frame, without reading any raw transport objects.

    Only the compatibility image-items override is caller-supplied. The
    upstream generated-image provenance is authoritative where it exists.
    Exact (kind, URI) observations are deduplicated in first-seen order;
    another role or another query-bearing URI is not an alias.
    """
    cards: list[MediaCard] = []
    seen: set[tuple[ArtifactKind, str]] = set()

    def append(category: MediaCategory, item: ReplyMedia) -> None:
        values: tuple[tuple[ArtifactKind, str, str | None], ...]
        if category == "music":
            values = ((ArtifactKind.AUDIO, "MP3", item.mp3_url),
                      (ArtifactKind.VIDEO, "URL", item.url))
        else:
            kind = {"image": ArtifactKind.IMAGE, "video": ArtifactKind.VIDEO,
                    "audio": ArtifactKind.AUDIO}[category]
            values = ((kind, "URL", item.url),)
        locators: list[MediaLocator] = []
        invalid = valid = False
        for kind, label, observed in values:
            if not observed:
                continue
            uri = observed_http_url(observed)
            if uri is None:
                invalid = True
                continue
            valid = True
            key = (kind, uri)
            if key in seen:
                continue
            seen.add(key)
            locators.append(MediaLocator(kind, label, uri))
        # Duplicate-only observations are not additional assets. Retain
        # meaningful metadata-only cards, explicitly without a usable URI.
        if not locators and (valid or not (invalid or item.title or item.alt)):
            return
        cards.append(MediaCard(category, item, tuple(locators), invalid or not valid))

    known_generated = ((generated_only or media_type in {"image", "image_edit"})
                       and reply.generated_images is not None)
    if media_type in {None, "image", "image_edit"}:
        if image_items is not None:
            images = tuple(ReplyMedia.observed(item) for item in image_items)
            if known_generated and reply.generated_images is not None:
                # A caller may omit observed images but cannot expand a
                # selected generated-only observation to unrelated images.
                allowed = set(reply.generated_images)
                images = tuple(item for item in images if item in allowed)
        elif known_generated and reply.generated_images is not None:
            images = reply.generated_images
        else:
            images = reply.images
        for item in images:
            append("image", item)
    if media_type in {None, "video"}:
        for item in reply.videos:
            append("video", item)
    if media_type in {None, "music"}:
        for item in reply.media:
            append("music", item)
    # Direct legacy DTO locators follow collection evidence so an alias
    # cannot displace the metadata attached to a selected item.
    if media_type in {None, "image", "image_edit"} and not known_generated:
        append("image", ReplyMedia(url=reply.image_url))
    if media_type in {None, "video"}:
        append("video", ReplyMedia(url=reply.video_url))
    if media_type in {None, "music"}:
        append("audio", ReplyMedia(url=reply.audio_url))
    return tuple(cards)


def backend_label(item: ReplySnapshot | ReplyMedia) -> str | None:
    """A bounded printable backend label is an observation, not model verification."""
    for value in (item.observed_backend, item.backend, item.generator):
        if (isinstance(value, str) and value.strip() and len(value) <= 512
                and all(ch.isprintable() for ch in value)):
            return value.strip()
    return None


def common_observed_backend(
    reply: ReplySnapshot, cards: Sequence[MediaCard], *, fallback: str | None = None,
) -> str | None:
    """Do not spread one asset's label over other, differently labelled assets."""
    labels = [backend_label(card.item) for card in cards]
    known = {label for label in labels if label is not None}
    explicit = backend_label(reply) or backend_label(ReplyMedia(backend=fallback))
    if len(known) > 1:
        return None
    if known:
        only = next(iter(known))
        if explicit == only or all(label == only for label in labels):
            return only
        return None
    return explicit
