"""Deep Research, Lyria music, media failure, and source-attribution RPC parsers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..domain.conversations import is_valid_remote_chat_id
from .rpc_primitives import (
    RPCParseResult,
    _evaluate_workflow_candidate,
    _nested,
    _select_exact_turn_candidate,
    resolve_upstream_utils,
)


def _newest_model_turn(body: Any) -> tuple[list[Any], list[list[Any]]] | RPCParseResult | None:
    """Locate the newest turn with model candidates, validating body/turn/candidate list shapes."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    if resolve_upstream_utils() is None:
        return RPCParseResult("changed_shape", warnings=("research_parser_unavailable",))
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list) or not candidates:
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            if not isinstance(candidate, list):
                return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
        return turn, candidates
    return None


def parse_research_chat_progress(body: Any, **_: Any) -> RPCParseResult:
    """Recognize a live research document on the newest model turn only."""
    found = _newest_model_turn(body)
    if isinstance(found, RPCParseResult):
        return found
    if found is None:
        return RPCParseResult("empty", value=False)
    utils = resolve_upstream_utils()
    assert utils is not None
    _turn, candidates = found
    for candidate in candidates:
        document = utils.extract_deep_research_document(candidate)
        status = _nested(candidate, [8, 0])
        if status == 1 and document is not None and not str(document.get("content") or "").strip():
            return RPCParseResult("success", value=True)
    return RPCParseResult("empty", value=False)


def parse_research_chat_plan(body: Any, *, chat_id: str = "", **_: Any) -> RPCParseResult:
    """Read a completed plan from the selected candidate of the newest model turn."""
    if not isinstance(chat_id, str) or not chat_id.strip():
        return RPCParseResult("changed_shape", warnings=("chat_id_missing",))
    found = _newest_model_turn(body)
    if isinstance(found, RPCParseResult):
        return found
    if found is None:
        return RPCParseResult("empty", value=None)
    utils = resolve_upstream_utils()
    assert utils is not None
    turn, candidates = found
    candidate = candidates[0]
    rid, rcid = _nested(turn, [0, 1]), _nested(candidate, [0])
    if not isinstance(rid, str) or not rid.strip() or not isinstance(rcid, str) or not rcid.strip():
        return RPCParseResult("changed_shape", warnings=("model_turn_identity_missing",))
    if _nested(candidate, [8, 0]) != 2:
        return RPCParseResult("empty", value=None)
    text = _nested(candidate, [1, 0])
    plan = utils.extract_deep_research_plan(
        candidate, fallback_text=text if isinstance(text, str) else ""
    )
    if plan is None:
        from ..constants import is_research_refusal_reply

        document = utils.extract_deep_research_document(candidate)
        if is_research_refusal_reply(text) and document is None:
            return RPCParseResult("rejected", value={"metadata": [chat_id, rid, rcid]})
        return RPCParseResult("empty", value=None)
    return RPCParseResult("success", value={"plan": plan, "metadata": [chat_id, rid, rcid]})


def _extract_candidate_music_cards(candidate: Any, *, rid: str = "") -> list[dict[str, str]] | RPCParseResult:
    """Extract Lyria ``87`` cards from one candidate's rich content block."""
    if not isinstance(candidate, list):
        return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
    rcid = _nested(candidate, [0])
    card_group = _nested(candidate, [12, 0])
    if card_group is None:
        return []
    if not isinstance(card_group, dict):
        return RPCParseResult("changed_shape", raw_type=type(card_group).__name__)
    cards = card_group.get("87", [])
    if not isinstance(cards, list):
        return RPCParseResult("changed_shape", raw_type=type(cards).__name__)
    media: list[dict[str, str]] = []
    for card in cards:
        title = _nested(card, [1, 2])
        url = _nested(card, [1, 7, 1])
        if not isinstance(url, str) or not url.strip():
            continue
        media.append(
            {
                "title": title if isinstance(title, str) else "[Media]",
                "url": url.strip(),
                "rid": rid if isinstance(rid, str) else "",
                "rcid": rcid if isinstance(rcid, str) else "",
            }
        )
    return media


