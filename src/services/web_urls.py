"""Validate HTTP(S) locators without resolving, fetching, or rewriting them."""

import re
from urllib.parse import urlsplit


def looks_like_http_uri(value: str) -> bool:
    """Recognize even malformed HTTP URI input; never reinterpret it as a path."""
    return value.lower().startswith(("http:", "https:"))


def is_http_url(value: object) -> bool:
    """Only accept a usable, credential-free absolute HTTP(S) locator.

    Python's urlsplit intentionally accepts some malformed or ambiguous inputs,
    including control characters and invalid ports. Reject them before parsing
    so the caller sends and displays exactly the locator that was validated.
    """
    if (not isinstance(value, str) or not value or "\\" in value
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme.lower() in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None
                and (parsed.port is None or 0 <= parsed.port <= 65535))
    except ValueError:
        return False


# Display/observation policy, separate from the existing request-input policy.
_BAD_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_BRACKET_AUTHORITY = re.compile(r"\[[^\[\]]+\](?::[0-9]*)?")
_BAD_LOCATOR = re.compile(r'[<>"{}`^|\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]')


def observed_http_url(value: object) -> str | None:
    """Return an exact syntactically usable observed HTTP(S) locator.

    Existing SDK citation/media DTOs may pad values with ASCII spaces. Do
    not strip control characters, normalize signed URLs, fetch, or resolve
    any locator. This validates observation/display, not remote access.
    """
    url = value.strip(" ") if isinstance(value, str) else ""
    if (not is_http_url(url) or _BAD_PERCENT.search(url) or _BAD_LOCATOR.search(url)
            or any(0x80 <= ord(ch) <= 0x9f for ch in url)):
        return None
    try:
        url.encode("utf-8", errors="strict")
        authority = urlsplit(url).netloc
        if ("[" in authority or "]" in authority) and not _BRACKET_AUTHORITY.fullmatch(authority):
            return None
    except (ValueError, UnicodeError):
        return None
    return url
