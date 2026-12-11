"""Extract and format individual fields from Gemini Web results without IO."""

from datetime import datetime, timezone
from urllib.parse import urlsplit


def response_chat_id(response: object) -> str | None:
    cid = getattr(response, "cid", None)
    if isinstance(cid, str) and cid.startswith("c_"):
        return cid
    metadata = getattr(response, "metadata", None)
    if isinstance(metadata, list) and metadata:
        cid = metadata[0]
        if isinstance(cid, str) and cid.startswith("c_"):
            return cid
    return None


def response_text(response: object) -> str:
    text = getattr(response, "text", "")
    return text if isinstance(text, str) else ""


def has_ready_research_report(response: object) -> bool:
    document = getattr(response, "deep_research_document", None)
    content = getattr(document, "content", "")
    return bool(getattr(document, "ready", False)) and isinstance(content, str) and bool(content.strip())


def is_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)


def format_timestamp(timestamp: object) -> str:
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