def parse_music_chat_turn_evidence(body: Any, *, rid: str, rcid: str) -> RPCParseResult:
    """Require one completed exact candidate before interpreting absent music cards."""
    if not rid or not rcid:
        return RPCParseResult("changed_shape")
    selected = _select_exact_turn_candidate(
        body,
        rid=rid,
        rcid=rcid,
        validate_all_turns=True,
        empty_on_missing_turn=False,
        empty_on_missing_rcid=False,
    )
    if isinstance(selected, RPCParseResult):
        return selected
    _turn, candidate = selected
    if _nested(candidate, [8, 0]) != 2:
        return RPCParseResult("changed_shape")
    rich = _nested(candidate, [12])
    if rich is not None and not isinstance(rich, list):
        return RPCParseResult("changed_shape")
    group = _nested(candidate, [12, 0])
    if group is None:
        return RPCParseResult("empty", value=[])
    if not isinstance(group, dict) or not isinstance(group.get("87", []), list):
        return RPCParseResult("changed_shape")
    if "73" in group:
        card = group["73"]
        if (isinstance(rich, list) and len(rich) == 1 and set(group) == {"8", "73"} and group["8"] == []
                and isinstance(card, list) and len(card) == 4 and card[0] is None
                and card[1] == "Generating your track" and card[2] is None
                and type(card[3]) is int and card[3] == 3):
            return RPCParseResult("rejected")
        return RPCParseResult("changed_shape")
    cards = group.get("87", [])
    if any(not isinstance(_nested(card, [1, 7, 1]), str) or not _nested(card, [1, 7, 1]).strip() for card in cards):
        return RPCParseResult("changed_shape")
    extracted = _extract_candidate_music_cards(candidate, rid=rid)
    if isinstance(extracted, RPCParseResult):
        return extracted
    return RPCParseResult("success" if extracted else "empty", value=extracted)


