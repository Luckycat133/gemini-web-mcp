"""History, account, scheduled-action, prompts, cookie, doctor, and cleanup bridges."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable, Literal, Optional, cast

from .adapters import domain_failure_text, domain_text
from .adapters.mcp_sdk import TextContent
from .client_wrapper import (
    get_cookie_from_browser,
    get_cookie_status,
    get_gemini_client,
    initialize_client,
    list_browser_cookie_profiles,
)
from .domain import DomainErrorCode, DomainResult
from .infrastructure.rpc_contracts import WEB_FEATURE_PROBES
from .infrastructure.rpc_parsers import extract_rpc_bodies as _default_extract_rpc_bodies
from .services.account import (
    execute_observed_rpc as _default_execute_observed_rpc,
    fetch_library_capability_entries,
    fetch_public_link_entries,
    fetch_tool_mode_entries,
    fetch_usage_probe_entries,
    get_probe as _default_get_probe,
    inspect_account_status_compat,
    parse_library_capability as _default_parse_library_capability,
    parse_public_link_entry as _default_parse_public_link_entry,
    parse_tool_mode_entry as _default_parse_tool_mode_entry,
    parse_usage_entry as _default_parse_usage_entry,
    probe_single_web_feature,
    summarize_rpc_response as _default_summarize_probe_response,
)
from .services.cleanup import (
    cleanup_test_artifacts_payload as _default_cleanup_payload,
    format_cleanup_markdown as _default_format_cleanup_markdown,
)
from .services.doctor import (
    doctor_payload as _default_doctor_payload,
    format_doctor_markdown as _default_format_doctor_markdown,
)
from .services.history import (
    _format_chat_export_markdown,
    account_read_scope,
    bind_account_read_client,
    check_account_read,
    delete_chat_result as _default_delete_chat_result,
    export_chat_result as _export_chat_result,
    list_chats_result as _list_chats_result,
    read_chat_result as _read_chat_result,
    search_chats_result as _search_chats_result,
)
from .services.manifest import (
    format_tool_manifest_markdown as _default_format_tool_manifest_markdown,
    format_web_capabilities_markdown as _default_format_web_capabilities_markdown,
    tool_manifest_payload as _default_tool_manifest_payload,
    web_capabilities_payload as _default_web_capabilities_payload,
)
from .services.notebooks import fetch_native_notebooks as _default_fetch_native_notebooks
from .services.scheduled import (
    create_daily_action as _create_daily_action_service,
    delete_action as _delete_scheduled_action_service,
    fetch_scheduled_registry as _default_fetch_scheduled_registry,
    fetch_scheduled_task_by_id as _default_fetch_scheduled_task_by_id,
    parse_scheduled_action_create_body as _default_parse_scheduled_create_body,
    parse_scheduled_action_task_entry as _default_parse_scheduled_task_entry,
    scheduled_daily_payload as _default_scheduled_daily_payload,
)
from .skill_session_bridge import (
    _account_changed_skill_text,
    _active_account_key,
    _error_text,
    _skill_sym,
    _truncate_text,
)


from ._skill_admin_account import *  # noqa: F401,F403


async def _history_list_text(client: Any, limit: int, offset: int) -> list[TextContent]:
    chats = client.list_chats() if hasattr(client, "list_chats") else []
    result = _list_chats_result(chats or [], limit, offset, max_limit=50)
    assert result.data is not None
    page = result.data["items"]
    if not page:
        return domain_text(result, "No chats", use_result_data=True)
    lines = [f"{i}. {item['title']} ({item['id']})" for i, item in enumerate(page, result.data["offset"] + 1)]
    if result.data["has_more"]:
        lines.append(f"next_offset={result.data['next_offset']}")
    return domain_text(result, "\n".join(lines), use_result_data=True)


async def _history_search_text(
    client: Any,
    query: Optional[str],
    limit: int,
    offset: int,
    scan_turns: bool,
) -> list[TextContent]:
    needle = (query or "").strip()
    if not needle or (scan_turns and not hasattr(client, "read_chat")):
        result = await _search_chats_result(
            client,
            [],
            needle,
            limit,
            offset,
            scan_turns=scan_turns,
        )
        return domain_text(result, "query required" if not needle else "read_chat unavailable")
    chats = client.list_chats() if hasattr(client, "list_chats") else []
    result = await _search_chats_result(
        client,
        chats or [],
        needle,
        limit,
        offset,
        scan_turns=scan_turns,
        turns_per_chat=min(max(limit, 1), 20),
        max_chars_per_turn=1000,
        max_limit=50,
    )
    assert result.data is not None
    lines = []
    for match in result.data["matches"]:
        lines.append(f"{match['title']} ({match['id']})")
        for snippet in match.get("snippets", [])[:3]:
            if snippet.get("error"):
                lines.append(f"  read error: {snippet['error']}")
            else:
                lines.append(
                    f"  turn {snippet.get('turn_index')} {snippet.get('role')}: "
                    f"{_truncate_text(snippet.get('text', ''), 240)}"
                )
    if result.data["has_more"]:
        lines.append(f"next_offset={result.data['next_offset']}")
    return domain_text(result, "\n".join(lines) if lines else "No matches", use_result_data=True)


async def _history_read_text(client: Any, chat_id: Optional[str], limit: int) -> list[TextContent]:
    result = await _read_chat_result(client, chat_id or "", limit, 2000, max_limit=50)
    if not result.ok:
        fallback = "chat_id required" if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value else "read_chat unavailable"
        return domain_text(result, fallback)
    assert result.data is not None
    if not result.data["turns"]:
        return domain_text(result, "No turns", use_result_data=True)
    lines = [f"{turn['role']}: {turn['text']}" for turn in result.data["turns"]]
    return domain_text(result, "\n\n".join(lines), use_result_data=True)


async def _history_export_text(client: Any, chat_id: Optional[str], limit: int) -> list[TextContent]:
    async def _load_export_metadata() -> list[object]:
        return list(client.list_chats() or []) if hasattr(client, "list_chats") else []

    result = await _export_chat_result(
        client,
        chat_id or "",
        limit,
        20000,
        metadata_loader=_load_export_metadata,
        max_limit=200,
    )
    if not result.ok:
        fallback = (
            "chat_id required"
            if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value
            else "read_chat unavailable"
        )
        return domain_text(result, fallback)
    assert result.data is not None
    if not result.meta.details.get("found"):
        return domain_text(result, f"No chat: {chat_id}", use_result_data=True)
    return domain_text(result, _format_chat_export_markdown(result.data), use_result_data=True)


async def _history_delete_text(client: Any, chat_id: Optional[str], *, expected_account: str | None = None) -> list[TextContent]:
    del_fn = _skill_sym("_delete_chat_result", _default_delete_chat_result)
    del_kwargs: dict[str, Any] = {"reconcile_owned_cleanup": True}
    if expected_account is not None:
        try:
            params = inspect.signature(del_fn).parameters
            if "expected_account" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                del_kwargs["expected_account"] = expected_account
        except (TypeError, ValueError):
            pass
    result = await del_fn(client, chat_id or "", **del_kwargs)
    if not result.ok:
        if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value:
            return domain_text(result, "chat_id required")
        if result.error_code == DomainErrorCode.CAPABILITY_UNAVAILABLE.value:
            return domain_text(result, "delete_chat unavailable")
        if result.data is None:
            return domain_text(result, domain_failure_text(result))
        status = result.data["verification"]["status"]
        if status == "still_present":
            return domain_text(result, f"Delete not verified: {result.data['chat_id']} is still present", use_result_data=True)
        return domain_text(
            result,
            f"Delete requested: {result.data['chat_id']} (read-back verification failed)",
            use_result_data=True,
        )
    assert result.data is not None
    text = (
        f"Deleted and verified absent: {result.data['chat_id']}"
        if result.data["deleted"] is True
        else f"Delete requested: {result.data['chat_id']} (not independently verified)"
    )
    return domain_text(result, text, use_result_data=True)


async def _history_dispatch(
    client: Any,
    action: str,
    chat_id: Optional[str],
    query: Optional[str],
    limit: int,
    offset: int,
    scan_turns: bool,
    *,
    expected_account: str | None = None,
) -> list[TextContent]:
    if action == "list":
        return await _history_list_text(client, limit, offset)
    if action == "search":
        return await _history_search_text(client, query, limit, offset, scan_turns)
    if action == "read":
        return await _history_read_text(client, chat_id, limit)
    if action == "export":
        return await _history_export_text(client, chat_id, limit)
    if action == "delete":
        return await _history_delete_text(client, chat_id, expected_account=expected_account)
    return [TextContent(type="text", text="Invalid action")]


async def history_bridge(
    *,
    action: Literal["list", "search", "read", "export", "delete"],
    chat_id: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 10,
    offset: int = 0,
    scan_turns: bool = False,
) -> list[TextContent]:
    if action in {"read", "export", "delete"} and not str(chat_id or "").strip():
        return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "chat_id is required."), "chat_id required")
    if action == "search" and not str(query or "").strip():
        return domain_text(DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query is required."), "query required")
    owner = _active_account_key()
    init_fn = _skill_sym("initialize_client", initialize_client)
    get_client_fn = _skill_sym("get_gemini_client", get_gemini_client)
    try:
        await init_fn()
        current_owner = _active_account_key()
        if not current_owner or (owner and owner != current_owner):
            return _account_changed_skill_text()
        owner = current_owner
        with account_read_scope(owner):
            client = bind_account_read_client(get_client_fn())
            output = await _history_dispatch(
                client, action, chat_id, query, limit, offset, scan_turns, expected_account=owner,
            )
            check_account_read()
            return output
    except PermissionError:
        return _account_changed_skill_text()
    except Exception as e:
        if owner and _active_account_key() != owner:
            return _account_changed_skill_text()
        return _error_text(e, "History")


async def prompts_bridge(
    *,
    action: Literal["list", "get", "create", "delete"],
    name: Optional[str] = None,
    content: Optional[str] = None,
    category: Optional[str] = None,
) -> list[TextContent]:
    try:
        get_prompts_fn = _skill_sym("get_prompts", None)
        assert callable(get_prompts_fn)
        mgr = get_prompts_fn()
        if action == "list":
            items = mgr.list_all()
            if not items:
                return [TextContent(type="text", text="No prompts")]
            return [TextContent(type="text", text="\n".join(f"{i}. {p['name']}" for i, p in enumerate(items, 1)))]
        if action == "get":
            if not name:
                return [TextContent(type="text", text="Name required")]
            prompt = mgr.get_by_name(name)
            return [TextContent(type="text", text=f"{prompt['name']}\n---\n{prompt['content']}" if prompt else "Not found")]
        if action == "create":
            if not name or not content:
                return [TextContent(type="text", text="Name and content required")]
            mgr.create(name, content, category or "general")
            return [TextContent(type="text", text=f"Created: {name}")]
        if action == "delete":
            if not name:
                return [TextContent(type="text", text="Name required")]
            return [TextContent(type="text", text=f"Deleted: {name}" if mgr.delete(name) else "Not found")]
        return [TextContent(type="text", text="Invalid action")]
    except Exception as e:
        return _error_text(e, "Prompts")


async def cookie_bridge(
    *,
    action: Literal["status", "get", "profiles"],
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    profile: str = "",
) -> list[TextContent]:
    try:
        if action == "status":
            status = _skill_sym("get_cookie_status", get_cookie_status)()
            return [TextContent(type="text", text=f"Cookie: {'OK' if status.get('has_cookie') else 'Missing'}")]
        if action == "profiles":
            profiles = _skill_sym("list_browser_cookie_profiles", list_browser_cookie_profiles)(browser, validate=True)
            lines = []
            for item in profiles:
                if item.get("error"):
                    error_code = f" [{item['error_code']}]" if item.get("error_code") else ""
                    lines.append(f"error: {item['error']}{error_code}")
                    continue
                available = "yes" if item.get("account_available") is True else "no"
                selected = "yes" if item.get("chrome_selected_profile") else "no"
                lines.append(
                    f"{item.get('profile', 'unknown')}: "
                    f"psid={'yes' if item.get('has_psid') else 'no'}, "
                    f"chrome_selected={selected}, "
                    f"account_available={available}, "
                    f"scheduled_registry_count={item.get('scheduled_registry_count', 'unvalidated')}"
                )
            return [TextContent(type="text", text="\n".join(lines) or "No profiles")]
        if action == "get":
            success = _skill_sym("get_cookie_from_browser", get_cookie_from_browser)(browser, profile=profile)
            suffix = f" {profile}" if profile else ""
            return [TextContent(type="text", text=f"Cookie{suffix}: {'Loaded' if success else 'Failed'}")]
        return [TextContent(type="text", text="Invalid action")]
    except Exception as e:
        return _error_text(e, "Cookie")


async def doctor_bridge(
    *,
    browser: Literal["chrome", "firefox", "edge"] = "chrome",
    validate_browser: bool = False,
) -> list[TextContent]:
    try:
        payload_fn = _skill_sym("_doctor_payload", _default_doctor_payload)
        format_fn = _skill_sym("_format_doctor_markdown", _default_format_doctor_markdown)
        payload = payload_fn(browser=browser, validate_browser=validate_browser)
        return [TextContent(type="text", text=cast(str, format_fn(payload)))]
    except Exception as e:
        return _error_text(e, "Doctor")


async def cleanup_bridge(
    *,
    markers: str = "codex-,Cleanup Verification Marker",
    target: Literal["all", "chats", "scheduled"] = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> list[TextContent]:
    initial_owner = _active_account_key() if not dry_run else None
    owner: str | None = None
    try:
        client = _skill_sym("get_gemini_client", get_gemini_client)()
        await _skill_sym("initialize_client", initialize_client)()
        if not dry_run:
            owner = _active_account_key()
            if not owner or (initial_owner and owner != initial_owner):
                return _account_changed_skill_text()
        payload_fn = _skill_sym("_cleanup_test_artifacts_payload", _default_cleanup_payload)
        format_fn = _skill_sym("_format_cleanup_markdown", _default_format_cleanup_markdown)
        kwargs: dict[str, Any] = {
            "markers": markers,
            "target": target,
            "dry_run": dry_run,
            "max_chats": max_chats,
            "scan_turns": scan_turns,
        }
        if not dry_run and owner is not None:
            try:
                params = inspect.signature(payload_fn).parameters
                if "expected_account" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    kwargs["expected_account"] = owner
            except (TypeError, ValueError):
                pass
        payload = await payload_fn(client, **kwargs)
        if not dry_run and owner and _active_account_key() != owner:
            return _account_changed_skill_text()
        return [TextContent(type="text", text=cast(str, format_fn(payload)))]
    except PermissionError:
        return _account_changed_skill_text()
    except Exception as e:
        if not dry_run and owner and _active_account_key() != owner:
            return _account_changed_skill_text()
        return _error_text(e, "Cleanup")
