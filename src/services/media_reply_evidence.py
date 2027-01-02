"""Capture selected media reply evidence before mutable SDK objects are reused.

Core remains the wire and download implementation. This module only binds
observed routing/candidate metadata to the selected generated asset objects,
and independently snapshots the values used by generation and history recovery.
"""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field as dc_field, replace
import hashlib
from types import SimpleNamespace
from typing import Any

from gemini_webapi.types.image import Image
from gemini_webapi.types.video import Video
from gemini_web_core.infrastructure.account_identity import current_account_key

from .reply_collection import ReplyIdentity, field

_MAX_ID = 256
_ASSET_FIELDS = ("url", "mp3_url", "thumbnail", "mp3_thumbnail", "image_id", "cid", "rid", "rcid",
                 "title", "alt", "proxy", "observed_backend", "backend", "generator", "size_bytes", "size",
                 "width", "height", "duration_seconds", "duration")
_ROUTING_FIELDS = ("cid", "rid", "rcid")
_RESPONSE_FIELDS = ("_mcp_model_selection", "_mcp_native_media", "native_media_submitted",
                    "native_model_selector_verified", "native_error_code", "native_error_message",
                    "observed_backend", "backend", "generator", "queued", "operation_state", "status", "state")
_DIRECT_URL_FIELDS = ("image_url", "video_url", "audio_url")


class MediaReplyUnverified(RuntimeError):
    """No consistent selected media observation; preserve upstream recovery."""

    code = "UPSTREAM_CHANGED"


@dataclass(frozen=True)
class MediaAccount:
    client: Any = dc_field(repr=False)
    owner: str | None
    session_owner: str | None = dc_field(repr=False)

    @staticmethod
    def _session_owner(client: Any) -> str | None:
        # Observe only an already attached in-memory SDK session. This is
        # account evidence, never a source of credentials for a new download.
        jar = getattr(client, "cookies", None)
        if jar is None:
            return None  # Compatibility adapter with no exposed SDK jar.
        value = jar.get("__Secure-1PSID")
        if not isinstance(value, str) or not value:
            raise MediaReplyUnverified("The initialized media client has no account evidence.")
        return hashlib.sha256(value.encode()).hexdigest()

    @classmethod
    def observe(cls, client: Any) -> MediaAccount:
        owner = current_account_key()
        try:
            session_owner = cls._session_owner(client)
        except Exception:
            raise MediaReplyUnverified("The initialized media client could not be verified.") from None
        account = cls(client, owner, session_owner)
        account.check()
        return account

    def matches(self) -> bool:
        try:
            session_owner = self._session_owner(self.client)
            return (current_account_key() == self.owner
                    and (self.session_owner is None or session_owner == self.session_owner)
                    and (session_owner is None or session_owner == self.owner))
        except Exception:
            return False

    def check(self) -> None:
        if not self.matches():
            raise MediaReplyUnverified("The original media account changed.")


def _id(value: Any, prefix: str) -> str | None:
    if value is None or value == "":
        return None
    if (not isinstance(value, str) or not value.startswith(prefix) or not len(prefix) < len(value) <= _MAX_ID
            or any(not ch.isprintable() or ch.isspace() for ch in value)):
        raise MediaReplyUnverified("Invalid media reply identity.")
    return value


def _coherent(left: Any, right: Any, prefix: str) -> str | None:
    first, second = _id(left, prefix), _id(right, prefix)
    if first and second and first != second:
        raise MediaReplyUnverified("Conflicting media reply identities.")
    return first or second


def _routing(response: Any) -> tuple[ReplyIdentity, tuple[Any, ...]]:
    metadata = field(response, "metadata")
    if metadata is not None and not isinstance(metadata, (tuple, list)):
        raise MediaReplyUnverified("Invalid media reply metadata.")
    values = tuple(metadata or ())
    cid = _coherent(field(response, "cid"), values[0] if values else None, "c_")
    rid = _coherent(field(response, "rid"), values[1] if len(values) > 1 else None, "r_")
    return ReplyIdentity(cid, rid, None), values


def routing_identity(response: Any) -> ReplyIdentity:
    """A coherent chat can be checkpointed even before candidate evidence."""
    return _routing(response)[0]


