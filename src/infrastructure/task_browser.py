"""Pure extraction of private Task browser signaling identity."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from gemini_web_core.infrastructure.account_identity import account_matches

_CID = re.compile(r"c_[A-Za-z0-9_-]{1,254}\Z")
_RID = re.compile(r"r_[A-Za-z0-9_-]{1,254}\Z")
_RCID = re.compile(r"rc_[A-Za-z0-9_-]{1,253}\Z")
_MISSING = object()


def browser_client_matches(client: Any, owner: str) -> bool:
    """Verify the actual transport jar when a supported SDK exposes it."""
    try:
        cookies: Any = getattr(client, "cookies", _MISSING)
        if cookies is _MISSING:
            # Older compatibility clients do not expose a jar. The caller
            # still owns the initialized-account and await-by-await fence.
            return True
        psid = cookies.get("__Secure-1PSID")
        return isinstance(psid, str) and bool(psid) and account_matches(owner, hashlib.sha256(psid.encode()).hexdigest())
    except Exception:
        return False


def _opaque(value: Any, *, prefix: str = "") -> bool:
    return (isinstance(value, str) and value.startswith(prefix) and bool(value[len(prefix):].strip())
            and len(value) <= 2048 and all(character.isprintable() for character in value))


def browser_identity(observed: dict[str, Any]) -> list[str]:
    """Extract one exact turn's opaque identity; never expose it to users."""
    if not isinstance(observed, dict):
        raise ValueError("Task browser identity is unavailable.")
    candidate = observed.get("candidate")
    cid, rid = observed.get("chat_id"), observed.get("response_id")
    if (not isinstance(candidate, list) or len(candidate) <= 12
            or not isinstance(candidate[0], str) or not _RCID.fullmatch(candidate[0])
            or not isinstance(cid, str) or not _CID.fullmatch(cid)
            or not isinstance(rid, str) or not _RID.fullmatch(rid)):
        raise ValueError("Task browser identity is unavailable.")
    requested_candidate = observed.get("candidate_id")
    if requested_candidate is not None and (
        not isinstance(requested_candidate, str) or not _RCID.fullmatch(requested_candidate)
        or candidate[0] != requested_candidate
    ):
        raise ValueError("Task browser identity is unavailable.")
    rich = candidate[12]
    if not isinstance(rich, list) or not rich or not isinstance(rich[0], dict) or "62" not in rich[0]:
        raise ValueError("Task browser identity is unavailable.")
    if any(isinstance(item, dict) and "62" in item for item in rich[1:]):
        raise ValueError("Task browser identity is ambiguous.")
    metadata = rich[0]["62"]
    if (not isinstance(metadata, list) or len(metadata) <= 11
            or not _opaque(metadata[4], prefix="projects/")
            or not _opaque(metadata[5]) or not _opaque(metadata[11])):
        raise ValueError("Task browser identity is unavailable.")
    return [metadata[4], metadata[5], cid, rid, metadata[11]]
