"""MCP-side exact history-read boundary and truthful coverage projection."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
import logging
from types import SimpleNamespace
from typing import Any

from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.history import (
    clamp_int, export_chat_result, list_chats_result, read_chat_result, search_chats_result,
)
from ..domain import DomainErrorCode, DomainResult, DomainWarning, result_from_exception
from .notebook_evidence import NotebookChatReadError
from .history_catalog import (
    HistoryReadError, fetch_recent_history, history_fence, history_scope, is_history_identity, verified_history_rows,
)

logger = logging.getLogger(__name__)
HISTORY_TURN_READ_TIMEOUT = 35.0


def history_failure(error: Exception, operation: str) -> DomainResult[Any]:
    if isinstance(error, PermissionError):
        return DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.",
                                    verification_status="account_mismatch")
    if isinstance(error, (HistoryReadError, NotebookChatReadError)):
        code = DomainErrorCode.CAPABILITY_UNAVAILABLE if error.status == "capability_unavailable" else DomainErrorCode.VERIFICATION_FAILED
        return DomainResult.failure(code, "History evidence could not be verified.",
                                    verification_status=error.status, details={"operation": operation})
    return result_from_exception(error, logger=logger, operation=operation)


def _field(row: object, key: str, default: Any = None) -> Any:
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


class VerifiedHistoryClient:
    """Validate the exact SDK response identity before any turn data is consumed."""

    def __init__(self, client: Any, owner: str, *, text_limit: int):
        self._client = client
        self._owner = owner
        self._text_limit = text_limit
        self.attempted = 0
        self.verified = 0
        self.unverified = 0
        self.text_truncated = 0
        self.turn_limits_reached = 0

    def __getattr__(self, name: str) -> Any:
        history_fence(self._owner)
        target = getattr(self._client, name)
        if name != "read_chat":
            return target

        async def checked(chat_id: str, *, limit: int) -> Any:
            self.attempted += 1
            try:
                if not is_history_identity(chat_id):
                    raise HistoryReadError("invalid_chat_identity")

                async def issue() -> Any:
                    history_fence(self._owner)
                    return await target(chat_id, limit=limit)

                raw = await await_before_deadline(issue(), timeout=HISTORY_TURN_READ_TIMEOUT)
                history_fence(self._owner)
                if raw is None:
                    self.unverified += 1
                    return None
                # ChatHistory.cid is part of the observed SDK contract. An
                # absent/wrong identity cannot be filled from the request.
                if _field(raw, "cid") != chat_id:
                    raise HistoryReadError("chat_identity_mismatch")
                turns = _field(raw, "turns")
                if not isinstance(turns, list):
                    raise HistoryReadError("changed_turn_shape")
                projected = []
                for turn in turns[:limit]:
                    role, text = _field(turn, "role"), _field(turn, "text")
                    if not isinstance(role, str) or not role.strip() or not isinstance(text, str):
                        raise HistoryReadError("changed_turn_shape")
                    projected.append({"role": role, "text": text})
                # Do not claim the bounded search covered text truncated by the
                # existing core search helper or further remote turns.
                self.text_truncated += sum(len(turn["text"]) > self._text_limit for turn in projected)
                self.turn_limits_reached += int(len(turns) >= limit)
                self.verified += 1
                history_fence(self._owner)
                return SimpleNamespace(cid=chat_id, turns=projected)
            except Exception:
                self.unverified += 1
                history_fence(self._owner)
                raise
        return checked

    def turn_coverage(self) -> dict[str, Any]:
        return {"attempted_count": self.attempted, "verified_count": self.verified,
                "unverified_count": self.unverified, "truncated_turn_count": self.text_truncated,
                "turn_limits_reached_count": self.turn_limits_reached,
                "complete": self.unverified == 0 and self.text_truncated == 0 and self.turn_limits_reached == 0}


async def load_history_catalog(client: Any, target_count: int, *,
                               fetch_recent: Callable[..., Awaitable[Any]] = fetch_recent_history) -> tuple[list[Any], dict[str, Any]]:
    with history_scope() as owner:
        if hasattr(client, "_batch_execute"):
            items, diagnostic = await fetch_recent(client, target_count)
        else:
            if not hasattr(client, "list_chats"):
                raise HistoryReadError("capability_unavailable")
            history_fence(owner)
            raw = client.list_chats()
            history_fence(owner)
            items = verified_history_rows(raw if raw is not None else [])
            diagnostic = {"source": "client_cache", "fetched_count": len(items),
                          "has_remote_more": False, "coverage_complete": False, "coverage_scope": "client_cache"}
        history_fence(owner)
        return items, diagnostic


def _annotate_page(result: DomainResult[dict[str, Any]], requested_offset: int, *,
                   coverage: dict[str, Any] | None = None) -> DomainResult[dict[str, Any]]:
    if not result.ok or result.data is None:
        return result
    payload = dict(result.data)
    diagnostic = dict(payload.get("diagnostic") or {})
    diagnostic.setdefault("coverage_complete", False)
    payload["total_count_is_exact"] = diagnostic["coverage_complete"] is True
    # The core clamps offset to the fetched count. Keep the requested source
    # offset and never invent a next page that cannot advance.
    offset = clamp_int(requested_offset, default=0, minimum=0, maximum=5000)
    if payload.get("count") == 0:
        payload["offset"] = offset
        if payload.get("has_more"):
            diagnostic["remote_more_unreachable"] = True
        payload["has_more"] = False
        payload["next_offset"] = None
    elif payload.get("next_offset") is not None and payload["next_offset"] <= payload["offset"]:
        payload["has_more"], payload["next_offset"] = False, None
        diagnostic["remote_more_unreachable"] = True
    warnings = list(result.warnings)
    status = result.meta.verification_status
    if diagnostic.get("remote_more_unreachable"):
        warnings.append(DomainWarning("catalog_partial", "The current fetched history prefix cannot advance this offset."))
        status = "partial_catalog"
    if coverage is not None:
        diagnostic["turn_scan"] = coverage
        if coverage["unverified_count"]:
            warnings.append(DomainWarning("turn_scan_unverified", "Some requested chat reads could not be verified."))
            status = "partial_turn_scan"
        elif coverage["truncated_turn_count"]:
            warnings.append(DomainWarning("turn_search_truncated", "Search checked only the bounded text returned for each turn."))
            status = "partial_turn_scan"
    payload["diagnostic"] = diagnostic
    return replace(result, data=payload, warnings=tuple(warnings), meta=replace(result.meta, verification_status=status))


def verified_list_chats(chats: Sequence[object], limit: int, offset: int, *,
                        diagnostic: dict[str, Any], max_limit: int = 50) -> DomainResult[dict[str, Any]]:
    return _annotate_page(list_chats_result(chats, limit, offset, diagnostic=diagnostic, max_limit=max_limit), offset)


async def verified_search_chats(
    client: Any, chats: Sequence[object], query: str, limit: int, offset: int, *, scan_turns: bool = False,
    turns_per_chat: int = 20, max_chars_per_turn: int = 1000, diagnostic: dict[str, Any] | None = None,
    max_limit: int = 50,
) -> DomainResult[dict[str, Any]]:
    with history_scope() as owner:
        wrapped = VerifiedHistoryClient(client, owner, text_limit=clamp_int(max_chars_per_turn, default=1000, minimum=100, maximum=4000))
        result = await search_chats_result(wrapped, chats, query, limit, offset, scan_turns=scan_turns,
                                           turns_per_chat=turns_per_chat, max_chars_per_turn=max_chars_per_turn,
                                           diagnostic=diagnostic, max_limit=max_limit)
        history_fence(owner)
        return _annotate_page(result, offset, coverage=wrapped.turn_coverage() if scan_turns else None)


async def verified_read_chat(client: Any, chat_id: str, limit: int, max_chars: int, *,
                             max_limit: int = 100) -> DomainResult[dict[str, Any]]:
    if not is_history_identity(chat_id):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Exact chat_id is required.",
                                    verification_status="input_rejected")
    with history_scope() as owner:
        wrapped = VerifiedHistoryClient(client, owner, text_limit=max_chars)
        result = await read_chat_result(wrapped, chat_id, limit, max_chars, max_limit=max_limit)
        history_fence(owner)
        if result.ok and not result.meta.details.get("found"):
            return replace(result, meta=replace(result.meta, verification_status="not_observed"))
        return result


async def verified_export_chat(
    client: Any, chat_id: str, limit: int, max_chars_per_turn: int, *,
    include_metadata: bool = True, metadata_loader: Callable[[], Awaitable[Sequence[object]]] | None = None,
    max_limit: int = 200,
) -> DomainResult[dict[str, Any]]:
    if not is_history_identity(chat_id):
        return DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "Exact chat_id is required.",
                                    verification_status="input_rejected")
    with history_scope() as owner:
        wrapped = VerifiedHistoryClient(client, owner, text_limit=max_chars_per_turn)

        async def metadata() -> Sequence[object]:
            history_fence(owner)
            if metadata_loader is not None:
                rows = await metadata_loader()
            else:
                rows, _diagnostic = await load_history_catalog(client, 500)
            history_fence(owner)
            return verified_history_rows(rows)

        result = await export_chat_result(wrapped, chat_id, limit, max_chars_per_turn,
                                          include_metadata=include_metadata, metadata_loader=metadata,
                                          max_limit=max_limit)
        history_fence(owner)
        if result.ok and not result.meta.details.get("found"):
            return replace(result, meta=replace(result.meta, verification_status="not_observed"))
        return result