def parse_music_chat(body: Any, **_: Any) -> RPCParseResult:
    """Extract generated music cards from one read-back chat body."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    media: list[dict[str, str]] = []
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        rid = _nested(turn, [0, 1])
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list):
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            extracted = _extract_candidate_music_cards(candidate, rid=rid if isinstance(rid, str) else "")
            if isinstance(extracted, RPCParseResult):
                return extracted
            media.extend(extracted)
    return RPCParseResult("success" if media else "empty", value=media)


def _is_empty_rich_container(item: Any) -> bool:
    return item is None or isinstance(item, list) and all(_is_empty_rich_container(child) for child in item)


def _contains_media_locator(item: Any) -> bool:
    if isinstance(item, str):
        lower = item.lower()
        return any(prefix in lower for prefix in ("https://", "http://", "blob:", "data:"))
    if isinstance(item, (list, tuple)):
        return any(_contains_media_locator(child) for child in item)
    if isinstance(item, dict):
        return any(_contains_media_locator(child) for child in item.values())
    return False


def _parse_completed_media_turn(
    body: Any,
    *,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
    reject_code: int | None = None,
    music_error_card: bool = False,
) -> RPCParseResult:
    """Share exact completion/identity/URI guards without widening the empty-media proof."""
    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if not is_valid_remote_chat_id(chat_id) or not rid or not rcid or not isinstance(text, str) or not text.strip():
        return RPCParseResult("changed_shape")
    selected = _select_exact_turn_candidate(
        body,
        rid=rid,
        rcid=rcid,
        strict_turn_chat_id=chat_id,
        validate_all_turns=True,
        require_nonempty_candidate_rows=True,
        empty_on_missing_turn=True,
        empty_on_missing_rcid=True,
    )
    if isinstance(selected, RPCParseResult):
        return RPCParseResult(selected.status)
    _turn, candidate = selected
    if len(candidate) <= 12:
        return RPCParseResult("changed_shape")
    observed = _evaluate_workflow_candidate(candidate, chat_id=chat_id, rid=rid)
    value = observed.value
    if (not observed.ok or not isinstance(value, dict) or value.get("completed") is not True
            or value.get("text") != text or type(_nested(candidate, [8, 0])) is not int):
        return RPCParseResult("changed_shape")
    rich_verified = (
        parse_music_chat_turn_evidence(body, rid=rid, rcid=rcid).status == "rejected"
        if music_error_card
        else _is_empty_rich_container(candidate[12])
    )
    if not rich_verified or _contains_media_locator(candidate):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=value)


def parse_completed_empty_media_turn(
    body: Any, *, chat_id: str, rid: str, rcid: str, text: str, reject_code: int | None = None,
) -> RPCParseResult:
    """Prove one exact completed reply has only empty rich-content containers."""
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, reject_code=reject_code)


def parse_completed_music_failure_turn(
    body: Any, *, chat_id: str, rid: str, rcid: str, text: str, reject_code: int | None = None,
) -> RPCParseResult:
    """Prove the observed technical music failure card accompanies known NoTool text."""
    from ..constants import is_music_tool_unavailable_reply

    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if not is_music_tool_unavailable_reply(text):
        return RPCParseResult("changed_shape")
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, music_error_card=True)


@dataclass(frozen=True, slots=True)
class CandidateSourceEvidence:
    """Source record with transient text-span evidence, never serialized to callers."""

    url: str
    title: str | None
    snippet: str
    spans: tuple[tuple[int, int], ...]


def attribution_matches_answer(evidence: CandidateSourceEvidence, answer: str) -> bool:
    """Check every observed span against the answer in code points or UTF-16 units."""
    if not evidence.snippet or not evidence.spans or not isinstance(answer, str):
        return False
    encoded = answer.encode("utf-16-le")
    for start, end in evidence.spans:
        codepoint_match = 0 <= start <= end <= len(answer) and answer[start:end] == evidence.snippet
        utf16_match = False
        if 0 <= start <= end <= len(encoded) // 2:
            try:
                utf16_match = encoded[start * 2 : end * 2].decode("utf-16-le") == evidence.snippet
            except UnicodeDecodeError:
                pass
        if not (codepoint_match or utf16_match):
            return False
    return True


def parse_candidate_attribution_sources(candidate: Any) -> tuple[CandidateSourceEvidence, ...]:
    """Extract only source records linked to the observed candidate attribution block."""
    groups = _nested(candidate, [2, 1])
    if not isinstance(groups, list):
        return ()
    found: list[CandidateSourceEvidence] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 3:
            continue
        snippet, records = group[0], group[2]
        if not isinstance(snippet, list) or not snippet or not isinstance(snippet[0], str):
            continue
        if not snippet[0].strip() or not isinstance(records, list):
            continue
        raw_spans = snippet[3] if len(snippet) > 3 else None
        spans: tuple[tuple[int, int], ...] = ()
        if isinstance(raw_spans, list) and raw_spans and all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(isinstance(value, int) and not isinstance(value, bool) for value in pair)
            for pair in raw_spans
        ):
            spans = tuple((pair[0], pair[1]) for pair in raw_spans)
        for record in records:
            if not isinstance(record, list) or len(record) < 5:
                continue
            url, title, favicon, _, associations = record[:5]
            if not isinstance(url, str) or not isinstance(title, str):
                continue
            if not isinstance(favicon, str) or not isinstance(associations, list):
                continue
            if snippet not in associations:
                continue
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
                continue
            if parsed.path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".ico")):
                continue
            if "favicon" in parsed.path.lower() or url in seen:
                continue
            seen.add(url)
            found.append(CandidateSourceEvidence(url, title.strip() or None, snippet[0], spans))
    return tuple(found)
