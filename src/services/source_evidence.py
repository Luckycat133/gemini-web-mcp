"""Pure projection of structured source observations onto a selected visible answer.

The core still parses candidate attribution and supplies its exact span matcher.
This module only checks which of those observed spans survive the caller-visible
text slice. It never resolves, fetches or rewrites a source locator.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
import re
from urllib.parse import urlsplit
from typing import Any

from gemini_web_core.infrastructure.rpc_parsers import CandidateSourceEvidence, attribution_matches_answer
from ..domain import DomainWarning
from .reply_collection import ReplySnapshot, maybe_snapshot
from .web_urls import is_http_url

# Compact presentation may remove complete, standalone interactive suggestion
# lines, not a literal tag quoted in an example or embedded in a code block.
_FOLLOWUP_LINE = re.compile(r'(?:<FollowUp label="[^"\r\n]*" query="[^"\r\n]*"[ \t]*/>[ \t]*)+')
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"`+")
_RAW_CODE = re.compile(r"<(pre|code|script|style|textarea)(?:[\s>])", re.I)
_CONTAINER = re.compile(r"^ {0,3}(?:>|[-+*][ \t]|[0-9]{1,9}[.)][ \t])")
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_BRACKET_AUTHORITY = re.compile(r"\[[^\[\]]+\](?::[0-9]*)?")
# These raw characters/format controls cannot be trusted as a usable displayed
# URL. Percent-escaped bytes, valid Unicode IRIs and query syntax stay exact.
_BAD_LOCATOR = re.compile(r'[<>"{}`^|\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]')
_EVIDENCE_STRENGTH = {"retrieved_only": 0, "source_attribution": 1, "citation": 2}


class GroundingState(str, Enum):
    """Truthful grounding classification for one selected answer."""

    GROUNDED = "grounded"
    ANSWER_ONLY = "answer_only"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True)
class ObservedSource:
    """An exact source locator with its observed attribution/retrieval role."""

    url: str
    title: str | None = None
    role: str = "citation"


@dataclass(frozen=True)
class ResponseEvidence:
    answer: str
    grounding_state: GroundingState
    sources: tuple[ObservedSource, ...]
    observed_source_count: int
    observed_at: str | None
    observed_retrieved_only_count: int = 0


def _escaped_tick(line: str, start: int) -> bool:
    i = start
    while i > 0 and line[i - 1] == "\\":
        i -= 1
    return (start - i) % 2 == 1


def _suggestion_suffix_start(text: str) -> int | None:
    """Locate only an outside-code suffix of complete suggestion lines."""
    offset = 0
    start: int | None = None
    fence: tuple[str, int] | None = None
    inline_ticks = 0
    raw_code: str | None = None
    container = False
    while offset < len(text):
        line_end = text.find("\n", offset)
        line_end = len(text) if line_end < 0 else line_end + 1
        line = text[offset:line_end].rstrip("\r\n")
        match = _FENCE.match(line)
        if fence is not None:
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= fence[1] and not match.group(2).strip():
                fence = None
            start = None
        elif raw_code is not None:
            if raw_code in line.lower():
                raw_code = None
            start = None
        elif match:
            fence = (match.group(1)[0], len(match.group(1)))
            inline_ticks = 0
            start = None
        elif inline_ticks == 0 and not container and _FOLLOWUP_LINE.fullmatch(line):
            if start is None:
                start = offset
        elif line.strip():
            start = None
            if _CONTAINER.match(line):
                # A following unseparated line can be a lazy continuation of
                # a quote/list. Prefer retaining ambiguous literal content.
                container = True
            html = _RAW_CODE.search(line)
            comment = line.find("<!--")
            if comment >= 0 and "-->" not in line[comment + 4:]:
                raw_code = "-->"
            elif html is not None:
                closing = f"</{html.group(1).lower()}>"
                if closing not in line[html.end():].lower():
                    raw_code = closing
            for ticks in _TICKS.finditer(line):
                count = ticks.end() - ticks.start()
                if inline_ticks == count:
                    inline_ticks = 0
                elif inline_ticks == 0 and not _escaped_tick(line, ticks.start()):
                    inline_ticks = count
        else:
            container = False
        offset = line_end
    return start


@dataclass(frozen=True)
class _AnswerProjection:
    raw: str
    start: int
    end: int

    @property
    def visible(self) -> str:
        return self.raw[self.start:self.end]

    @cached_property
    def utf16(self) -> tuple[bytes, int, int] | None:
        try:
            return (self.raw.encode("utf-16-le"),
                    len(self.raw[:self.start].encode("utf-16-le")) // 2,
                    len(self.raw[:self.end].encode("utf-16-le")) // 2)
        except UnicodeError:
            return None


def _project_answer(text: str, strip_followups: bool) -> _AnswerProjection:
    start = len(text) - len(text.lstrip())
    end = len(text.rstrip())
    if strip_followups:
        suffix = _suggestion_suffix_start(text)
        if suffix is not None:
            end = min(end, len(text[:suffix].rstrip()))
    return _AnswerProjection(text, min(start, end), end)


def _safe_source_url(value: object) -> str | None:
    # Older citation DTOs pad URLs with ASCII spaces. Apply only that existing
    # compatibility rule to both source classes; do not trim controls.
    url = value.strip(" ") if isinstance(value, str) else ""
    if not is_http_url(url) or _BAD_PERCENT.search(url) or _BAD_LOCATOR.search(url):
        return None
    try:
        url.encode("utf-8", errors="strict")
        authority = urlsplit(url).netloc
        if ("[" in authority or "]" in authority) and not _BRACKET_AUTHORITY.fullmatch(authority):
            return None
    except (ValueError, UnicodeError):
        return None
    return url


def _observed_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    title = value.strip()
    try:
        title.encode("utf-8", errors="strict")
    except UnicodeError:
        return None
    return title or None


def _merge_source(sources: dict[str, ObservedSource], source: ObservedSource) -> None:
    current = sources.get(source.url)
    if current is None or _EVIDENCE_STRENGTH[source.role] > _EVIDENCE_STRENGTH[current.role]:
        sources[source.url] = source
    elif current.role == source.role and current.title is None and source.title is not None:
        # Fill missing metadata from an observation of the same strength;
        # never silently attach a weaker frame's title to a stronger citation.
        sources[source.url] = source


def _point_span(projection: _AnswerProjection, start: int, end: int, snippet: str) -> bool:
    return projection.start <= start < end <= projection.end and projection.raw[start:end] == snippet


def _utf16_span(projection: _AnswerProjection, start: int, end: int, snippet: bytes) -> bool:
    observed = projection.utf16
    if observed is None:
        return False
    encoded, retained_start, retained_end = observed
    return (retained_start <= start < end <= retained_end
            and encoded[start * 2:end * 2] == snippet)


def _attribution_supports(
    item: CandidateSourceEvidence, frame: _AnswerProjection, target: _AnswerProjection,
) -> bool:
    try:
        # Preserve the core's raw-frame and raw-target verification. The
        # local presentation must additionally prove the exact same coordinate
        # interpretation is retained in each visible slice, not mix the
        # decoder's code-point/UTF-16 alternatives across observations.
        if (not item.snippet.strip() or not attribution_matches_answer(item, frame.raw)
                or (target.raw != frame.raw and not attribution_matches_answer(item, target.raw))):
            return False
        snippet = item.snippet.encode("utf-16-le")
        for start, end in item.spans:
            if not ((_point_span(frame, start, end, item.snippet)
                     and _point_span(target, start, end, item.snippet))
                    or (_utf16_span(frame, start, end, snippet)
                        and _utf16_span(target, start, end, snippet))):
                return False
        return bool(item.spans)
    except (AttributeError, TypeError, ValueError, UnicodeError):
        return False


def _frame_sources(
    snapshot: ReplySnapshot, target: _AnswerProjection, *, strip_followups: bool,
) -> tuple[ObservedSource, ...]:
    frame = _project_answer(snapshot.text, strip_followups)
    prefix, answer = frame.visible, target.visible
    unchanged = bool(prefix and (answer == prefix or
        (answer.startswith(prefix) and len(answer) > len(prefix) and answer[len(prefix)].isspace())))
    citation_role = "citation" if unchanged else "retrieved_only"
    sources: dict[str, ObservedSource] = {}
    for citation in snapshot.citations:
        url = _safe_source_url(citation.url)
        if url is not None:
            _merge_source(sources, ObservedSource(url, _observed_title(citation.title), citation_role))
    for item in snapshot.retrieved_sources:
        url = _safe_source_url(item.url)
        if url is not None:
            role = "source_attribution" if _attribution_supports(item, frame, target) else "retrieved_only"
            _merge_source(sources, ObservedSource(url, _observed_title(item.title), role))
    return tuple(sources.values())


def observed_sources_from_response(
    response: Any, *, final_answer: str | None = None, strip_followups: bool = False,
) -> tuple[ObservedSource, ...]:
    """Collect selected-candidate sources with support in the visible answer."""
    snapshot = maybe_snapshot(response)
    if snapshot is None:
        return ()
    target = _project_answer(snapshot.text if final_answer is None else final_answer, strip_followups)
    return _frame_sources(snapshot, target, strip_followups=strip_followups)


def _collected_sources(
    responses: Sequence[Any], terminal: ReplySnapshot, target: _AnswerProjection, *, strip_followups: bool,
    final_response: Any,
) -> tuple[ObservedSource, ...]:
    anchor = terminal.identity.exact
    if anchor is None:
        return _frame_sources(terminal, target, strip_followups=strip_followups)
    sources: dict[str, ObservedSource] = {}
    # The terminal observation is added once. Do not repeat the same mutable
    # SDK reply as an earlier observation or relax the exact identity boundary.
    for frame in responses:
        if frame is final_response or frame is terminal:
            continue
        snapshot = maybe_snapshot(frame)
        if snapshot is None or snapshot.identity.exact != anchor:
            continue
        for source in _frame_sources(snapshot, target, strip_followups=strip_followups):
            _merge_source(sources, source)
    for source in _frame_sources(terminal, target, strip_followups=strip_followups):
        _merge_source(sources, source)
    return tuple(sources.values())


def observed_sources_from_frames(
    responses: Sequence[Any], final_response: Any, *, final_answer: str | None = None,
    strip_followups: bool = False,
) -> tuple[ObservedSource, ...]:
    """Preserve sources only from the exact selected conversation/turn/candidate."""
    terminal = maybe_snapshot(final_response)
    if terminal is None:
        return ()
    target = _project_answer(terminal.text if final_answer is None else final_answer, strip_followups)
    return _collected_sources(responses, terminal, target, strip_followups=strip_followups,
                              final_response=final_response)


def _classify_grounding(answer: str, sources: Sequence[ObservedSource]) -> GroundingState:
    if not answer.strip():
        return GroundingState.UNAVAILABLE
    if any(source.role in {"citation", "source_attribution"} for source in sources):
        return GroundingState.GROUNDED
    return GroundingState.ANSWER_ONLY


def response_evidence(
    responses: Sequence[Any], response: Any, *, stream_text: str = "",
    observed_at: str | None = None, strip_followups: bool = False, answer_override: str | None = None,
) -> ResponseEvidence:
    """Use one selected raw reply and its exact visible slice for all evidence."""
    snapshot = maybe_snapshot(response)
    if snapshot is None:
        return ResponseEvidence("", GroundingState.UNAVAILABLE, (), 0, observed_at)
    final_text = snapshot.text
    raw = answer_override if answer_override is not None else (final_text if final_text.strip() else stream_text)
    target = _project_answer(raw, strip_followups)
    sources = _collected_sources(responses, snapshot, target, strip_followups=strip_followups, final_response=response)
    return ResponseEvidence(target.visible, _classify_grounding(target.visible, sources), sources, len(sources),
                            observed_at, sum(source.role == "retrieved_only" for source in sources))


def source_warnings(sources: Sequence[ObservedSource]) -> tuple[DomainWarning, ...]:
    if any(source.role == "retrieved_only" for source in sources):
        return (DomainWarning(
            code="retrieved_sources_unverified",
            message="Retrieved sources were observed, but their support for the answer is unverified.",
        ),)
    return ()
