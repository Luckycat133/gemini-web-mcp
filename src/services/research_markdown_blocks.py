"""Bounded block/visibility projection for the ordinary report Markdown subset.

Keep original physical lines for section bodies. Headings and link/excerpt
consumers use one projection of the context, not independent guesses about
comments, raw code, fences, references or lazy quote continuations. This is
conservative observation, not a general HTML/Markdown renderer.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
import io
import re


_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*$)")
_CLOSING_HASH = re.compile(r"[ \t]+#+[ \t]*$")
_SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST = re.compile(r"^ {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
_QUOTE = re.compile(r"^ {0,3}>")
_THEMATIC = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_REFERENCE = re.compile(r"^ {0,3}\[(?:\\.|[^\[\]\\]){1,999}\]:")
_NEWLINE = re.compile(r"\r\n|\r|\n")
_BACKTICK = re.compile(r"`+")
_HTML_SCAN = re.compile(
    r"\\|`+|<!--|<!\[CDATA\[|<\?|</?(?P<tag>[a-z][a-z0-9-]*)(?=[\s>/])",
    re.I,
)
_RAW_TAGS = frozenset({"pre", "code", "script", "style", "textarea", "xmp", "iframe"})
_BLOCK_RAW_TAGS = frozenset({"pre", "script", "style", "textarea"})
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "base", "basefont", "blockquote", "body", "caption", "center",
    "col", "colgroup", "dd", "details", "dialog", "dir", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "frame", "frameset", "h1", "h2", "h3", "h4", "h5", "h6",
    "head", "header", "hgroup", "hr", "html", "legend", "li", "link", "main", "menu", "menuitem",
    "nav", "noframes", "ol", "optgroup", "option", "p", "param", "search", "section", "summary",
    "table", "tbody", "td", "tfoot", "th", "thead", "title", "tr", "track", "ul", "svg", "math",
})
_MAX_HEADING_CHARS = 32_768
_MAX_HEADING_LINES = 1024
_MAX_INLINE_CODE_SCAN = 32_768
_NEVER_CLOSE = re.compile(r"(?!x)x")


@dataclass(frozen=True)
class ReportLine:
    text: str
    visible: str
    heading: str | None = None
    level: int = 0
    code: bool = False
    fence: bool = False
    source: bool = True
    boundary: bool = False
    paragraph: bool = False
    underline: int = 0


def _raw_lines(text: str) -> Iterator[str]:
    start = 0
    for match in _NEWLINE.finditer(text):
        yield text[start:match.start()]
        start = match.end()
    if start < len(text):
        yield text[start:]


def _heading_text(value: str) -> str:
    if re.fullmatch(r"#+[ \t]*", value):
        return ""
    return _CLOSING_HASH.sub("", value).strip()


def _starts_html_block(line: str) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    match = _HTML_SCAN.match(stripped)
    return bool(match and (match.group() in {"<!--", "<?"} or match.group().upper() == "<![CDATA["
                or (match.group("tag") or "").lower() in (_BLOCK_RAW_TAGS | _BLOCK_TAGS)))


def _inline_boundary(line: str) -> bool:
    return (not line.strip() or line.startswith(("    ", "\t"))
            or bool(_ATX.match(line) or _LIST.match(line) or _QUOTE.match(line)
                    or _THEMATIC.match(line) or _SETEXT.match(line) or _REFERENCE.match(line)
                    or _FENCE.match(line) or _starts_html_block(line)))


class _LineCursor:
    """Bounded lookahead proves soft-line code spans before hiding HTML."""

    def __init__(self, text: str):
        self.lines = iter(_raw_lines(text))
        self.pending: deque[str] = deque()

    def __iter__(self) -> _LineCursor:
        return self

    def __next__(self) -> str:
        return self.pending.popleft() if self.pending else next(self.lines)

    def code_close_ahead(self, width: int, budget: int) -> bool:
        if budget <= 0:
            return False
        # The immutable report is never reparsed from disk. Pull only bounded
        # soft lines and leave all of them for the ordinary block traversal.
        for index in range(_MAX_HEADING_LINES):
            if index == len(self.pending):
                try:
                    self.pending.append(next(self.lines))
                except StopIteration:
                    return False
            line = self.pending[index]
            if _inline_boundary(line):
                return False
            budget -= 1  # soft line break
            if budget <= 0:
                return False
            end = min(len(line), budget)
            if any(len(tick.group()) == width
                   for tick in _BACKTICK.finditer(line, 0, end)
                   if tick.end() < len(line) or end == len(line)):
                return True
            budget -= len(line)
            if budget <= 0:
                return False
        return False


def _tag_end(line: str, start: int, quote: str | None = None) -> tuple[int | None, str | None]:
    """A raw tag's quoted attribute may contain a literal greater-than sign."""
    for i in range(start, len(line)):
        char = line[i]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == ">":
            return i + 1, None
    return None, quote