def _selection(response: Any, *, wanted_rcid: str | None = None) -> tuple[ReplyIdentity, tuple[Any, ...], Any | None]:
    routing, metadata = _routing(response)
    metadata_rcid = _id(metadata[2] if len(metadata) > 2 else None, "rc_")
    raw_explicit = field(response, "rcid")
    candidates = field(response, "candidates")
    if candidates is None or isinstance(candidates, (tuple, list)) and not candidates and raw_explicit in (None, "") and metadata_rcid is None:
        rcid = _coherent(raw_explicit, metadata_rcid, "rc_")
        if wanted_rcid is not None and rcid != wanted_rcid:
            raise MediaReplyUnverified("The exact media candidate was not observed.")
        return replace(routing, rcid=rcid), metadata, None
    if not isinstance(candidates, (tuple, list)) or not candidates:
        raise MediaReplyUnverified("Invalid media candidate container.")
    raw_ids = tuple(field(candidate, "rcid") for candidate in candidates)
    chosen = field(response, "chosen", 0)
    if (routing.cid is None and routing.rid is None and metadata_rcid is None
            and type(chosen) is int and 0 <= chosen < len(raw_ids)
            and all(isinstance(value, str) and value and len(value) <= _MAX_ID
                    and not any(ch.isspace() or not ch.isprintable() for ch in value) for value in raw_ids)
            and len(set(raw_ids)) == len(raw_ids) and not raw_ids[chosen].startswith("rc_")):
        return routing, metadata, candidates[chosen]
    explicit_rcid = _id(raw_explicit, "rc_")
    ids = tuple(_id(value, "rc_") for value in raw_ids)
    if (None in ids or len(set(ids)) != len(ids) or type(chosen) is not int or not 0 <= chosen < len(ids)
            or explicit_rcid is not None and explicit_rcid != ids[chosen]
            or metadata_rcid is not None and metadata_rcid not in ids):
        raise MediaReplyUnverified("The selected media candidate is ambiguous.")
    # As in the native reply collector, SDK metadata may still name the
    # first candidate. Selection, not that unrelated candidate, is authoritative.
    index = chosen
    if wanted_rcid is not None:
        if wanted_rcid not in ids:
            raise MediaReplyUnverified("The exact media candidate was not observed.")
        index = ids.index(wanted_rcid)
    return replace(routing, rcid=ids[index]), metadata, candidates[index]


def media_identity(response: Any) -> ReplyIdentity:
    return _selection(response)[0]


def checkpoint_identity(response: Any) -> ReplyIdentity:
    try:
        return media_identity(response)
    except MediaReplyUnverified:
        # Never checkpoint a disputed response/candidate, but preserve an
        # independently coherent original conversation for guarded recovery.
        return replace(routing_identity(response), rid=None)


def _matches(asset_ids: tuple[str | None, ...], identity: ReplyIdentity) -> bool:
    return all(not observed or not expected or observed == expected
               for observed, expected in zip(asset_ids, (identity.cid, identity.rid, identity.rcid)))


def _asset_route(item: Any) -> tuple[str | None, str | None, str | None]:
    return _id(field(item, "cid"), "c_"), _id(field(item, "rid"), "r_"), _id(field(item, "rcid"), "rc_")


def _asset_values(item: Any) -> tuple[Any, ...]:
    return tuple(field(item, name) for name in _ASSET_FIELDS)


class _LegacyAsset:
    """A compatibility saver must not substitute its locators after capture."""

    def __init__(self, item: Any, values: tuple[Any, ...]):
        self._item, self._values = item, values
        self._mcp_asset_type = getattr(item, "_mcp_asset_type", type(item).__name__)

    def __getattr__(self, name: str) -> Any:
        if name in _ASSET_FIELDS:
            return self._values[_ASSET_FIELDS.index(name)]
        raise AttributeError(name)

    def _check(self) -> None:
        if _asset_values(self._item) != self._values:
            raise MediaReplyUnverified("The observed media asset changed.")

    async def save(self, **kwargs: Any) -> Any:
        self._check()
        result = await self._item.save(**kwargs)
        self._check()
        return result


