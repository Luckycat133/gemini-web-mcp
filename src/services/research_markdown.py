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

from .web_urls import is_http_url

_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*$)")
_CLOSING_HASH = re.compile(r"[ \t]+#+[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CITATION = re.compile(r"\[cite:[^\]\n]+\]")
_WORD = re.compile(r"\S+")
_SPECIAL = re.compile(r"[\\`\[\]]")
_BACKTICKS = re.compile(r"`+")
_MARKDOWN_PUNCT = re.compile(r"([\\`*_{}\[\]()#+\-.!|~])")
_UNESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
_MAX_LINK_CHARS = 8192
_MAX_LABEL_DEPTH = 64
_MAX_CODE_SPAN_CHARS = 32_768
_MAX_SOURCES = 10_000
_MAX_SECTIONS = 10_000
_MAX_SOURCE_TITLE = 2048


@dataclass(frozen=True)
class _Line:
    text: str
    heading: str | None = None
    level: int = 0
    code: bool = False
    fence: bool = False


def _raw_lines(text: str) -> Iterator[str]:
    # Avoid allocating a list of millions of tiny lines for a large report.
    start = 0
    while start < len(text):
        end = text.find("\n", start)
        if end == -1:
            yield text[start:].rstrip("\r")
            break
        yield text[start:end].rstrip("\r")
        start = end + 1


def _heading_text(value: str) -> str:
    return _CLOSING_HASH.sub("", value).strip()


def _lines(text: str) -> Iterator[_Line]:
    stream = iter(_raw_lines(text))
    line = next(stream, None)
    lookahead = next(stream, None)
    fence: tuple[str, int] | None = None
    while line is not None:
        match = _FENCE.match(line)
        if fence is not None:
            if (match and match.group(1)[0] == fence[0]
                    and len(match.group(1)) >= fence[1] and not match.group(2).strip()):
                fence = None
                yield _Line(line, code=True, fence=True)
            else:
                yield _Line(line, code=True)
        elif match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
            fence = (match.group(1)[0], len(match.group(1)))
            yield _Line(line, code=True, fence=True)
        elif line.startswith(("    ", "\t")):
            yield _Line(line, code=True)
        elif (match_atx := _ATX.match(line)) is not None:
            heading = _heading_text(match_atx.group(2) or "")
            yield _Line(line, heading=heading, level=len(match_atx.group(1)))
        elif (lookahead is not None and (underline := _SETEXT.match(lookahead)) is not None
                and line.strip() and not line.lstrip().startswith((">", "- ", "+ ", "* ", "#", "<"))):
            yield _Line(line, heading=line.strip(), level=1 if underline.group(1)[0] == "=" else 2)
            lookahead = next(stream, None)
        else:
            yield _Line(line)
        line, lookahead = lookahead, next(stream, None)


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    text: str
    url: str | None = None
    image: bool = False


def _unescape(value: str) -> str:
    return _UNESCAPE.sub(r"\1", value)


def _destination(line: str, start: int) -> tuple[str | None, int]:
    """Parse one inline destination, including balanced or angle-bracket URLs.

    Return the furthest consumed position even on malformed input so the
    caller does not repeatedly scan an arbitrarily long damaged construct.
    """
    i = start
    bound = min(len(line), start + _MAX_LINK_CHARS)
    while i < bound and line[i] in " \t":
        i += 1
    if i >= bound:
        return None, i
    if line[i] == "<":
        beginning = i + 1
        i = beginning
        while i < bound and line[i] != ">":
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
    while i < bound and line[i] in " \t":
        i += 1
    if i > before_space and i < bound and line[i] in ('"', "'", "("):
        closing = ")" if line[i] == "(" else line[i]
        i += 1
        while i < bound and line[i] != closing:
            i += 2 if line[i] == "\\" and i + 1 < bound else 1
        if i >= bound:
            return None, i
        i += 1
        while i < bound and line[i] in " \t":
            i += 1
    if i >= bound or line[i] != ")":
        return None, i
    return html.unescape(_unescape(raw)), i + 1


def _escaped(line: str, position: int) -> bool:
    backslashes = 0
    index = position - 1
    while index >= 0 and line[index] == "\\":
        backslashes += 1
        index -= 1
    return bool(backslashes % 2)


def _tokens(line: str) -> Iterator[_Token]:
    """Find nonoverlapping inline code/link spans with bounded target scans."""
    i = 0
    brackets: list[int] = []
    overflow = 0
    while (match := _SPECIAL.search(line, i)) is not None:
        i = match.start()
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
                # A code span within a link label cannot become its own link.
                if not brackets and not overflow:
                    yield _Token(i, close.end(), line[opening.end():close.start()])
                i = close.end()
            elif bound < len(line):
                # A possible very long code span is ambiguous; preserve it
                # literally and do not credit apparent links inside it.
                yield _Token(i, len(line), line[i:])
                return
            else:
                i = opening.end()
            continue
        if char == "[":
            if overflow or len(brackets) >= _MAX_LABEL_DEPTH:
                overflow += 1
            else:
                brackets.append(i)
            i += 1
            continue
        if overflow:
            overflow -= 1
            i += 1
            continue
        if brackets:
            opening_index = brackets.pop()
            if i + 1 < len(line) and line[i + 1] == "(":
                url, end = _destination(line, i + 2)
                if url is not None and i - opening_index <= _MAX_LINK_CHARS:
                    is_image = (opening_index > 0 and line[opening_index - 1] == "!"
                                and not _escaped(line, opening_index - 1))
                    start = opening_index - int(is_image)
                    label = html.unescape(_unescape(line[opening_index + 1:i]))
                    yield _Token(start, end, label, url, is_image)
                    brackets.clear()
                    i = end
                    continue
                # Keep malformed syntax literal; don't interpret its inner
                # destination as another source link.
                brackets.clear()
                i = max(i + 1, end)
                continue
        i += 1


def _source_url(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= _MAX_LINK_CHARS and is_http_url(value)
            and all(ch.isprintable() and ch not in '<>"' for ch in value))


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
    """Observe visible inline links in saved Markdown, not citations or images."""
    links = []
    seen: set[str] = set()
    html_block: str | None = None
    for line in _lines(text):
        if line.code:
            continue
        literal = line.text.lstrip()
        lowered = literal.lower()
        if html_block is not None:
            if html_block in lowered:
                html_block = None
            continue
        if literal.startswith(">"):
            continue  # Quoted examples do not independently observe a source.
        if "<!--" in lowered:
            if "-->" not in lowered[lowered.index("<!--") + 4:]:
                html_block = "-->"
            continue
        raw_code = re.search(r"<(pre|code|script|style)(?:[\s>])", lowered)
        if raw_code is not None:
            closing = f"</{raw_code.group(1)}>"
            if closing not in lowered[raw_code.end():]:
                html_block = closing
            continue
        for token in _tokens(line.heading if line.heading is not None else line.text):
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
        parts.append(_CITATION.sub("", text[start:token.start]))
        parts.append(token.text)
        start = token.end
    parts.append(_CITATION.sub("", text[start:]))
    return _unescape("".join(parts))


def _plain_excerpt(markdown: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    pieces = []
    size = 0
    # Observe just enough text to prove truncation, not another unbounded copy.
    for line in _lines(markdown):
        if line.fence:
            continue
        value = line.text if line.code else _plain_inline(line.heading if line.heading is not None else line.text)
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
    for line in _lines(markdown):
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

    for line in _lines(report):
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