class _HtmlVisibility:
    """Hide raw literal spans, retaining adjacent visible inline text."""

    def __init__(self) -> None:
        self.closing: re.Pattern[str] | None = None
        self.end_on_blank = False
        self.inline_ticks: int | None = None
        self.discard_closing_line = False
        self.tag_pending = False
        self.tag_quote: str | None = None
        self.tag_raw: tuple[re.Pattern[str], bool] | None = None

    @property
    def active(self) -> bool:
        return self.closing is not None or self.tag_pending

    def feed(self, line: str, code_close_ahead: Callable[[int, int], bool]) -> str:
        if self.end_on_blank and not line.strip():
            self.closing, self.end_on_blank = None, False
            self.discard_closing_line = False
            return line
        if self.tag_pending and not line.strip():
            self.tag_pending, self.tag_quote, self.tag_raw = False, None, None
            return line
        pieces: list[str] = []
        i = 0
        if self.tag_pending:
            end, self.tag_quote = _tag_end(line, 0, self.tag_quote)
            if end is None:
                return ""
            i = end
            self.tag_pending = False
            if self.tag_raw is not None:
                self.closing, self.discard_closing_line = self.tag_raw
                self.tag_raw = None
            pieces.append(" ")
        if self.inline_ticks is not None:
            close_tick = next((tick for tick in _BACKTICK.finditer(line)
                               if len(tick.group()) == self.inline_ticks), None)
            if close_tick is None:
                return line
            i = close_tick.end()
            pieces.append(line[:i])
            self.inline_ticks = None
        while i < len(line):
            if self.closing is not None:
                close = self.closing.search(line, i)
                pieces.append(" ")
                if close is None:
                    break
                i = close.end()
                discard = self.discard_closing_line
                self.closing, self.end_on_blank = None, False
                self.discard_closing_line = False
                if discard:
                    break
                continue
            match = _HTML_SCAN.search(line, i)
            if match is None:
                pieces.append(line[i:])
                break
            start, end, marker = match.start(), match.end(), match.group()
            pieces.append(line[i:start])
            if marker == "\\":
                # An escaped opener is just literal prose.
                end = min(len(line), end + 1)
                pieces.append(line[start:end])
                i = end
                continue
            if marker.startswith("`"):
                # A matched inline code span can contain literal HTML syntax.
                bound = min(len(line), end + _MAX_INLINE_CODE_SCAN)
                close_tick = next((tick for tick in _BACKTICK.finditer(line, end, bound)
                                   if len(tick.group()) == len(marker)), None)
                if close_tick is not None:
                    end = close_tick.end()
                elif code_close_ahead(len(marker), _MAX_INLINE_CODE_SCAN - (len(line) - end)):
                    self.inline_ticks = len(marker)
                    pieces.append(line[start:])
                    break
                pieces.append(line[start:end])
                i = end
                continue
            tag = (match.group("tag") or "").lower()
            margin = start <= 3 and not line[:start].strip()
            if marker == "<!--":
                self.closing = re.compile("-->")
                self.discard_closing_line = margin
            elif marker.upper() == "<![CDATA[":
                self.closing = re.compile(r"\]\]>")
                self.discard_closing_line = margin
            elif marker == "<?":
                self.closing = re.compile(r"\?>")
                self.discard_closing_line = margin
            elif tag in _BLOCK_TAGS and margin:
                # Ordinary HTML blocks end at a blank line; a closing tag
                # alone cannot make the rest of that block Markdown again.
                self.closing, self.end_on_blank = _NEVER_CLOSE, True
            elif tag:
                # Ordinary inline HTML attributes are not Markdown labels.
                # Raw code tags additionally hide their body, not just the tag.
                tag_end, tag_quote = _tag_end(line, end)
                raw_close = (re.compile(r"</" + re.escape(tag) + r"[ \t]*>", re.I),
                             margin and tag in _BLOCK_RAW_TAGS) if (
                                 tag in _RAW_TAGS and not marker.startswith("</")) else None
                pieces.append(" ")
                if tag_end is None:
                    self.tag_pending, self.tag_quote, self.tag_raw = True, tag_quote, raw_close
                    break
                if raw_close is not None and not line[end:tag_end - 1].rstrip().endswith("/"):
                    self.closing, self.discard_closing_line = raw_close
                i = tag_end
                continue
            else:
                pieces.append(marker)
                i = end
                continue
            pieces.append(" ")
            i = end
        return "".join(pieces)


def _fence_opening(line: str) -> tuple[re.Match[str] | None, bool]:
    direct = _FENCE.match(line)
    if direct is not None:
        return direct, False
    marker = _LIST.match(line)
    return (_FENCE.match(line[marker.end():]), True) if marker is not None else (None, False)


def _valid_fence(match: re.Match[str]) -> bool:
    return not (match.group(1)[0] == "`" and "`" in match.group(2))


