"""Recover music cards belonging to the generated response's own turn."""

from collections.abc import Mapping
import os
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from gemini_webapi.types.video import GeneratedMedia

from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.infrastructure.account_identity import current_account_key
from .media_reply_evidence import MediaReplyUnverified, media_identity


class MusicReadbackUnverified(RuntimeError):
    """A bounded music read did not establish the target turn's cards."""


class MusicReadbackRateLimited(MusicReadbackUnverified):
    code = "RATE_LIMITED"


class MusicErrorCardObserved(RuntimeError):
    """The exact completed candidate has the observed music error-card shape."""


def media_from_music_card(card_data: Mapping[str, str], *, client: Any, cid: str) -> GeneratedMedia | None:
    title = card_data.get("title") or "[Media]"
    url = card_data.get("url", "")
    if not isinstance(title, str) or not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return None
    try:
        parsed_url = urlsplit(url)
        if parsed_url.scheme != "https" or not parsed_url.hostname or parsed_url.username or parsed_url.password:
            return None
    except ValueError:
        return None
    name = title.lower()
    if not name.endswith((".mp3", ".mp4")):
        try:
            parsed = urlsplit(url)
            url_name = parse_qs(parsed.query).get("filename", [""])[0] or unquote(parsed.path)
            name = url_name.lower()
        except ValueError:
            pass
    is_mp4 = name.endswith(".mp4")
    return GeneratedMedia(
        url=url if is_mp4 else "", thumbnail="", mp3_url="" if is_mp4 else url,
        mp3_thumbnail="", title=title, cid=cid, rid=card_data.get("rid", ""),
        rcid=card_data.get("rcid", ""), client_ref=client, proxy=getattr(client, "proxy", None),
    )


async def fetch_music_media_from_chat(
    client: Any, cid: str, *, rid: str = "", rcid: str = "", strict: bool = False,
) -> list[GeneratedMedia]:
    """Read exact cards only from an accepted original-account observation."""
    def unresolved() -> list[GeneratedMedia]:
        if strict:
            raise MusicReadbackUnverified("Music readback target was not verified.")
        return []

    if (not all(isinstance(value, str) and value.startswith(prefix) and len(value) > len(prefix)
                and not any(ch.isspace() for ch in value)
                for value, prefix in ((cid, "c_"), (rid, "r_"), (rcid, "rc_")))
            or not callable(getattr(client, "_batch_execute", None))):
        return unresolved()
    owner = current_account_key()
    try:
        jar = getattr(client, "cookies", None)
        psid = jar.get("__Secure-1PSID") if jar is not None else None
    except Exception:
        return unresolved()

    def account_bound() -> bool:
        try:
            return current_account_key() == owner and (psid is None or
                os.environ.get("GEMINI_PSID") == psid and client.cookies.get("__Secure-1PSID") == psid)
        except Exception:
            return False

    if not account_bound():
        return unresolved()
    contract = get_contract("media.music_chat")
    try:
        response = await execute_contract(client, contract.key, chat_id=cid)
    except Exception:
        if not account_bound():
            return unresolved()
        raise
    if not account_bound():
        return unresolved()
    status, text = getattr(response, "status_code", None), getattr(response, "text", None)
    if status == 429:
        raise MusicReadbackRateLimited("Music readback was rate limited.")
    if status != 200 or not isinstance(text, str) or len(text) > 8 * 1024 * 1024:
        return unresolved()
    envelope = parse_rpc_envelope(text, contract.rpc_id)
    if envelope.reject_code == 429:
        raise MusicReadbackRateLimited("Music readback was rate limited.")
    if not envelope.parsed or envelope.reject_code is not None or len(envelope.bodies) != 1:
        return unresolved()
    body = envelope.bodies[0]
    if strict:
        from gemini_web_core.infrastructure.rpc_parsers import parse_music_chat_turn_evidence
        parsed = parse_music_chat_turn_evidence(body, rid=rid, rcid=rcid)
        if parsed.status == "rejected":
            if not account_bound():
                return unresolved()
            raise MusicErrorCardObserved("Music error card observed.")
    else:
        parsed = parse_contract_body(contract, body)
    if parsed.status not in {"success", "empty"}:
        return unresolved()
    media: dict[tuple[str, str], GeneratedMedia] = {}
    for card in parsed.value or ():
        if not isinstance(card, Mapping):
            return unresolved()
        if card.get("rid") != rid or card.get("rcid") != rcid:
            if strict:
                return unresolved()
            continue
        item = media_from_music_card(card, client=client, cid=cid)
        if item is None:
            return unresolved()
        media.setdefault((item.mp3_url, item.url), item)
    return list(media.values()) if account_bound() else unresolved()


def music_response_identity(response: Any) -> tuple[str, str, str]:
    try:
        identity = media_identity(response)
    except MediaReplyUnverified:
        return "", "", ""
    return identity.cid or "", identity.rid or "", identity.rcid or ""
