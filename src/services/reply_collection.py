"""Snapshot the selected SDK reply at the MCP observation boundary.

The registered tools return a collected result, not upstream incremental
delivery. Native SDK candidates and processSession chunks expose cumulative
text snapshots; only older duck-typed stream adapters need the shared core's
delta/cumulative inference. Keep transport objects for their original
lifecycle consumers, but never use mutable SDK instances to publish an answer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import math
from typing import Any

from gemini_web_core.infrastructure.rpc_parsers import CandidateSourceEvidence
from gemini_web_core.services.model_policy import ModelSelection
from gemini_web_core.services.streams import StreamTextAccumulator

from ..domain import StreamChunkSemantics, StreamCollectionMetadata, is_valid_remote_chat_id


class ReplyShapeChanged(RuntimeError):
    """The selected observation is not one coherent reply."""


def field(value: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(value, name, default)
    except (AttributeError, IndexError, TypeError, ValueError):
        # SDK properties can index a malformed selected candidate.
        return default


def sequence(value: Any) -> Sequence[Any]:
    return value if isinstance(value, (tuple, list)) else ()


def _identifier(value: Any) -> str | None:
    if value is None or (isinstance(value, str) and not value):
        return None
    if (not isinstance(value, str)
            or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ReplyShapeChanged("Invalid reply identity")
    return value


def _coherent_id(explicit: Any, metadata: Any) -> str | None:
    left, right = _identifier(explicit), _identifier(metadata)
    if left and right and left != right:
        raise ReplyShapeChanged("Conflicting reply identities")
    return left or right


def _selected_candidate(response: Any) -> tuple[Any, str] | None:
    try:
        raw = getattr(response, "candidates", None)
        chosen = getattr(response, "chosen", 0)
    except (IndexError, TypeError, ValueError):
        raise ReplyShapeChanged("Invalid selected candidate container") from None
    if raw is None:
        return None
    candidates = tuple(sequence(raw))
    if type(chosen) is not int or not 0 <= chosen < len(candidates):
        raise ReplyShapeChanged("Invalid selected candidate")
    selected = candidates[chosen]
    rcid = _identifier(field(selected, "rcid"))
    if rcid is None or sum(field(candidate, "rcid") == rcid for candidate in candidates) != 1:
        raise ReplyShapeChanged("Missing or ambiguous selected candidate")
    explicit = _identifier(field(response, "rcid"))
    if explicit is not None and explicit != rcid:
        raise ReplyShapeChanged("Conflicting selected candidate identities")
    return selected, rcid


def _routing_ids(value: Any, *, strict: bool = False) -> tuple[str | None, str | None, Any]:
    raw = field(value, "metadata")
    if strict and raw is not None and not isinstance(raw, (list, tuple)):
        raise ReplyShapeChanged("Invalid reply metadata")
    metadata = tuple(sequence(raw)[:3])
    cid = _coherent_id(field(value, "cid"), metadata[0] if metadata else None)
    rid = _coherent_id(field(value, "rid"), metadata[1] if len(metadata) > 1 else None)
    return cid, rid, metadata[2] if len(metadata) > 2 else None


@dataclass(frozen=True)
class ReplyIdentity:
    cid: str | None = None
    rid: str | None = None
    rcid: str | None = None

    @classmethod
    def observed(cls, value: Any) -> "ReplyIdentity":
        """Observe routing metadata, including identity-only SDK callbacks.

        A malformed selected candidate cannot authorize publication, but its
        separately coherent CID still identifies a conversation for cleanup.
        """
        if isinstance(value, ReplySnapshot):
            identity = value.identity
            return replace(identity, cid=value.cid)
        cid, rid, metadata_rcid = _routing_ids(value)
        # Opaque legacy source identities may match evidence, but only a
        # supported c_ identity is a remote-chat routing/cleanup authority.
        cid = cid if is_valid_remote_chat_id(cid) else None
        try:
            selected = _selected_candidate(value)
        except ReplyShapeChanged:
            rcid = None
        else:
            # SDK ModelOutput.metadata can still describe the first
            # candidate; its validated selection is the authoritative RCID.
            rcid = selected[1] if selected is not None else _coherent_id(field(value, "rcid"), metadata_rcid)
        return cls(cid, rid, rcid)

    def merge(self, observed: "ReplyIdentity") -> "ReplyIdentity":
        return ReplyIdentity(
            _coherent_id(self.cid, observed.cid),
            _coherent_id(self.rid, observed.rid),
            _coherent_id(self.rcid, observed.rcid),
        )

    @property
    def exact(self) -> tuple[str, str, str] | None:
        if self.cid and self.rid and self.rcid:
            return self.cid, self.rid, self.rcid
        return None


@dataclass(frozen=True)
class ReplyCitation:
    url: str | None
    title: str | None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> int | float | None:
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _citation_field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else field(value, name)


def _retrieved_sources(value: Any) -> tuple[CandidateSourceEvidence, ...]:
    records: list[CandidateSourceEvidence] = []
    for item in sequence(value):
        if not isinstance(item, CandidateSourceEvidence) or not isinstance(item.url, str):
            continue
        spans: tuple[tuple[int, int], ...] = ()
        if isinstance(item.spans, (list, tuple)) and all(
            isinstance(pair, (list, tuple)) and len(pair) == 2
            and all(type(offset) is int for offset in pair)
            and 0 <= pair[0] < pair[1]
            for pair in item.spans
        ):
            spans = tuple((pair[0], pair[1]) for pair in item.spans)
        # Invalid/missing span evidence remains retrieval only. The dependency
        # parser still owns how real attribution blocks are decoded.
        records.append(CandidateSourceEvidence(
            item.url, _text(item.title), _text(item.snippet) or "", spans,
        ))
    return tuple(records)


@dataclass(frozen=True)
class ReplyMedia:
    """Presentation evidence only; no SDK client, save method or credentials."""

    title: str | None = None
    url: str | None = None
    alt: str | None = None
    mp3_url: str | None = None
    observed_backend: str | None = None
    backend: str | None = None
    generator: str | None = None
    size_bytes: int | float | None = None
    size: int | float | None = None
    width: int | float | None = None
    height: int | float | None = None
    duration_seconds: int | float | None = None
    duration: int | float | None = None

    @classmethod
    def observed(cls, item: Any) -> "ReplyMedia":
        return cls(
            title=_text(field(item, "title")), url=_text(field(item, "url")),
            alt=_text(field(item, "alt")), mp3_url=_text(field(item, "mp3_url")),
            observed_backend=_text(field(item, "observed_backend")), backend=_text(field(item, "backend")),
            generator=_text(field(item, "generator")), size_bytes=_number(field(item, "size_bytes")),
            size=_number(field(item, "size")), width=_number(field(item, "width")),
            height=_number(field(item, "height")), duration_seconds=_number(field(item, "duration_seconds")),
            duration=_number(field(item, "duration")),
        )


def _media(value: Any) -> tuple[ReplyMedia, ...]:
    return tuple(
        item for raw in sequence(value)
        if (item := ReplyMedia.observed(raw)).url or item.mp3_url or item.title or item.alt
    )


@dataclass(frozen=True)
class ReplySnapshot:
    """Read-only selected reply values; never serialized as a raw SDK DTO."""

    identity: ReplyIdentity
    text: str
    text_delta: str
    is_cumulative: bool
    citations: tuple[ReplyCitation, ...] = ()
    retrieved_sources: tuple[CandidateSourceEvidence, ...] = ()
    images: tuple[ReplyMedia, ...] = ()
    videos: tuple[ReplyMedia, ...] = ()
    media: tuple[ReplyMedia, ...] = ()
    image_url: str | None = None
    video_url: str | None = None
    audio_url: str | None = None
    observed_backend: str | None = None
    backend: str | None = None
    generator: str | None = None
    queued: bool = False
    operation_state: str | None = None
    status: str | None = None
    state: str | None = None
    _mcp_model_selection: ModelSelection | None = None
    # None is the legacy adapter without generated-image provenance; an
    # explicit empty tuple is authoritative evidence of no generated images.
    generated_images: tuple[ReplyMedia, ...] | None = None

    @property
    def cid(self) -> str | None:
        cid = self.identity.cid
        return cid if is_valid_remote_chat_id(cid) else None

    @property
    def rid(self) -> str | None:
        return self.identity.rid

    @property
    def rcid(self) -> str | None:
        return self.identity.rcid


def _model_selection(response: Any) -> ModelSelection | None:
    selection = field(response, "_mcp_model_selection")
    if not isinstance(selection, ModelSelection):
        return None
    # The core owns routing evidence. Copy its typed immutable values; do not
    # preserve an arbitrary SDK object in the presentation receipt.
    if (not isinstance(selection.requested_model, str) or not isinstance(selection.effective_model, str)
            or (selection.fallback_reason is not None and not isinstance(selection.fallback_reason, str))
            or type(selection.thinking_selectable) is not bool
            or (selection.effective_thinking_level is not None and not isinstance(selection.effective_thinking_level, str))):
        return None
    return replace(selection)


def snapshot_reply(response: Any) -> ReplySnapshot:
    if isinstance(response, ReplySnapshot):
        return response
    if response is None:
        raise ReplyShapeChanged("Missing selected reply")
    selection = _selected_candidate(response)
    cid, rid, metadata_rcid = _routing_ids(response, strict=True)
    if selection is None:
        owner = response
        rcid = _coherent_id(field(response, "rcid"), metadata_rcid)
    else:
        owner, rcid = selection
    identity = ReplyIdentity(cid, rid, rcid)
    raw_text = field(owner, "text")
    if selection is not None and not isinstance(raw_text, str):
        raise ReplyShapeChanged("Invalid selected reply text")
    text = _text(raw_text) or ""
    delta = _text(field(owner, "text_delta")) or ""
    cumulative = selection is not None or field(response, "is_cumulative") is True
    if cumulative and not text and delta:
        raise ReplyShapeChanged("Cumulative reply has no corresponding text")
    citations = tuple(
        ReplyCitation(_text(_citation_field(item, "url")), _text(_citation_field(item, "title")))
        for item in sequence(field(owner, "citations"))
    )
    # Read selected candidate fields rather than trusting a duck-typed reply's
    # top-level text or artifacts to agree with its selected candidate.
    absent = object()
    web_images = field(owner, "web_images", absent) if selection is not None else absent
    raw_generated = field(owner, "generated_images", absent) if selection is not None else absent
    typed_image_provenance = web_images is not absent or raw_generated is not absent
    # An explicitly empty/malformed generated collection is not absence of
    # provenance, and a selected web image cannot become generated output.
    images = ((*sequence(web_images), *sequence(raw_generated)) if typed_image_provenance
              else field(owner, "images"))
    generated_images = _media(raw_generated) if typed_image_provenance else None
    videos = field(owner, "generated_videos", field(owner, "videos")) if selection is not None else field(owner, "videos")
    media = field(owner, "generated_media", field(owner, "media")) if selection is not None else field(owner, "media")
    backend_names = ("observed_backend", "backend", "generator")
    backend_owner = owner if any(field(owner, name) is not None for name in backend_names) else response
    return ReplySnapshot(
        identity=identity, text=text, text_delta=delta, is_cumulative=cumulative,
        citations=citations, retrieved_sources=(
            _retrieved_sources(field(owner, "_retrieved_sources")) if selection is not None else ()
        ),
        images=_media(images), videos=_media(videos), media=_media(media),
        image_url=_text(field(owner, "image_url")), video_url=_text(field(owner, "video_url")),
        audio_url=_text(field(owner, "audio_url")),
        observed_backend=_text(field(backend_owner, "observed_backend")),
        backend=_text(field(backend_owner, "backend")), generator=_text(field(backend_owner, "generator")),
        queued=field(response, "queued") is True, operation_state=_text(field(response, "operation_state")),
        status=_text(field(response, "status")), state=_text(field(response, "state")),
        _mcp_model_selection=_model_selection(response),
        generated_images=generated_images,
    )


def maybe_snapshot(response: Any) -> ReplySnapshot | None:
    try:
        return snapshot_reply(response)
    except ReplyShapeChanged:
        return None


class ReplyCallbackSnapshots:
    """Reconcile an SDK reply object observed before its metadata was updated.

    The core callback also receives mutable conversation state and identity-only
    records. Those are not full reply observations. For a one-shot/stream yield,
    retain only the latest SDK output; a collected session stream needs the
    callback corresponding to each returned object. Ambiguous reuse of the same
    mutable object within an already-collected session cannot reconstruct frames.
    """

    def __init__(self, *, retain_stream: bool = False):
        self._retain_stream = retain_stream
        self._items: dict[int, tuple[Any, ReplySnapshot]] = {}
        self._ambiguous: set[int] = set()

    def observe(self, value: Any) -> None:
        if field(value, "candidates") is None:
            return
        snapshot = maybe_snapshot(value)
        if snapshot is None:
            return
        if not self._retain_stream:
            self._items.clear()
        previous = self._items.get(id(value))
        if previous is not None and previous[1] != snapshot:
            self._ambiguous.add(id(value))
        self._items[id(value)] = (value, snapshot)

    def delivered(self, value: Any) -> ReplySnapshot:
        snapshot = snapshot_reply(value)
        earlier = self._items.get(id(value))
        if not self._retain_stream:
            self._items.clear()
        if earlier is None:
            return snapshot
        if id(value) in self._ambiguous:
            raise ReplyShapeChanged("The SDK reused a mutable reply observation")
        observed = earlier[1]
        identity = observed.identity.merge(snapshot.identity)
        # Core adds parsed retrieval records after the identity callback.
        # Enrichment is valid only for the same observed selected content.
        if observed.retrieved_sources and observed.retrieved_sources != snapshot.retrieved_sources:
            raise ReplyShapeChanged("The observed retrieval evidence changed")
        if replace(observed, identity=identity, retrieved_sources=snapshot.retrieved_sources) != replace(
            snapshot, identity=identity,
        ):
            raise ReplyShapeChanged("The observed selected reply changed")
        return replace(snapshot, identity=identity)


@dataclass(frozen=True)
class CollectedReply:
    terminal: ReplySnapshot
    frames: tuple[ReplySnapshot, ...]
    text: str
    stream: StreamCollectionMetadata | None = None
    selected_indices: tuple[int, ...] = ()


def collect_reply(frames: Sequence[ReplySnapshot], *, stream: bool) -> CollectedReply:
    if not frames:
        raise ReplyShapeChanged("Missing selected reply")
    terminal = frames[-1]
    if not stream:
        return CollectedReply(terminal, (), terminal.text)
    selected = terminal.rcid
    known = {frame.rcid for frame in frames if frame.rcid is not None}
    if selected is None and len(known) > 1:
        raise ReplyShapeChanged("The final candidate could not be established")
    selected = selected or next(iter(known), None)
    indices = tuple(index for index, frame in enumerate(frames)
                    if frame.rcid == selected or (frame.rcid is None and len(known) <= 1))
    matching = tuple(frames[index] for index in indices)
    # Partial old DTOs remain compatible when there is no contradictory
    # observed conversation/turn. Never combine explicit foreign identities.
    binding = ReplyIdentity()
    for frame in matching:
        binding = binding.merge(ReplyIdentity(frame.identity.cid, frame.rid))
    # The native DTO contract is full text, including upstream rewrites. The
    # core accumulator's append semantics remain appropriate for legacy delta
    # adapters, but not for a known cumulative replacement. Never mix them
    # when both carry content in the selected reply.
    if any(frame.is_cumulative for frame in matching):
        if any(not frame.is_cumulative and (frame.text.strip() or frame.text_delta) for frame in matching):
            raise ReplyShapeChanged("Mixed native cumulative and legacy stream content")
        answer = ""
        changes = 0
        for frame in matching:
            if frame.is_cumulative and frame.text.strip() and frame.text != answer:
                answer = frame.text
                changes += 1
        diagnostics = StreamCollectionMetadata(
            chunk_semantics=StreamChunkSemantics.CUMULATIVE if changes else StreamChunkSemantics.EMPTY,
            chunk_count=len(matching), emitted_piece_count=changes,
            duplicate_chunk_count=len(matching) - changes, text_length=len(answer),
        )
    else:
        collector = StreamTextAccumulator()
        for frame in matching:
            collector.consume(frame)
        answer, diagnostics = collector.text, collector.metadata
    return CollectedReply(terminal, matching, answer, diagnostics, indices)