def _block_lines(text: str) -> Iterator[ReportLine]:
    fence: tuple[str, int, bool] | None = None
    html = _HtmlVisibility()
    quote = False
    reference_continuation = 0
    cursor = _LineCursor(text)
    for line in cursor:
        if fence is not None:
            candidate = _FENCE.match(line.lstrip(" \t") if fence[2] else line)
            closing = bool(candidate and candidate.group(1)[0] == fence[0]
                           and len(candidate.group(1)) >= fence[1] and not candidate.group(2).strip())
            if closing:
                fence = None
            yield ReportLine(line, line, code=True, fence=closing, source=False, boundary=True)
            continue

        # A raw HTML context can contain Markdown-looking block markers.
        if html.active:
            visible = html.feed(line, cursor.code_close_ahead)
            yield ReportLine(line, visible, source=bool(visible.strip()), boundary=True)
            continue

        if not line.strip():
            quote = False
            reference_continuation = 0
            yield ReportLine(line, "", source=False, boundary=True)
            continue

        opening, listed = _fence_opening(line)
        explicit_quote = bool(_QUOTE.match(line))
        definite_block = bool(_ATX.match(line) or _LIST.match(line) or _THEMATIC.match(line)
                              or _starts_html_block(line) or (opening is not None and _valid_fence(opening)))
        if explicit_quote or (quote and not definite_block):
            quote = True
            yield ReportLine(line, line, source=False, boundary=explicit_quote)
            continue
        quote = False

        if opening is not None and _valid_fence(opening):
            fence = (opening.group(1)[0], len(opening.group(1)), listed)
            yield ReportLine(line, line, code=True, fence=True, source=False, boundary=True)
            continue

        # Reference definitions are not visible inline source observations.
        # Their optional wrapped destination or title can occupy another line.
        if _REFERENCE.match(line):
            reference_continuation = 2
            yield ReportLine(line, "", source=False, boundary=True)
            continue
        if reference_continuation:
            stripped = line.lstrip(" \t")
            if stripped.startswith(("http://", "https://", "<", '"', "'", "(")):
                reference_continuation -= 1
                yield ReportLine(line, "", source=False, boundary=True)
                continue
            reference_continuation = 0

        if line.startswith(("    ", "\t")):
            yield ReportLine(line, line, code=True, source=False, boundary=True)
            continue

        visible = html.feed(line, cursor.code_close_ahead)
        if not visible.strip():
            yield ReportLine(line, "", source=False, boundary=True)
            continue
        # A hidden prefix cannot create a heading which wasn't an actual
        # block opener in the physical line.
        if _ATX.match(line) and (atx := _ATX.match(visible)) is not None:
            heading = _heading_text(atx.group(2) or "")
            yield ReportLine(line, heading, heading=heading, level=len(atx.group(1)), boundary=True)
            continue
        if (underline := _SETEXT.match(line)) is not None:
            yield ReportLine(line, "", source=False, boundary=True,
                             underline=1 if underline.group(1)[0] == "=" else 2)
            continue
        if _THEMATIC.match(line):
            yield ReportLine(line, "", source=False, boundary=True)
            continue
        listed = bool(_LIST.match(line))
        plain = not listed and not line.lstrip().startswith(("#", "<"))
        yield ReportLine(line, visible, boundary=listed, paragraph=plain)


def report_lines(text: str) -> Iterator[ReportLine]:
    """Project ATX and complete ordinary Setext paragraph headings.

    A very long paragraph is streamed literally rather than held indefinitely
    or misidentified as a heading based on an arbitrarily truncated suffix.
    """
    pending: list[ReportLine] = []
    size = 0
    overflow = False
    for line in _block_lines(text):
        if line.paragraph:
            if overflow:
                yield line
            elif size + len(line.visible) + 1 > _MAX_HEADING_CHARS or len(pending) >= _MAX_HEADING_LINES:
                yield from pending
                pending.clear()
                yield line
                overflow = True
            else:
                pending.append(line)
                size += len(line.visible) + 1
            continue
        if line.underline and pending and not overflow:
            heading = "\n".join(item.visible.strip() for item in pending)
            yield ReportLine("\n".join([*(item.text for item in pending), line.text]),
                             heading, heading=heading, level=line.underline, boundary=True)
        else:
            yield from pending
            yield line
        pending.clear()
        size, overflow = 0, False
    yield from pending


def report_inline_groups(text: str) -> Iterator[tuple[str, bool, bool]]:
    """Contiguous inline text can span soft line breaks, never block boundaries.

    Yield (text, permits independent source observation, literal code).
    Keep a single paragraph buffer rather than millions of physical lines.
    """
    buffer = io.StringIO()
    source = True
    nonempty = False
    for line in report_lines(text):
        if line.boundary or not line.visible.strip() or line.code or line.source != source:
            if nonempty:
                yield buffer.getvalue(), source, False
                buffer.seek(0)
                buffer.truncate()
                nonempty = False
        if line.fence or not line.visible.strip():
            continue
        if line.code:
            yield line.visible, False, True
            continue
        if line.heading is not None:
            yield line.visible, line.source, False
            continue
        if nonempty:
            buffer.write("\n")
        buffer.write(line.visible)
        source, nonempty = line.source, True
    if nonempty:
        yield buffer.getvalue(), source, False
