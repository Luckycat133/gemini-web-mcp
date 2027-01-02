"""Bounded, literal report presentation and Markdown link observations.

This is not a general Markdown renderer or a citation verifier. It recognizes
ordinary report headings, code spans/blocks and inline HTTP(S) links while
preserving the report's original text separately. Nothing is fetched.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
import html
import io
import re

from .research_markdown_blocks import report_inline_groups, report_lines
from .web_urls import observed_http_url

_CITATION = re.compile(r"\[cite:[^\]\n]+\]")
_WORD = re.compile(r"\S+")
_SPECIAL = re.compile(r"[\\`\[\]]")
_BACKTICKS = re.compile(r"`+")
_MARKDOWN_PUNCT = re.compile(r"([\\`*_{}\[\]()#+\-.!|~])")
_UNESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_ESCAPE_OR_ENTITY = re.compile(
    r"\\([!-/:-@\[-`{-~])|(&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});)"
)
_MAX_LINK_CHARS = 8192
_MAX_LABEL_DEPTH = 64
_MAX_CODE_SPAN_CHARS = 32_768
_MAX_SOURCES = 10_000
_MAX_SECTIONS = 10_000
_MAX_SOURCE_TITLE = 2048


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    text: str
    url: str | None = None
    image: bool = False


def _unescape(value: str) -> str:
    return _UNESCAPE.sub(r"\1", value)


def _markdown_unescape(value: str) -> str:
    """Decode complete Markdown entities, never a bare URL query prefix."""
    return _ESCAPE_OR_ENTITY.sub(
        lambda match: match.group(1) if match.group(1) is not None else html.unescape(match.group(2)), value,
    )


def _destination(line: str, start: int) -> tuple[str | None, int]:
    """Parse one inline destination, including balanced or angle-bracket URLs.

    Return the furthest consumed position even on malformed input so the
    caller does not repeatedly scan an arbitrarily long damaged construct.
    """
    i = start
    bound = min(len(line), start + _MAX_LINK_CHARS)
    while i < bound and line[i] in " \t\n":
        i += 1
    if i >= bound:
        return None, i
    if line[i] == "<":
        beginning = i + 1
        i = beginning
        while i < bound and line[i] != ">":
            if line[i] in "\r\n":
                return None, i
            if line[i] == "\\" and i + 1 < bound:
                i += 2
            else:
                i += 1
        if i >= bound:
            return None, i
        raw = line[beginning:i]
        i += 1
    else:
        beginning = i
        depth = 0
        while i < bound:
            ch = line[i]
            if ch == "\\" and i + 1 < bound:
                i += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            elif ch.isspace() and depth == 0:
                break
            i += 1
        if i >= bound or depth:
            return None, i
        raw = line[beginning:i]
    # Optional inline link title needs separating whitespace. It is
    # presentation only, not source evidence.
    before_space = i
    while i < bound and line[i] in " \t\n":
        i += 1
    if i > before_space and i < bound and line[i] in ('"', "'", "("):
        closing = ")" if line[i] == "(" else line[i]
        i += 1
        while i < bound and line[i] != closing:
            i += 2 if line[i] == "\\" and i + 1 < bound else 1
        if i >= bound:
            return None, i
        i += 1
        while i < bound and line[i] in " \t\n":
            i += 1
    if i >= bound or line[i] != ")":
        return None, i
    return _markdown_unescape(raw), i + 1


def _escaped(line: str, position: int) -> bool:
    backslashes = 0
    index = position - 1
    while index >= 0 and line[index] == "\\":
        backslashes += 1
        index -= 1
    return bool(backslashes % 2)


@dataclass
class _Bracket:
    opening: int
    image: bool
    children: list[_Token]


def _label_text(line: str, start: int, end: int, children: Sequence[_Token]) -> str:
    parts: list[str] = []
    for child in children:
        parts.extend((_markdown_unescape(line[start:child.start]), child.text))
        start = child.end
    parts.append(_markdown_unescape(line[start:end]))
    return "".join(parts)


def _tokens(line: str) -> Iterator[_Token]:
    """Observe bounded, nonoverlapping inline constructs in one paragraph.

    Delay child observations until their enclosing label is known: links
    inside image alt text are not separate source links, while an image used
    as a link label still exposes the outer destination.
    """
    i = 0
    brackets: list[_Bracket] = []

    def stash(items: Sequence[_Token]) -> Sequence[_Token]:
        if brackets:
            brackets[-1].children.extend(items)
            return ()
        return items

    while (match := _SPECIAL.search(line, i)) is not None:
        i = match.start()
        if brackets and i - brackets[0].opening > _MAX_LINK_CHARS:
            # No exact label can be established within the bounded grammar.
            # Do not promote inner examples in the ambiguous remainder.
            return
        char = line[i]
        if char == "\\":
            i += 2
            continue
        if char == "`":
            opening = _BACKTICKS.match(line, i)
            assert opening is not None
            width = len(opening.group())
            bound = min(len(line), opening.end() + _MAX_CODE_SPAN_CHARS)
            close = next((item for item in _BACKTICKS.finditer(line, opening.end(), bound)
                          if len(item.group()) == width), None)
            if close is not None:
                code = line[opening.end():close.start()].replace("\n", " ")
                if code.startswith(" ") and code.endswith(" ") and code.strip(" "):
                    code = code[1:-1]
                yield from stash((_Token(i, close.end(), code),))
                i = close.end()
            elif bound < len(line):
                # A possible very long code span remains literal and cannot
                # expose apparent links after the bounded scan.
                yield from stash((_Token(i, len(line), line[i:]),))
                return
            else:
                i = opening.end()
            continue
        if char == "[":
            if len(brackets) >= _MAX_LABEL_DEPTH:
                return
            image = i > 0 and line[i - 1] == "!" and not _escaped(line, i - 1)
            brackets.append(_Bracket(i, image, []))
            i += 1
            continue
        if brackets:
            bracket = brackets.pop()
            if i + 1 < len(line) and line[i + 1] == "(":
                url, end = _destination(line, i + 2)
                if url is not None and i - bracket.opening <= _MAX_LINK_CHARS:
                    nested_link = any(child.url is not None and not child.image for child in bracket.children)
                    if bracket.image or not nested_link:
                        label = _label_text(line, bracket.opening + 1, i, bracket.children)
                        yield from stash((_Token(bracket.opening - int(bracket.image), end, label,
                                                 url, bracket.image),))
                    else:
                        # Markdown does not nest links. A valid inner link
                        # survives; the invalid outer wrapper is not evidence.
                        yield from stash(bracket.children)
                    i = end
                    continue
                yield from stash(bracket.children)
                i = max(i + 1, end)
                continue
            yield from stash(bracket.children)
        i += 1
    # An unmatched bracket was literal prose; established child observations
    # remain valid unless the bounded ambiguous path above refused the block.
    while brackets:
        bracket = brackets.pop()
        yield from stash(bracket.children)


def _source_url(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= _MAX_LINK_CHARS
            and observed_http_url(value) == value and all(ch.isprintable() for ch in value))


def _label(value: object, fallback: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return fallback
    title = value.strip()
    # Preserve the URL exactly; only the optional human-readable label may
    # be abbreviated. Control characters cannot create document structure.
    shortened = len(title) > _MAX_SOURCE_TITLE
    title = "".join(ch if ch.isprintable() else " " for ch in title[:_MAX_SOURCE_TITLE]).strip()
    return title + ("…" if shortened else "") if title else fallback


def normalized_source_links(sources: object) -> list[tuple[str, str]]:
    if not isinstance(sources, Sequence) or isinstance(sources, (str, bytes, bytearray)):
        return []
    seen: set[str] = set()
    links = []
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        url = source.get("url")
        if not isinstance(url, str) or not _source_url(url) or url in seen:
            continue
        if len(seen) >= _MAX_SOURCES:
            raise ValueError("Too many source links for a local report derivative.")
        seen.add(url)
        links.append((url, _label(source.get("title"), url)))
    return links


def markdown_source_links(text: str) -> list[dict[str, str]]:
    """Observe only visible inline links, never definitions, images or literal examples."""
    links = []
    seen: set[str] = set()
    for fragment, permits_source, literal in report_inline_groups(text):
        if not permits_source or literal:
            continue
        for token in _tokens(fragment):
            if token.url and not token.image and _source_url(token.url) and token.url not in seen:
                if len(seen) >= _MAX_SOURCES:
                    raise ValueError("Too many source links for a local report derivative.")
                seen.add(token.url)
                links.append({"url": token.url, "title": _label(token.text, token.url)})
    return links


def _plain_inline(text: str) -> str:
    parts = []
    start = 0
    for token in _tokens(text):
        if token.start < start:
            continue
        parts.append(_unescape(_CITATION.sub("", text[start:token.start])))
        parts.append(token.text)
        start = token.end
    parts.append(_unescape(_CITATION.sub("", text[start:])))
    return "".join(parts)


def _plain_excerpt(markdown: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    pieces = []
    size = 0
    # Observe just enough text to prove truncation, not another unbounded copy.
    for fragment, _permits_source, literal in report_inline_groups(markdown):
        value = fragment if literal else _plain_inline(fragment)
        for word in _WORD.finditer(value):
            prefix = " " if size else ""
            remaining = max_chars + 1 - size
            if len(prefix) + (word.end() - word.start()) >= remaining:
                pieces.append((prefix + word.group()[:remaining])[:remaining])
                joined = "".join(pieces)
                return joined[:max_chars - 1].rstrip() + "…" if len(joined) > max_chars else joined
            item = prefix + word.group()
            pieces.append(item)
            size += len(item)
    return "".join(pieces)


def _title_from_markdown(markdown: str) -> str:
    for line in report_lines(markdown):
        if line.level == 1 and line.heading:
            return line.heading
    return ""


def _markdown_sections(report: str) -> list[dict[str, str]]:
    sections: list[dict[str, str]] = []
    current_heading = "Overview"
    current_body = io.StringIO()
    found_heading = False

    def finish() -> None:
        body = current_body.getvalue().strip()
        if body and _plain_excerpt(body, 40):
            if len(sections) >= _MAX_SECTIONS:
                raise ValueError("Report contains too many sections for a local derivative.")
            sections.append({"heading": current_heading, "body": body})
        current_body.seek(0)
        current_body.truncate()

    for line in report_lines(report):
        if line.heading is not None:
            finish()
            found_heading = True
            current_heading = line.heading or "Untitled section"
        else:
            current_body.write(line.text)
            current_body.write("\n")
    if not found_heading:
        return []
    finish()
    return sections


def _iter_source_links(sources: list[dict[str, str]], limit: int) -> list[tuple[str, str]]:
    return normalized_source_links(sources)[:limit] if type(limit) is int and limit > 0 else []


def markdown_inline(value: str) -> str:
    """One literal Markdown inline value, not executable document syntax."""
    single = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return _MARKDOWN_PUNCT.sub(r"\\\1", html.escape(single, quote=False))


def markdown_source_link(url: str, title: str) -> str:
    # Angle destinations preserve balanced and literal parentheses. HTML
    # entities in a Markdown destination decode back to the original URL.
    target = html.escape(url, quote=False)
    if "(" in url or ")" in url:
        target = f"<{target}>"
    return f"[{markdown_inline(title)}]({target})"