@dataclass(frozen=True)
class MediaAssetEvidence:
    item: Any = dc_field(repr=False)
    asset_ids: tuple[str | None, ...]
    values: tuple[Any, ...] = dc_field(repr=False)
    key: tuple[Any, ...] = dc_field(repr=False)
    sdk_snapshot: bool
    transport_accounts: tuple[MediaAccount | None, ...] = dc_field(repr=False, compare=False)

    @classmethod
    def observe(cls, item: Any, identity: ReplyIdentity) -> MediaAssetEvidence:
        ids = _asset_route(item)
        if not _matches(ids, identity):
            raise MediaReplyUnverified("The media asset belongs to a different turn.")
        values = _asset_values(item)
        url, mp3_url = values[:2]
        key = (url, mp3_url, values[4]) if isinstance(url, str) and url or isinstance(mp3_url, str) and mp3_url else (id(item),)
        sdk = isinstance(item, (Image, Video))
        # Real SDK model fields are shallow-copied; the originating client
        # and its save implementation remain the actual transport.
        snapshot = item.model_copy() if sdk else item
        transports = tuple(MediaAccount.observe(ref) if ref is not None else None
                           for ref in (field(item, "client"), field(item, "client_ref"))) if sdk else ()
        return cls(snapshot, ids, values, tuple(key), sdk, transports)

    def value(self, name: str) -> Any:
        return self.values[_ASSET_FIELDS.index(name)]

    def check_transport(self, item: Any) -> None:
        if not self.sdk_snapshot:
            return
        for bound, actual in zip(self.transport_accounts, (field(item, "client"), field(item, "client_ref"))):
            if (bound is None and actual is not None
                    or bound is not None and (actual is not bound.client or not bound.matches())):
                raise MediaReplyUnverified("The observed media download transport changed.")

    def check_saved(self, item: Any) -> None:
        # GeneratedImage (including core's animated-image subtype) may resolve
        # a new full-size URL inside its own saver. That temporary value is not
        # a new public observation. No other captured evidence may change.
        self.check_transport(item)
        values = _asset_values(item)
        if self.sdk_snapshot and isinstance(item, Image):
            values = (self.values[0], *values[1:])
        if values != self.values:
            raise MediaReplyUnverified("The observed media asset changed while saving.")

    def materialize(self, identity: ReplyIdentity) -> Any:
        if not _matches(self.asset_ids, identity):
            raise MediaReplyUnverified("The media asset does not match the selected reply.")
        if _asset_values(self.item) != self.values:
            raise MediaReplyUnverified("The observed media asset changed.")
        if self.sdk_snapshot:
            self.check_transport(self.item)
            return self.item.model_copy()
        if not callable(field(self.item, "save")):
            return copy(self.item)
        return _LegacyAsset(self.item, self.values)


def _assets(items: Any, identity: ReplyIdentity) -> tuple[MediaAssetEvidence, ...]:
    if items is None:
        return ()
    if not isinstance(items, (tuple, list)):
        raise MediaReplyUnverified("Invalid selected media items.")
    return tuple(MediaAssetEvidence.observe(item, identity) for item in items)


def _unique(items: tuple[MediaAssetEvidence, ...]) -> tuple[MediaAssetEvidence, ...]:
    return tuple({item.key: item for item in items}.values())


@dataclass(frozen=True)
class MediaFrame:
    identity: ReplyIdentity
    metadata_length: int
    text: str
    images: tuple[MediaAssetEvidence, ...]
    videos: tuple[MediaAssetEvidence, ...]
    media: tuple[MediaAssetEvidence, ...]
    selected: bool
    flags: dict[str, Any]
    legacy_candidate_id: str | None = None

    @classmethod
    def observe(cls, response: Any, *, wanted_rcid: str | None = None) -> MediaFrame:
        identity, raw_metadata, candidate = _selection(response, wanted_rcid=wanted_rcid)
        owner = candidate if candidate is not None else response
        text = field(owner, "text")
        if text is None and candidate is not None and len(field(response, "candidates", ())) == 1:
            text = field(response, "text", "")
        text = text or ""
        if not isinstance(text, str):
            raise MediaReplyUnverified("Invalid media response text.")
        # A typed candidate owns its own generated items. Do not merge the
        # response-level union of web images or another candidate's assets.
        images = field(owner, "generated_images") if candidate is not None else field(owner, "images")
        videos = field(owner, "generated_videos") if candidate is not None else field(owner, "videos")
        media = field(owner, "generated_media") if candidate is not None else field(owner, "media")
        if candidate is not None and len(field(response, "candidates", ())) == 1:
            if images is None:
                images = field(response, "images")
            if videos is None:
                videos = field(response, "videos")
            if media is None:
                media = field(response, "media")
        flags = {name: field(response, name) for name in _RESPONSE_FIELDS if field(response, name) is not None}
        backend_names = ("observed_backend", "backend", "generator")
        if candidate is not None and any(field(candidate, name) is not None for name in backend_names):
            # Backend labels are display observations, not transport or
            # account evidence. Select all aliases from the same owner.
            for name in backend_names:
                flags.pop(name, None)
                if (label := field(candidate, name)) is not None:
                    flags[name] = label
        if candidate is None:
            flags.update({name: value for name in _DIRECT_URL_FIELDS
                          if isinstance(value := field(response, name), str)})
        flags["_mcp_media_owner"] = field(response, "_mcp_media_owner", current_account_key())
        # Preserve the already accepted display-only compatibility candidate
        # for another presentation snapshot. This is not a canonical RCID and
        # must never grant exact-turn or generated-asset authority.
        legacy_id = field(candidate, "rcid") if candidate is not None and identity.rcid is None else None
        return cls(identity, len(raw_metadata), text, _assets(images, identity), _assets(videos, identity),
                   _assets(media, identity), candidate is not None, flags, legacy_id)

    def merge_assets(self, earlier: MediaFrame) -> MediaFrame:
        if self.identity.exact is None or self.identity != earlier.identity:
            return self
        return replace(self, images=_unique((*earlier.images, *self.images)),
                       videos=_unique((*earlier.videos, *self.videos)), media=_unique((*earlier.media, *self.media)))

    def response(self) -> Any:
        identity = self.identity
        length = max(self.metadata_length, 2 if identity.rid else 1 if identity.cid else 0)
        metadata = [identity.cid or "", identity.rid or "", identity.rcid or ""][:length]
        images = [asset.materialize(identity) for asset in self.images]
        videos = [asset.materialize(identity) for asset in self.videos]
        media = [asset.materialize(identity) for asset in self.media]
        candidate = SimpleNamespace(rcid=identity.rcid or self.legacy_candidate_id or "", text=self.text,
                                    generated_images=images,
                                    generated_videos=videos, generated_media=media)
        return SimpleNamespace(metadata=metadata, cid=identity.cid or "", rid=identity.rid or "", rcid=identity.rcid or "",
                               text=self.text, images=images, videos=videos, media=media,
                               candidates=[candidate] if self.selected else None, chosen=0, **self.flags)


