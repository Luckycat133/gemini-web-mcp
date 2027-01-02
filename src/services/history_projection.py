"""Bounded history observation and result projection, without remote reads."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from gemini_web_core.services.history import get_attr, get_chat_id
from ..domain import DomainResult, DomainWarning


_TRUNCATION_MARKER = "\n...[truncated]"


@dataclass(frozen=True)
class TurnSearchReceipt:
    """One exact observed prefix, before a display truncation marker is added."""

    role: str
    prefix: str
    truncated: bool
    matched_in: tuple[str, ...]
    match_span: tuple[int, int] | None

    def matches(self, snippet: Mapping[str, Any]) -> bool:
        return snippet.get("role") == self.role and snippet.get("text") == self.prefix

    def snippet(self, index: int) -> dict[str, Any]:
        result: dict[str, Any] = {
            "turn_index": index, "role": self.role,
            "text": self.prefix + (_TRUNCATION_MARKER if self.truncated else ""),
            "matched_in": list(self.matched_in),
        }
        if self.truncated:
            result["text_truncated"] = True
        if self.match_span is not None:
            result["match_span"] = list(self.match_span)
        return result


def _match_span(text: str, needle: str) -> tuple[int, int] | None:
    """Map the existing case-insensitive match back to original codepoints.

    Unicode lowercase may expand a codepoint (for example capital dotted I).
    Slicing at lowercase string offsets would misidentify the actual text.
    """
    lowered = text.lower()
    start = lowered.find(needle)
    if start < 0:
        return None
    offsets = [0]
    for character in text:
        offsets.append(offsets[-1] + len(character.lower()))
    if offsets[-1] != len(lowered):
        return None
    return bisect_right(offsets, start) - 1, bisect_left(offsets, start + len(needle))


def bounded_turn_prefix(text: str, max_chars: int) -> str:
    """Use the dependency's exact display-prefix trimming without its marker."""
    return text[:max_chars].rstrip() if len(text) > max_chars else text


def observe_search_turn(role: str, text: str, needle: str, max_chars: int) -> TurnSearchReceipt:
    """Keep core's search window/case semantics, not its display decoration."""
    truncated = len(text) > max_chars
    prefix = bounded_turn_prefix(text, max_chars)
    matched_in = tuple(field for field, value in (("role", role), ("text", prefix)) if needle and needle in value.lower())
    return TurnSearchReceipt(role, prefix, truncated, matched_in,
                             _match_span(prefix, needle) if "text" in matched_in else None)


def observed_catalog_titles(chats: Sequence[object]) -> dict[str, bool]:
    """Distinguish a genuine title from core's legacy 'Untitled' placeholder."""
    return {get_chat_id(chat): bool(get_attr(chat, "title", "")) for chat in chats}


def project_catalog_items(
    result: DomainResult[dict[str, Any]], chats: Sequence[object], *,
    search: bool = False, receipts: Mapping[str, Mapping[int, TurnSearchReceipt]] | None = None,
) -> DomainResult[dict[str, Any]]:
    if not result.ok or result.data is None:
        return result
    titles = observed_catalog_titles(chats)
    payload = dict(result.data)
    items_key = "matches" if search else "items"
    projected: list[dict[str, Any]] = []
    unverified = 0
    for original in payload[items_key]:
        item = dict(original)
        identity = item["id"]
        if titles.get(identity) is False:
            item["title_observed"] = False
        if search:
            fields = list(item["matched_fields"])
            # Core's ID and title comparison are unchanged, except that a
            # locally invented display fallback cannot match source metadata.
            if item.get("title_observed") is False:
                fields = [field for field in fields if field != "title"]
            snippets: list[dict[str, Any]] = []
            for snippet in item.get("snippets", []):
                if snippet.get("error"):
                    snippets.append(dict(snippet))
                    continue
                index = snippet.get("turn_index")
                receipt = (receipts or {}).get(identity, {}).get(index) if type(index) is int else None
                if receipt is None or not receipt.matched_in or not receipt.matches(snippet):
                    unverified += 1
                    continue
                snippets.append(receipt.snippet(index))
            if "turn" in fields and not any("matched_in" in snippet for snippet in snippets):
                fields = [field for field in fields if field != "turn"]
                if not item.get("snippets"):
                    unverified += 1
            if not fields:
                continue
            item["matched_fields"] = fields
            if snippets:
                item["snippets"] = snippets
            else:
                item.pop("snippets", None)
        projected.append(item)
    payload[items_key] = projected
    if search:
        payload["match_count"] = len(projected)
    if unverified:
        diagnostic = dict(payload.get("diagnostic") or {})
        diagnostic["snippet_projection_unverified_count"] = unverified
        payload["diagnostic"] = diagnostic
        return replace(result, data=payload, warnings=(*result.warnings, DomainWarning(
            "turn_snippet_unverified", "Some search snippets could not be bound to the observed text prefix.",
        )), meta=replace(result.meta, verification_status="partial_turn_scan"))
    return replace(result, data=payload)


