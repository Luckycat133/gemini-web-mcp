"""Native Gemini Notebook reads and verified mutations."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from gemini_web_core.infrastructure.account_identity import current_account_key
from gemini_web_core.infrastructure.rpc_contracts import execute_contract, get_contract
from gemini_web_core.infrastructure.rpc_parsers import (
    parse_contract_body,
    parse_conversation_metadata,
    parse_native_notebook,
    parse_notebook_category,
    parse_rpc_envelope,
)
from gemini_web_core.services.history import clamp_int
from gemini_web_core.services.deadlines import await_before_deadline

from .notebook_evidence import (
    NotebookAccount,
    NotebookChatReadError,
    is_native_notebook_identity,
    is_notebook_identity,
    notebook_account_scope,
    verify_chat_rows,
    verify_project_catalog,
)

MAX_NOTEBOOK_READ_PAGES = 128
NOTEBOOK_READ_TIMEOUT = 30.0
NOTEBOOK_PAGINATION_TIMEOUT = 60.0
NOTEBOOK_MOVE_TIMEOUT = 35.0
NOTEBOOK_MAX_RESPONSE_CHARS = 8 * 1024 * 1024


async def _bounded_contract(account: NotebookAccount, client: Any, key: str, *,
                            timeout: float | None = None, **kwargs: Any) -> Any:
    async def issue() -> Any:
        account.check()
        return await execute_contract(client, key, retry_count=0, **kwargs)

    try:
        response = await await_before_deadline(issue(), timeout=NOTEBOOK_READ_TIMEOUT if timeout is None else timeout)
    except TimeoutError:
        account.check()
        raise NotebookChatReadError("deadline_exceeded") from None
    account.check()
    return response


def native_notebooks_payload(locale: str = "zh-CN") -> str:
    return get_contract("notebooks.list").build_payload(locale=locale)


def notebook_chats_payload(notebook_id: str, page_size: int, next_page_token: str | None = None) -> str:
    return get_contract("notebooks.chats").build_payload(
        notebook_id=notebook_id,
        page_size=page_size,
        next_page_token=next_page_token,
    )


def move_chat_to_notebook_payload(chat_id: str, notebook_id: str, project_type: int = 2) -> str:
    return get_contract("notebooks.move_chat").build_payload(
        chat_id=chat_id,
        notebook_id=notebook_id,
        project_type=project_type,
    )


async def fetch_native_notebooks(
    client: Any,
    locale: str = "zh-CN",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with notebook_account_scope() as account:
        return await _fetch_native_notebooks_bound(client, locale, account)


async def _fetch_native_notebooks_bound(client: Any, locale: str, account: NotebookAccount) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = get_contract("notebooks.list")
    response = await _bounded_contract(account, client, contract.key, locale=locale)
    envelope = parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
    if getattr(response, "status_code", None) != 200:
        raise NotebookChatReadError("http_error")
    if envelope.reject_code is not None:
        raise NotebookChatReadError("rejected")
    if not envelope.parsed or len(envelope.bodies) != 1:
        raise NotebookChatReadError("missing_envelope")
    bodies = envelope.bodies
    body = bodies[0]
    parsed = parse_contract_body(contract, body)
    if not parsed.ok:
        raise NotebookChatReadError(parsed.status)
    if not isinstance(parsed.value, dict):
        raise NotebookChatReadError("changed_shape")
    notebooks = verify_project_catalog(parsed.value.get("items"))
    categories = parsed.value.get("categories")
    if not isinstance(categories, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("label"), str) or "raw_type" in row
        for row in categories
    ):
        raise NotebookChatReadError("changed_shape")
    diagnostic = {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "parser_status": parsed.status,
        "observed": contract.observed,
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_entry_count": len(notebooks),
        "categories": categories,
        "client_language": getattr(client, "language", None),
        "client_build_label": getattr(client, "build_label", None),
    }
    return notebooks, diagnostic


async def fetch_notebook_chats(
    client: Any,
    notebook_id: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not is_native_notebook_identity(notebook_id):
        raise NotebookChatReadError("invalid_notebook_id")
    with notebook_account_scope() as account:
        return await _fetch_notebook_chats_bound(client, notebook_id, limit, offset, account)


async def _fetch_notebook_chats_bound(client: Any, notebook_id: str, limit: int, offset: int,
                                account: NotebookAccount) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    safe_limit = clamp_int(limit, default=20, minimum=1, maximum=100)
    safe_offset = clamp_int(offset, default=0, minimum=0, maximum=10000)
    target_count = safe_offset + safe_limit
    items, diagnostic = await _traverse_notebook_chats(
        client, notebook_id, account, target_count=target_count, page_size=min(max(target_count, 10), 100),
        max_pages=MAX_NOTEBOOK_READ_PAGES, partial_budget=False,
    )
    page = items[safe_offset : safe_offset + safe_limit]
    has_more = bool(diagnostic["has_remote_more"]) or safe_offset + len(page) < len(items)
    return page, {
        "total_count": len(items),
        "total_count_is_exact": not bool(diagnostic["has_remote_more"]),
        "count": len(page), "offset": safe_offset, "limit": safe_limit,
        "has_more": has_more, "next_offset": safe_offset + len(page) if has_more else None,
        "diagnostic": diagnostic,
    }


async def scan_notebook_chats(client: Any, notebook_id: str, *, max_items: int, page_size: int = 100,
                             max_pages: int = 50) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """One cursor walk for deep history discovery; no offset-prefix replay."""
    if not is_native_notebook_identity(notebook_id):
        raise NotebookChatReadError("invalid_notebook_id")
    with notebook_account_scope() as account:
        return await _traverse_notebook_chats(
            client, notebook_id, account, target_count=clamp_int(max_items, default=5000, minimum=1, maximum=10000),
            page_size=clamp_int(page_size, default=100, minimum=1, maximum=100),
            max_pages=min(MAX_NOTEBOOK_READ_PAGES, clamp_int(max_pages, default=50, minimum=1, maximum=200)),
            partial_budget=True,
        )


async def _traverse_notebook_chats(
    client: Any, notebook_id: str, account: NotebookAccount, *,
    target_count: int, page_size: int, max_pages: int, partial_budget: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = get_contract("notebooks.chats")
    items: list[dict[str, Any]] = []
    seen_chat_ids: set[str] = set()
    seen_page_tokens: set[str] = set()
    next_page_token: str | None = None
    response_length = 0
    pages: list[dict[str, Any]] = []
    parser_status = "empty"
    stopped_reason = "no_next_page_token"
    source_path = contract.source_path.format(notebook_slug=notebook_id.rsplit("/", 1)[-1])
    deadline = asyncio.get_running_loop().time() + NOTEBOOK_PAGINATION_TIMEOUT
    while len(items) < target_count:
        if len(pages) >= max_pages:
            if not partial_budget:
                raise NotebookChatReadError("page_budget_exhausted")
            stopped_reason = "max_pages"
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise NotebookChatReadError("deadline_exceeded")
        requested = min(page_size, target_count - len(items)) if partial_budget else page_size
        response = await _bounded_contract(
            account, client, contract.key, timeout=min(NOTEBOOK_READ_TIMEOUT, remaining),
            source_path=source_path, notebook_id=notebook_id, page_size=requested,
            next_page_token=next_page_token,
        )
        response_text = getattr(response, "text", "") or ""
        if not isinstance(response_text, str) or len(response_text) > NOTEBOOK_MAX_RESPONSE_CHARS:
            raise NotebookChatReadError("response_too_large")
        response_length += len(response_text)
        envelope = parse_rpc_envelope(response_text, contract.rpc_id)
        if envelope.reject_code is not None:
            raise NotebookChatReadError("rejected")
        if not envelope.parsed or len(envelope.bodies) != 1:
            raise NotebookChatReadError("missing_envelope")
        if getattr(response, "status_code", None) != 200:
            raise NotebookChatReadError("http_error")
        body = envelope.bodies[0]
        parsed = parse_contract_body(contract, body)
        if not parsed.ok or not isinstance(parsed.value, list):
            raise NotebookChatReadError(parsed.status)
        parser_status = parsed.status
        parsed_items = verify_chat_rows(parsed.value, notebook_id)
        if len(parsed_items) > requested:
            raise NotebookChatReadError("oversized_page")
        page_ids = [item["id"] for item in parsed_items]
        if any(chat_id in seen_chat_ids for chat_id in page_ids):
            raise NotebookChatReadError("duplicate_chat_id")
        token = body[1] if isinstance(body, list) and len(body) > 1 else None
        if token is not None and (not isinstance(token, str) or len(token) > 16384
                                  or any(not c.isprintable() or c.isspace() for c in token)):
            raise NotebookChatReadError("changed_shape")
        next_page_token = token or None
        if next_page_token and not parsed_items:
            raise NotebookChatReadError("incomplete_page")
        if next_page_token and next_page_token in seen_page_tokens:
            raise NotebookChatReadError("repeated_page_token")
        seen_chat_ids.update(page_ids)
        if next_page_token:
            seen_page_tokens.add(next_page_token)
        start = len(items)
        items.extend(parsed_items)
        pages.append({"offset": start, "count": len(parsed_items), "has_more": bool(next_page_token),
                      "next_offset": len(items) if next_page_token else None})
        if not next_page_token:
            stopped_reason = "no_next_page_token" if parsed_items else "empty_page"
            break
        if len(items) >= target_count:
            stopped_reason = "max_items"
    diagnostic = {
        "source_rpc": contract.rpc_id, "contract_key": contract.key, "parser_status": parser_status,
        "observed": contract.observed, "response_length": response_length, "page_count": len(pages),
        "fetched_count": len(items), "has_remote_more": bool(next_page_token),
        "next_page_token_present": bool(next_page_token), "coverage_complete": not bool(next_page_token),
        "stopped_reason": stopped_reason, "pages": pages, "max_pages": max_pages, "max_items": target_count,
    }
    return items, diagnostic


def find_notebook(
    notebooks: list[dict[str, Any]],
    notebook_id: str = "",
    notebook_title: str = "",
) -> dict[str, Any] | None:
    clean_id = notebook_id.strip()
    clean_title = notebook_title.strip()
    if clean_id:
        exact_id = [item for item in notebooks if item.get("id") == clean_id]
        return exact_id[0] if len(exact_id) == 1 else None
    if clean_title:
        exact = [item for item in notebooks if item.get("title") == clean_title]
        if len(exact) == 1:
            return exact[0]
        folded = clean_title.casefold()
        matches = [item for item in notebooks if str(item.get("title", "")).casefold() == folded]
        if len(matches) == 1:
            return matches[0]
    return None


FetchNotebooks = Callable[[Any, str], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]]
FetchChats = Callable[[Any, str, int, int], Awaitable[tuple[list[dict[str, Any]], dict[str, Any]]]]


async def move_chat_to_notebook(
    client: Any,
    *,
    chat_id: str,
    notebook_id: str = "",
    notebook_title: str = "",
    locale: str = "zh-CN",
    fetch_notebooks: FetchNotebooks = fetch_native_notebooks,
    fetch_chats: FetchChats = fetch_notebook_chats,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] = current_account_key,
) -> dict[str, Any]:
    """Move a chat and return explicit read-back verification evidence."""

    if not is_notebook_identity(chat_id) or (notebook_id and not is_native_notebook_identity(notebook_id)):
        raise NotebookChatReadError("invalid_notebook_move_identity")
    with notebook_account_scope(expected_account, account_key_provider) as account:
        return await _move_chat_to_notebook(
            client, chat_id, notebook_id, notebook_title, locale, fetch_notebooks, fetch_chats, account,
        )


async def _move_chat_to_notebook(
    client: Any, chat_id: str, notebook_id: str, notebook_title: str, locale: str,
    fetch_notebooks: FetchNotebooks, fetch_chats: FetchChats, account: NotebookAccount,
) -> dict[str, Any]:
    account.check()
    contract = get_contract("notebooks.move_chat")
    notebooks, list_diagnostic = await fetch_notebooks(client, locale)
    account.check()
    notebooks = verify_project_catalog(notebooks)
    notebook = find_notebook(notebooks, notebook_id, notebook_title)
    if notebook is None:
        return {
            "ok": False,
            "chat_id": chat_id,
            "notebook_id": notebook_id,
            "notebook_title": notebook_title,
            "available_titles": [item.get("title", "") for item in notebooks if item.get("title")],
            "verification_status": "target_not_found",
            "diagnostic": list_diagnostic,
        }

    # A conflicting project kind must never be used to mutate a different kind
    # of Gemini project. Older catalog rows omit these fields; only those rows
    # retain the already-observed Notebook default.
    if notebook.get("project_type") not in (None, 2) or notebook.get("project_subtype") not in (None, 1):
        raise NotebookChatReadError("target_not_notebook")
    target_id = notebook["id"]
    account.check()
    response = await _bounded_contract(
        account, client, contract.key, timeout=NOTEBOOK_MOVE_TIMEOUT,
        chat_id=chat_id, notebook_id=target_id, project_type=2,
    )
    account.check()
    envelope = parse_rpc_envelope(getattr(response, "text", "") or "", contract.rpc_id)
    status_code = getattr(response, "status_code", None)
    body_present = len(envelope.bodies) > 0
    parser_status = "missing_envelope"
    verification_status = "rpc_unconfirmed"
    accepted = False
    updated_entry = None
    can_read_back = False
    if status_code != 200:
        # The caller cannot infer delivery from an HTTP failure.
        verification_status = "move_unverified"
    elif envelope.reject_code is not None:
        parser_status = "rejected"
        verification_status = "rpc_rejected"
    elif envelope.parsed and len(envelope.bodies) == 1:
        parsed = parse_contract_body(contract, envelope.bodies[0])
        parser_status = parsed.status
        if parsed.status == "success":
            entry = parsed.value
            if (isinstance(entry, dict) and entry.get("id") == chat_id
                    and entry.get("project_id") in (None, "", target_id)
                    and entry.get("bot_id") in (None, "", target_id)):
                updated_entry = entry
                accepted = can_read_back = True
            else:
                verification_status = "rpc_identity_mismatch"
        elif parsed.status == "empty":
            # A valid but empty ack can establish no exact mutation receipt.
            # Independent membership can still be observed, not attributed.
            can_read_back = True
    verified = False
    verification: dict[str, Any] = {}
    verification_error = ""
    if can_read_back:
        try:
            account.check()
            verify_items, verification = await fetch_chats(client, target_id, 100, 0)
            account.check()
            verified = any(item["id"] == chat_id for item in verify_chat_rows(verify_items, target_id))
            if verified:
                verification_status = "verified" if accepted else "membership_observed_without_ack"
            else:
                verification_status = "read_back_not_observed"
        except PermissionError:
            raise
        except Exception as exc:
            account.check()
            verification_status = "read_back_error"
            verification_error = type(exc).__name__
    return {
        "ok": accepted and verified,
        "accepted": accepted,
        "chat_id": chat_id,
        "notebook": notebook,
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "status_code": status_code,
        "body_present": body_present,
        "parser_status": parser_status,
        "updated_entry": updated_entry,
        "verified_in_target_notebook": verified,
        "verification_status": verification_status,
        "verification_error": verification_error,
        "verification": verification,
    }


# Compatibility exports for older in-process imports.
_fetch_native_notebooks = fetch_native_notebooks
_fetch_notebook_chats = fetch_notebook_chats
_find_notebook = find_notebook
_native_notebooks_payload = native_notebooks_payload
_notebook_chats_payload = notebook_chats_payload
_move_chat_to_notebook_payload = move_chat_to_notebook_payload
_parse_native_notebook = parse_native_notebook
_parse_notebook_category = parse_notebook_category
_parse_conversation_metadata = parse_conversation_metadata