class MediaReplyCollector:
    """Merge exact same-candidate assets without retaining mutable output DTOs."""

    def __init__(self) -> None:
        self.frames: dict[tuple[str, str, str], MediaFrame] = {}
        self.last: MediaFrame | None = None
        self.cid: str | None = None

    def observe(self, frame: MediaFrame, *, terminal: bool = True) -> None:
        identity = frame.identity
        if identity.cid:
            if self.cid is not None and identity.cid != self.cid:
                raise MediaReplyUnverified("The media conversation changed.")
            self.cid = identity.cid
        exact = identity.exact
        if exact is None and identity.rcid:
            matches = [seen for seen in self.frames if seen[2] == identity.rcid
                       and identity.cid in (None, seen[0]) and identity.rid in (None, seen[1])]
            if len(matches) == 1:
                exact = matches[0]
                frame = replace(frame, identity=ReplyIdentity(*exact))
        if exact is not None:
            if previous := self.frames.get(exact):
                frame = frame.merge_assets(previous)
            self.frames[exact] = frame
        if terminal:
            self.last = frame

    def result(self) -> Any:
        if self.last is None:
            raise MediaReplyUnverified("Media generation returned no response.")
        frame = self.last
        if frame.identity.exact is None and (
            frame.selected and (frame.images or frame.videos or frame.media)
            or any(previous.images or previous.videos or previous.media for previous in self.frames.values())
        ):
            # An unidentified terminal heartbeat must not discard assets
            # already observed in another frame and make the thread disposable.
            raise MediaReplyUnverified("Selected media has no exact reply identity.")
        if frame.identity.cid is None and self.cid is not None and not (frame.images or frame.videos or frame.media):
            frame = replace(frame, identity=replace(frame.identity, cid=self.cid))
        return frame.response()


def exact_history_media_response(history: Any, cid: str, rid: str | None = None,
                                 rcid: str | None = None) -> Any | None:
    """Read one unique exact candidate without selecting a foreign history."""
    try:
        declared = _id(field(history, "cid"), "c_")
        if declared is not None and declared != cid:
            return None
        turns = field(history, "turns")
        if not isinstance(turns, (list, tuple)):
            return None
        matched = []
        for turn in turns:
            if field(turn, "role") != "model":
                continue
            response = field(turn, "model_output")
            if response is None:
                return None
            routing, _ = _routing(response)
            if routing.cid != cid:
                return None
            if rid is not None and routing.rid != rid:
                continue
            candidates = field(response, "candidates")
            if not isinstance(candidates, (list, tuple)) or (rcid is None and len(candidates) != 1):
                return None
            frame = MediaFrame.observe(response, wanted_rcid=rcid)
            if frame.identity.exact is None or frame.identity.cid != cid:
                return None
            matched.append(frame)
        return matched[0].response() if len(matched) == 1 else None
    except (MediaReplyUnverified, TypeError, ValueError, AttributeError, IndexError):
        return None
