"""Account-bound, evidence-preserving native history catalog traversal.

Wire layouts and DTO parsing remain in gemini-web-core. This application
module owns read budgets, cursor/identity consistency, and coverage metadata.
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope
from gemini_web_core.services.deadlines import await_before_deadline
from gemini_web_core.services.history import account_read_scope, check_account_read, clamp_int

HISTORY_RPC_TIMEOUT = 30.0
HISTORY_SOURCE_TIMEOUT = 90.0
HISTORY_MAX_RESPONSE_CHARS = 8 * 1024 * 1024
UI_HISTORY_FILTERS = (
    {"name": "ui_recent", "filter": [False, None, True]},
    {"name": "ui_pinned", "filter": [True, None, True]},
)


class HistoryReadError(RuntimeError):
    """A private history read did not establish verified evidence."""

    def __init__(self, status: str):
        self.status = status
        super().__init__(f"History evidence unavailable: {status}")


def is_history_identity(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 256
            and all(char.isprintable() and not char.isspace() for char in value))


def history_fence(owner: str) -> None:
    check_account_read()
    if not owner or current_account_key() != owner:
        raise PermissionError("Gemini account changed or is unavailable.")


@contextmanager
def history_scope() -> Iterator[str]:
    # Never recapture an account after a previously bound scope changed.
    check_account_read()
    owner = current_account_key()
    if not owner:
        raise PermissionError("Gemini account changed or is unavailable.")
    with account_read_scope(owner):
        try:
            yield owner
        except Exception:
            history_fence(owner)
            raise
        history_fence(owner)


def _valid_timestamp(value: Any) -> bool:
    if value is None:
        return True
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and 0 <= value <= 253402300799
    except (OverflowError, TypeError):
        return False


def _time(value: int | float | None) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if value else ""


def _field(row: object, key: str, default: Any = None) -> Any:
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def verified_history_row(row: object, *, remy: bool = False) -> dict[str, Any]:
    """Project strictly typed metadata; never pass arbitrary private fields through."""
    identity, cid = _field(row, "id"), _field(row, "cid")
    if identity is None:
        identity = cid
    if not is_history_identity(identity) or (cid is not None and cid != identity):
        raise HistoryReadError("invalid_chat_identity")
    title = _field(row, "title", "")
    pinned = _field(row, "is_pinned", False)
    timestamp = _field(row, "timestamp")
    if not isinstance(title, str) or type(pinned) is not bool or not _valid_timestamp(timestamp):
        raise HistoryReadError("changed_shape")
    try:
        title.encode("utf-8", errors="strict")
    except UnicodeError:
        raise HistoryReadError("changed_shape") from None
    observed_time = _field(row, "time", "")
    if observed_time is None:
        observed_time = ""
    if not isinstance(observed_time, str):
        raise HistoryReadError("changed_shape")
    if not timestamp and observed_time:
        try:
            datetime.strptime(observed_time, "%Y-%m-%d %H:%M:%S UTC")
        except ValueError:
            raise HistoryReadError("changed_shape") from None
    result: dict[str, Any] = {"id": identity, "title": title, "is_pinned": pinned,
                              "timestamp": timestamp, "time": _time(timestamp) or observed_time}
    for field in ("project_id", "bot_id"):
        value = _field(row, field)
        if value is not None:
            if value != "" and not is_history_identity(value):
                raise HistoryReadError("changed_shape")
            result[field] = value
    field_count = _field(row, "field_count")
    if field_count is not None:
        if type(field_count) is not int or field_count < 0:
            raise HistoryReadError("changed_shape")
        result["field_count"] = field_count
    if remy:
        result["metadata_kind"] = "goal_reference"
        for field in ("description", "channel"):
            observed = _field(row, field)
            if observed is not None:
                if not isinstance(observed, str):
                    raise HistoryReadError("changed_shape")
                result[field] = observed
        status = _field(row, "status")
        if status is not None:
            if not isinstance(status, str) and type(status) is not int:
                raise HistoryReadError("changed_shape")
            result["status"] = status
        for key in ("created", "updated"):
            observed = _field(row, f"{key}_timestamp")
            if not _valid_timestamp(observed):
                raise HistoryReadError("changed_shape")
            result[f"{key}_timestamp"] = observed
            result[f"{key}_time"] = _time(observed)
    return result


def verified_history_rows(rows: Any, *, remy: bool = False, unique: bool = True) -> list[dict[str, Any]]:
    if not isinstance(rows, (list, tuple)):
        raise HistoryReadError("changed_shape")
    values = [verified_history_row(row, remy=remy) for row in rows]
    if unique and len({row["id"] for row in values}) != len(values):
        raise HistoryReadError("duplicate_chat_identity")
    return values


async def _page_rpc(client: Any, owner: str, key: str, *, timeout: float, **arguments: Any) -> Any:
    async def issue() -> Any:
        history_fence(owner)
        return await execute_contract(client, key, retry_count=0, **arguments)
    try:
        response = await await_before_deadline(issue(), timeout=timeout)
    except TimeoutError:
        history_fence(owner)
        raise HistoryReadError("deadline_exceeded") from None
    history_fence(owner)
    return response


async def fetch_history_source(client: Any, source_name: str, filter_payload: list[Any] | None, *,
                               max_items: int, page_size: int = 100, max_pages: int = 50,
                               remy: bool = False) -> dict[str, Any]:
    key = "history.remy_goals" if remy else "history.page"
    contract = get_contract(key)
    size = clamp_int(page_size, default=100, minimum=1, maximum=100)
    page_budget = clamp_int(max_pages, default=50, minimum=1, maximum=200)
    item_budget = clamp_int(max_items, default=5000, minimum=1, maximum=10000)
    items: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    tokens: set[str] = set()
    next_token: str | None = None
    pages: list[dict[str, Any]] = []
    response_length = 0
    overlap = False
    omitted = False
    stopped_reason = "max_pages"
    complete = False
    with history_scope() as owner:
        deadline = asyncio.get_running_loop().time() + HISTORY_SOURCE_TIMEOUT
        for index in range(page_budget):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise HistoryReadError("deadline_exceeded")
            arguments: dict[str, Any] = {"page_size": size, "next_page_token": next_token}
            if not remy:
                arguments["filter_payload"] = filter_payload
            response = await _page_rpc(client, owner, key, timeout=min(remaining, HISTORY_RPC_TIMEOUT), **arguments)
            text = getattr(response, "text", None)
            if getattr(response, "status_code", None) != 200:
                raise HistoryReadError("http_error")
            if not isinstance(text, str):
                raise HistoryReadError("missing_envelope")
            if len(text) > HISTORY_MAX_RESPONSE_CHARS:
                raise HistoryReadError("response_too_large")
            response_length += len(text)
            envelope = parse_rpc_envelope(text, contract.rpc_id)
            if envelope.reject_code is not None:
                raise HistoryReadError("rpc_rejected")
            if not envelope.parsed or len(envelope.bodies) != 1:
                raise HistoryReadError("missing_envelope")
            body = envelope.bodies[0]
            try:
                parsed = parse_contract_body(contract, body)
            except Exception:
                raise HistoryReadError("changed_shape") from None
            if not parsed.ok or not isinstance(parsed.value, list):
                raise HistoryReadError(parsed.status if not parsed.ok else "changed_shape")
            rows = verified_history_rows(parsed.value, remy=remy, unique=False)
            if len(rows) > size:
                raise HistoryReadError("oversized_page")
            token = body[1] if isinstance(body, list) and len(body) > 1 else None
            if token is not None and (not isinstance(token, str) or len(token) > 16384
                                      or any(not c.isprintable() or c.isspace() for c in token)):
                raise HistoryReadError("invalid_page_token")
            next_token = token or None
            if next_token and not rows:
                raise HistoryReadError("incomplete_page")
            if next_token and next_token in tokens:
                raise HistoryReadError("repeated_page_token")
            if next_token:
                tokens.add(next_token)
            new_count = 0
            for row in rows:
                identity = row["id"]
                previous = seen.get(identity)
                if previous is not None:
                    overlap = True
                    if previous != row:
                        raise HistoryReadError("conflicting_page_identity")
                    continue
                seen[identity] = row
                if len(items) >= item_budget:
                    omitted = True
                    continue
                items.append({**row, "history_source": source_name})
                new_count += 1
            page: dict[str, Any] = {"page": index + 1, "raw_count": len(rows), "new_unique_count": new_count,
                                    "unique_so_far": len(items), "next_page_token_present": bool(next_token),
                                    "response_length": len(text)}
            # Diagnostics describe coverage without returning titles or IDs
            # from pages outside the caller's requested result window.
            pages.append(page)
            if omitted or (len(items) >= item_budget and next_token):
                stopped_reason = "max_items"
                break
            if not rows:
                stopped_reason = "empty_page"
                complete = not overlap
                break
            if not next_token:
                stopped_reason = "no_next_page_token"
                complete = not overlap
                break
            if new_count == 0:
                stopped_reason = "no_new_unique_items"
                break
        history_fence(owner)
    diagnostic: dict[str, Any] = {
        "source_rpc": contract.rpc_id, "contract_key": contract.key, "observed": contract.observed,
        "page_size": size, "max_pages": page_budget, "max_items": item_budget, "page_count": len(pages),
        "fetched_count": len(items), "response_length": response_length, "next_page_token_present": bool(next_token),
        "stopped_reason": stopped_reason, "pages": pages, "coverage_complete": complete,
        "has_remote_more": not complete, "overlap_observed": overlap, "rows_omitted": omitted,
    }
    block: dict[str, Any] = {"name": source_name, "rpcid": contract.rpc_id, "items": items, "diagnostic": diagnostic}
    if not remy:
        diagnostic.update(filter_name=source_name, filter_payload=filter_payload)
        block["filter_payload"] = filter_payload
    return block


async def fetch_conversation_sources(client: Any, filters: tuple[dict[str, Any], ...] = UI_HISTORY_FILTERS,
                                     max_items_per_source: int = 5000, page_size: int = 100,
                                     max_pages_per_source: int = 50) -> list[dict[str, Any]]:
    with history_scope():
        return [
            await fetch_history_source(client, source["name"], list(source["filter"]), max_items=max_items_per_source,
                                       page_size=page_size, max_pages=max_pages_per_source)
            for source in filters
        ]


def merge_history_sources(blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Equal IDs can enrich missing fields; contradictory identities stay unknown."""
    records: dict[str, dict[str, Any]] = {}
    memberships: dict[str, set[str]] = {}
    observed_sources: set[str] = set()
    for block in blocks:
        name = block.get("name")
        if not isinstance(name, str) or not name:
            raise HistoryReadError("invalid_history_source")
        try:
            name.encode("utf-8", errors="strict")
        except UnicodeError:
            raise HistoryReadError("invalid_history_source") from None
        if name in observed_sources:
            raise HistoryReadError("duplicate_history_source")
        observed_sources.add(name)
        rows = block.get("items")
        remy = name == "remy_goals"
        for row in verified_history_rows(rows, remy=remy):
            identity = row["id"]
            memberships.setdefault(identity, set()).add(name)
            row["history_source"] = name
            row["metadata_kind"] = "goal_reference" if remy else "conversation"
            current = records.get(identity)
            if current is None or (current["metadata_kind"] == "goal_reference" and not remy):
                records[identity] = row
                continue
            if remy and current["metadata_kind"] == "conversation":
                continue
            conflicts = set(current.get("metadata_conflicts", []))
            for field in ("project_id", "bot_id"):
                old, new = current.get(field), row.get(field)
                if field in conflicts:
                    continue
                if old and new and old != new:
                    current[field] = ""
                    conflicts.add(field)
                elif not old and new:
                    current[field] = new
            if current["title"] and row["title"] and current["title"] != row["title"]:
                conflicts.add("title")
            elif not current["title"]:
                current["title"] = row["title"]
            if current["is_pinned"] != row["is_pinned"]:
                conflicts.add("is_pinned")
            old_ts, new_ts = current["timestamp"], row["timestamp"]
            if old_ts is not None and new_ts is not None and old_ts != new_ts:
                conflicts.add("timestamp")
            if new_ts is not None and (old_ts is None or new_ts > old_ts):
                current["timestamp"], current["time"] = new_ts, row["time"]
            if conflicts:
                current["metadata_conflicts"] = sorted(conflicts)
    sources = {identity: sorted(names) for identity, names in memberships.items()}
    for identity, row in records.items():
        row["sources"] = sources[identity]
    return sorted(records.values(), key=lambda row: (row["timestamp"] or 0, row["id"]), reverse=True), sources


