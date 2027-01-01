"""Validate HTTP(S) locators without resolving, fetching, or rewriting them."""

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
