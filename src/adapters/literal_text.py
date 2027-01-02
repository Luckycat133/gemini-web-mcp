"""Bounded, literal labels for observed media metadata."""
from __future__ import annotations

import html
import unicodedata

_TITLE_LIMIT = 512
_DESCRIPTION_LIMIT = 1024


def literal_observed_label(value: str | None, *, limit: int, shortened: str) -> str:
    """Keep one bounded literal display label, never rewrite answer prose."""
    if not isinstance(value, str) or not value.strip():
        return ""
    out: list[str] = []
    for char in value[:limit]:
        if char in "\n\r\t":
            out.append({"\n": r"\n", "\r": r"\r", "\t": r"\t"}[char])
        elif unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            out.append(f"\\u{ord(char):04x}" if ord(char) <= 0xffff else f"\\U{ord(char):08x}")
        elif char in "<>&":
            out.append(html.escape(char, quote=False))
        elif char in "\\`*_[]#|":
            out.append("\\" + char)
        else:
            out.append(char)
    if len(value) > limit:
        out.append(shortened)
    return "".join(out)


def literal_media_label(value: str | None, *, description: bool = False) -> str:
    return literal_observed_label(
        value, limit=_DESCRIPTION_LIMIT if description else _TITLE_LIMIT,
        shortened=" … [description shortened]" if description else " … [title shortened]",
    )