FetchSources = Callable[..., Awaitable[list[dict[str, Any]]]]


async def fetch_recent_history(client: Any, target_count: int, *, fetch_sources: FetchSources = fetch_conversation_sources,
                               filters: tuple[dict[str, Any], ...] = UI_HISTORY_FILTERS) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    target = clamp_int(target_count, default=50, minimum=1, maximum=5050)
    with history_scope():
        blocks = await fetch_sources(client, filters, max_items_per_source=target,
                                     page_size=min(max(target, 10), 100), max_pages_per_source=100)
        rows, _memberships = merge_history_sources(blocks)
    contract = get_contract("history.page")
    pinned: dict[str, Any] = next((block["diagnostic"] for block in blocks if block["name"] == "ui_pinned"), {})
    recent: dict[str, Any] = next((block["diagnostic"] for block in blocks if block["name"] == "ui_recent"), {})
    partial = any(not diag or diag.get("coverage_complete") is False
                  or diag.get("has_remote_more") or diag.get("next_page_token_present")
                  or diag.get("stopped_reason") in {"max_items", "max_pages", "no_new_unique_items"}
                  for diag in (pinned, recent))
    conflicts = sum(bool(row.get("metadata_conflicts")) for row in rows)
    return rows, {"source_rpc": contract.rpc_id, "contract_key": contract.key, "observed": contract.observed,
                  "target_count_per_bucket": target, "pinned": pinned, "recent": recent,
                  "fetched_count": len(rows), "has_remote_more": partial, "coverage_scope": "ui_recent_and_pinned",
                  "coverage_complete": not partial and conflicts == 0, "metadata_conflict_count": conflicts}
