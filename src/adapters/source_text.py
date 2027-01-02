"""One text projection of observed source roles, independent of model prose."""
from __future__ import annotations

from collections.abc import Sequence
import html
import re
import unicodedata

from ..services.source_evidence import ObservedSource

_TITLE_SPECIAL = re.compile(r"[\\`*\[\]#<>&\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")
_MAX_TITLE_CHARS = 512


def _source_title(title: str) -> str:
    truncated = len(title) > _MAX_TITLE_CHARS
    title = title[:_MAX_TITLE_CHARS]
    def escape(match: re.Match[str]) -> str:
        char = match.group()
        if char == "\n":
            return r"\n"
        if char == "\r":
            return r"\r"
        if char == "\t":
            return r"\t"
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}:
            return f"\\u{ord(char):04x}"
        if char in "<>&":
            return html.escape(char, quote=False)
        return "\\" + char
    result = _TITLE_SPECIAL.sub(escape, title)
    return result + " … [title shortened]" if truncated else result


def source_block(
    sources: Sequence[ObservedSource], *, numbered: bool = False, show_titles: bool = False,
    observed_count: int | None = None, observed_retrieved_only_count: int | None = None,
) -> str:
    """Present exact observed URLs, not an inference from source-like answer text.

    A locator printed in the model's answer (even exactly) is not, by itself,
    evidence of a structured observation. The separate block identifies the
    actually observed sources and labels retrieval-only evidence visibly.
    """
    if not sources:
        return ""
    lines = ["Sources:"]
    for index, source in enumerate(sources, 1):
        prefix = f"{index}. " if numbered else "- "
        title = _source_title(source.title) if show_titles and source.title else ""
        role = " [retrieved; support unverified]" if source.role == "retrieved_only" else ""
        lines.append(prefix + source.url + (f" — {title}" if title else "") + role)
    if observed_count is not None and observed_count > len(sources):
        lines.append(f"({observed_count - len(sources)} more sources observed)")
        if observed_retrieved_only_count is not None:
            omitted = observed_retrieved_only_count - sum(source.role == "retrieved_only" for source in sources)
            if omitted > 0:
                lines.append(f"({omitted} omitted source{'s' if omitted != 1 else ''}; support unverified)")
    return "\n".join(lines)


def source_footer(sources: Sequence[ObservedSource]) -> str:
    block = source_block(sources)
    return "\n\n" + block if block else ""
