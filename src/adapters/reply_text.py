"""Literal human-readable projection of one selected reply and its media metadata."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any, Literal

from ..domain import ArtifactResultData, ArtifactState, DomainResult, OperationState, is_valid_remote_chat_id
from .literal_text import literal_media_label
from ..services.reply_collection import ReplySnapshot, maybe_snapshot
from ..services.reply_media import MediaCard, MediaCategory, media_observations


ReplyStyle = Literal["primary", "compact", "file"]
_UNAVAILABLE = "Locator unavailable (metadata only)."
_OBSERVATION_HEADER = "Observed media (locators unverified):"
_OTHER_UNAVAILABLE = "Another observed locator is unavailable."


def _unavailable_text(card: MediaCard) -> str:
    return _OTHER_UNAVAILABLE if card.locators else _UNAVAILABLE


def displayable_chat_id(value: object) -> str | None:
    """A presentation label only; do not establish lifecycle authority here."""
    if (not is_valid_remote_chat_id(value)
            or any(ch.isspace() or not ch.isprintable() for ch in value)):
        return None
    return value


def observed_display_chat_id(response: Any) -> str | None:
    snapshot = maybe_snapshot(response)
    return displayable_chat_id(snapshot.cid) if snapshot is not None else None


def _primary_card(card: MediaCard, index: int) -> str:
    labels = {"image": "🖼️ 图片", "video": "🎬 视频", "music": "🎵 音乐", "audio": "🔊 音频"}
    family = " (Lyria)" if card.category == "music" else ""
    title = literal_media_label(card.item.title) or "Untitled"
    lines = [f"{labels[card.category]} {index}{family}: {title}"]
    lines.extend(f"{locator.label}: {locator.uri}" for locator in card.locators)
    if card.unavailable:
        lines.append(_unavailable_text(card))
    alt = literal_media_label(card.item.alt, description=True)
    if alt:
        lines.append(f"描述: {alt}")
    return "\n".join(lines)


def _compact_card(card: MediaCard, index: int) -> str:
    if card.category == "music":
        lines = [f"• [Music {index} {'MP3' if locator.label == 'MP3' else 'media URL'}]: {locator.uri}"
                 for locator in card.locators]
        label = f"Music {index}"
    else:
        label = "Audio" if card.category == "audio" else f"{card.category.capitalize()} {index}"
        lines = [f"• [{label}]: {locator.uri}" for locator in card.locators]
    if card.unavailable:
        title = literal_media_label(card.item.title)
        lines.append(f"• [{label}]: {_unavailable_text(card)}" + (f" {title}" if title else ""))
    return "\n".join(lines)


def _file_card(card: MediaCard, index: int) -> str:
    default = {"image": "Untitled image", "video": "Untitled video", "music": "Untitled media", "audio": "Untitled audio"}
    title = literal_media_label(card.item.title) or default[card.category]
    locators = [f"{locator.label}: {locator.uri}" if card.category == "music" else locator.uri
                for locator in card.locators]
    if card.unavailable:
        locators.append(_unavailable_text(card))
    alt = literal_media_label(card.item.alt, description=True)
    return f"{index}. {title}: {', '.join(locators)}" + (f" — {alt}" if alt else "")


def _media_text(cards: Sequence[MediaCard], style: ReplyStyle) -> str:
    if not cards:
        return ""
    counts: dict[MediaCategory, int] = defaultdict(int)
    if style == "file":
        headings = {"image": "📷 Images in response:", "video": "🎬 Videos in response:",
                    "music": "🎵 Media in response:", "audio": "🔊 Audio in response:"}
        groups: dict[MediaCategory, list[str]] = {}
        for card in cards:
            counts[card.category] += 1
            groups.setdefault(card.category, []).append(_file_card(card, counts[card.category]))
        return _OBSERVATION_HEADER + "\n\n" + "\n\n".join(
            "\n".join([headings[category], *rows]) for category, rows in groups.items())
    render = _compact_card if style == "compact" else _primary_card
    rows = []
    for card in cards:
        counts[card.category] += 1
        rows.append(render(card, counts[card.category]))
    return _OBSERVATION_HEADER + "\n" + ("\n" if style == "compact" else "\n\n").join(rows)


def render_reply_text(
    response: Any, *, style: ReplyStyle = "primary", text_override: str | None = None,
    image_items: Sequence[Any] | None = None, generated_only: bool = False,
    media_type: str | None = None, show_remote_chat_id: bool = True,
    chat_id_reader: Callable[[ReplySnapshot], str | None] = observed_display_chat_id,
) -> str:
    """Compatibility prose from one immutable reply snapshot and its media cards."""
    snapshot = maybe_snapshot(response)
    text = text_override if isinstance(text_override, str) else snapshot.text if snapshot is not None else ""
    parts = [text] if text else []
    if snapshot is None:
        # A conflicting/malformed selection cannot publish media or a chat
        # handle. An independently supplied collected answer may survive.
        parts.append("Reply presentation metadata unavailable.")
        return "\n\n".join(parts)
    cards = media_observations(snapshot, media_type=media_type, generated_only=generated_only,
                               image_items=image_items)
    block = _media_text(cards, style)
    if block:
        parts.append(block)
    cid = displayable_chat_id(chat_id_reader(snapshot)) if show_remote_chat_id else None
    if cid:
        parts.append(f"Remote chat ID: {cid}")
    return "\n\n".join(parts)



def media_result_note(
    result: DomainResult[ArtifactResultData], *, style: ReplyStyle, has_reply_text: bool = True,
) -> str:
    """Visible outcome and advice from exactly the already classified result."""
    data = result.data
    if data is None:
        return ""
    media_type = data.media_type or "media"
    if data.state is ArtifactState.FAILED:
        if style == "primary":
            return f"❌ {media_type} 产物未能保存或通过本地验证。请检查输出目录及原任务状态。"
        return "Artifact state: failed (requested media was not saved or verified). Inspect the original result."
    if data.state is ArtifactState.EMPTY:
        if style != "primary":
            note = "Artifact state: empty (no usable media URI was returned)."
            return note + (" Review cleanup status before retrying." if media_type == "video" else "")
        message = (
            f"⚠️ {media_type} 请求已完成，但没有返回可验证的媒体产物。"
            if has_reply_text else f"⚠️ {media_type} 请求已完成，但没有返回文本、图片、视频或音乐资源。"
        )
        next_step = (
            "尚未取得可验证的视频产物。"
            + ("请先检查清理状态；" if data.source_chat_id else "未取得上游聊天 ID；")
            + "确认任务状态后再决定是否重试。"
            if media_type == "video" else "请检查清理状态，再决定是否重试。"
        )
        return message + next_step
    if data.state is ArtifactState.QUEUED:
        if style == "primary":
            return f"⏳ {media_type} 请求已进入上游队列，尚未返回可验证产物。"
        return "Artifact state: queued (no completed media is available yet)."
    if result.meta.operation_state is OperationState.PARTIAL:
        for warning in result.warnings:
            if warning.code == "ARTIFACT_SAVE_PARTIAL":
                return "⚠️ Local artifact save was incomplete; " + (warning.suggested_action or warning.message)
    return ""
