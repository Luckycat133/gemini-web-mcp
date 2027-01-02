"""Pure literal input framing and selected-answer marker observation.

A marker receipt is syntactic acknowledgment, not independent proof that the
model understood content, fetched bytes, or performed an action.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import re
import unicodedata


@dataclass(frozen=True)
class InputAcknowledgment:
    basis: str
    marker_span: tuple[int, int] | None = None
    source_role: str | None = None


def is_utf8_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        return False
    return True


def reportable_text(value: str) -> str:
    """Preserve valid text; invalid UTF-8 codepoints cannot enter a wire row."""
    return value.encode("utf-8", errors="backslashreplace").decode("utf-8")


def contains_label_controls(value: str) -> bool:
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in value)


def frame_inline_text(text: str) -> str:
    """Keep ordinary legacy lines; encode ambiguous boundaries as literal data."""
    if (text != text.strip() or contains_label_controls(text) or "[" in text or "]" in text
            or text.startswith(("Task:", "Inputs:", "Inline text:", "Literal text (JSON string):",
                                "```", "~~~", ">", "<"))):
        return "Literal text (JSON string): " + json.dumps(text, ensure_ascii=True)
    return text


_FENCE = re.compile(r"^ {0,3}(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)? {0,3}(`{3,}|~{3,})(.*)$")
_QUOTE = re.compile(r"^ {0,3}>")
_TAG_START = re.compile(r"</?([A-Za-z][A-Za-z0-9:-]*)(?=[\s/>])")
_RAW_ELEMENTS = {"pre", "code", "script", "style", "textarea", "a", "blockquote", "q", "kbd", "samp", "followup"}
_INDENTED = re.compile(r"^(?: {0,3}\t| {4})")
_LINK_DEFINITION = re.compile(r":[ \t]*(?:<|[A-Za-z][A-Za-z0-9+.-]*://|www\.|/|\.{1,2}/|\#)")
_REFERENCE_FOLLOW = re.compile(r"[ \t]+\[([^\[\]\r\n]{1,256})\]")
_LOCATOR_TOKEN = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.|/|\.{1,2}/)")
_QUOTE_PAIRS = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』"}


def _tag_end(text: str, start: int) -> int:
    quote = ""
    for i in range(start + 1, len(text)):
        char = text[i]
        if quote:
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == ">":
            return i + 1
    return len(text)


def _balanced_end(text: str, start: int, opener: str, closer: str) -> int:
    depth = 1
    i = start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == opener:
            depth += 1
        elif text[i] == closer:
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return len(text)


def observed_input_markers(answer: str, identifiers: Iterable[str]) -> dict[str, tuple[int, int]]:
    """First exact bare marker per input, outside recognizable literal syntax.

    This is deliberately not a semantic/Markdown renderer. Ambiguous nested
    brackets, link labels/destinations, code, block quotes, markup attributes
    and unmatched literal containers are not positive marker observations.
    Offsets always refer to the exact selected visible answer.
    """
    wanted = set(identifiers)
    candidates: dict[str, list[tuple[tuple[int, int], str | None]]] = {}
    definitions: set[str] = set()
    if not wanted or not answer:
        return {}
    offset = 0
    fence: tuple[str, int] | None = None
    quoted = False
    inline_ticks = 0
    bracket_depth = 0
    bracket_start: int | None = None
    skip_until = 0

    for full_line in answer.splitlines(keepends=True):
        line = full_line.rstrip("\r\n")
        i = max(0, skip_until - offset)
        if i >= len(line) and skip_until > offset:
            offset += len(full_line)
            continue

        if i == 0:
            match = _FENCE.match(line)
            if fence is not None:
                if (match and match.group(1)[0] == fence[0] and len(match.group(1)) >= fence[1]
                        and not match.group(2).strip()):
                    fence = None
                offset += len(full_line)
                continue
            if not line.strip():
                quoted = False
                inline_ticks = bracket_depth = 0
                bracket_start = None
                offset += len(full_line)
                continue
            if _QUOTE.match(line):
                quoted = True
                offset += len(full_line)
                continue
            if quoted:
                # An unseparated lazy continuation can belong to the quote.
                offset += len(full_line)
                continue
            if _INDENTED.match(line):
                offset += len(full_line)
                continue
            if match:
                fence = (match.group(1)[0], len(match.group(1)))
                inline_ticks = bracket_depth = 0
                bracket_start = None
                offset += len(full_line)
                continue

        token_start = i
        unmatched_quotes: set[str] = set()
        if bracket_depth:
            # IDs are single-line; a multiline nested bracket is ambiguous.
            bracket_start = None
        while i < len(line):
            char = line[i]
            absolute = offset + i
            if char.isspace():
                token_start = i + 1
            if char == "\\":
                i += 2
                continue
            if char == "`":
                end = i + 1
                while end < len(line) and line[end] == "`":
                    end += 1
                count = end - i
                if inline_ticks == count:
                    inline_ticks = 0
                elif not inline_ticks:
                    inline_ticks = count
                i = end
                continue
            if inline_ticks:
                i += 1
                continue
            if (not bracket_depth and char in _QUOTE_PAIRS and char not in unmatched_quotes
                    and not (char == "'" and i > 0 and (line[i - 1].isalnum()
                                 or (line[i - 1] in "])}" and i + 1 < len(line) and line[i + 1].isalnum())))):
                closing = _QUOTE_PAIRS[char]
                close = i + 1
                while (close := line.find(closing, close)) >= 0:
                    backslash = close
                    while backslash > i and line[backslash - 1] == "\\":
                        backslash -= 1
                    if (close - backslash) % 2 == 0:
                        break
                    close += 1
                if close >= 0:
                    # Quoted literal labels are not positive bare markers.
                    i = close + 1
                    continue
                unmatched_quotes.add(char)
            if char == "<":
                if answer.startswith("<!--", absolute):
                    close = answer.find("-->", absolute + 4)
                    skip_until = len(answer) if close < 0 else close + 3
                    i = skip_until - offset
                    continue
                tag = _TAG_START.match(answer, absolute)
                if tag or answer.startswith(("<?", "<!"), absolute):
                    end = _tag_end(answer, absolute)
                    name = tag.group(1).lower() if tag else ""
                    if (name in _RAW_ELEMENTS and not answer.startswith("</", absolute)
                            and not answer[absolute:end].rstrip().endswith("/>")):
                        close_tag = re.compile(r"</" + re.escape(name) + r"\s*>", re.I).search(answer, end)
                        end = close_tag.end() if close_tag else len(answer)
                    skip_until = end
                    i = end - offset
                    continue
            if char == "[":
                if not bracket_depth:
                    bracket_start = i
                bracket_depth += 1
            elif char == "]" and bracket_depth:
                bracket_depth -= 1
                if not bracket_depth:
                    following = absolute + 1
                    # Even an unrecognized link can contain an input-like
                    # bracket in its destination or reference label.
                    if following < len(answer) and answer[following] in "([":
                        opener = answer[following]
                        skip_until = _balanced_end(answer, following, opener, ")" if opener == "(" else "]")
                        bracket_start = None
                        i = skip_until - offset
                        continue
                    if bracket_start is not None:
                        identifier = line[bracket_start + 1:i]
                        prefix = line[token_start:bracket_start].lstrip("('\\\"<")
                        image = bracket_start > 0 and line[bracket_start - 1] == "!"
                        definition = (not line[:bracket_start].strip()
                                      and _LINK_DEFINITION.match(line, i + 1) is not None)
                        if definition:
                            definitions.add(" ".join(identifier.split()).casefold())
                        if (identifier in wanted and not image and not definition
                                and not _LOCATOR_TOKEN.match(prefix) and "://" not in prefix):
                            reference = _REFERENCE_FOLLOW.match(line, i + 1)
                            reference_key = " ".join(reference.group(1).split()).casefold() if reference else None
                            receipts = candidates.setdefault(identifier, [])
                            # Keep the first occurrence for each plausible
                            # reference label. A later clear marker remains
                            # eligible even after an ambiguous reference.
                            if (not any(key == reference_key for _, key in receipts)
                                    and (reference_key is None or len(receipts) < 64)):
                                receipts.append(((offset + bracket_start, absolute + 1), reference_key))
                    bracket_start = None
            i += 1
        offset += len(full_line)
    found: dict[str, tuple[int, int]] = {}
    for identifier, receipts in candidates.items():
        if " ".join(identifier.split()).casefold() in definitions:
            continue
        for span, reference_key in receipts:
            if reference_key is None or reference_key not in definitions:
                found[identifier] = span
                break
    return found