def project_turn_read(
    result: DomainResult[dict[str, Any]], coverage: dict[str, Any], max_chars: int,
) -> DomainResult[dict[str, Any]]:
    """Attach explicit bounded read evidence without changing returned turns."""
    if not result.ok or result.data is None:
        return result
    found = result.meta.details.get("found") is True
    evidence = {**coverage, "found": found, "scope": "bounded_chat_read",
                "max_chars_per_turn": max_chars}
    if not found:
        evidence["complete"] = False
    details = {**result.meta.details, "turn_read": evidence}
    warnings = list(result.warnings)
    status = result.meta.verification_status
    payload = dict(result.data)
    if not evidence["complete"]:
        # Keep the ordinary successful result schema intact, and expose the
        # important exception in JSON as well as typed metadata and prose.
        payload["turn_read"] = dict(evidence)
        if not found:
            status = "not_observed"
        else:
            status = "partial_turn_read"
        if evidence["unverified_count"]:
            warnings.append(DomainWarning("turn_read_unverified", "The requested chat content was not observed."))
        if evidence["truncated_turn_count"]:
            warnings.append(DomainWarning("turn_read_truncated", "Some returned turn text was truncated."))
        if evidence["turn_limits_reached_count"]:
            warnings.append(DomainWarning("turn_read_limit_reached", "The bounded turn limit was reached; further turns are not established."))
    return replace(result, data=payload, warnings=tuple(warnings),
                   meta=replace(result.meta, verification_status=status, details=details))


def project_export_metadata(
    result: DomainResult[dict[str, Any]], title_observed: bool | None,
) -> DomainResult[dict[str, Any]]:
    """Separate optional metadata evidence from the successfully read body."""
    if not result.ok or result.data is None or result.meta.details.get("found") is not True:
        return result
    original = result.data.get("metadata")
    if not isinstance(original, dict):
        # Explicit include_metadata=False has no metadata obligation.
        return result
    metadata = dict(original)
    if title_observed is False:
        metadata["title_observed"] = False
    warnings = result.warnings
    status = result.meta.verification_status
    if metadata.get("metadata_warning") or (title_observed is None and "title" not in metadata):
        metadata["metadata_observed"] = False
        warnings = (*warnings, DomainWarning(
            "history_export_metadata_unverified", "The requested catalog metadata was not verified; returned chat turns are retained.",
        ))
        status = "partial_export_metadata"
    elif metadata.get("metadata_conflicts"):
        warnings = (*warnings, DomainWarning(
            "history_export_metadata_conflicted", "The catalog sources disagree on some observed chat metadata.",
        ))
        status = "partial_export_metadata"
    return replace(result, data={**result.data, "metadata": metadata}, warnings=warnings,
                   meta=replace(result.meta, verification_status=status))
