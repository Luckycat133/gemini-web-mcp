"""Chat, history, account, and scheduled tool handlers for skill_server."""

import asyncio
from typing import Any, Awaitable, Callable, Literal, Optional

from .adapters import attach_domain_result, domain_failure_text, domain_text, exception_text
from .adapters.mcp_sdk import TextContent
from .domain import (
    DomainErrorCode,
    DomainResult,
)
from .services import (
    ChatRequest,
    CleanupStrategy,
    SessionMessageRequest,
)
from .tools.annotations import DESTRUCTIVE_REMOTE, MUTATES_REMOTE, READS_PRIVATE_REMOTE
from .skill_server_helpers import _s, _tool_if


import logging
from gemini_web_core.infrastructure.rpc_contracts import WEB_FEATURE_PROBES, RawRPCData as _RawRPCData
from .skill_server_helpers import (
    _error_text,
    _invalid_argument_result,
    _truncate_text,
)
logger = logging.getLogger(__name__)






@_tool_if("chat", annotations=MUTATES_REMOTE)
async def chat(
    message: str,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    image_path: Optional[str] = None,
    session_id: Optional[str] = None,
    retain_chat: Optional[bool] = None,
    delete_after_seconds: Optional[int] = None,
) -> list[TextContent]:
    """Chat with Gemini - supports images and sessions."""
    try:
        valid_image, safe_image_path, image_error = _s().validate_optional_image_path(image_path)
        if not valid_image:
            return domain_text(
                _invalid_argument_result(image_error or "Invalid image path."),
                f"Error: {image_error}",
            )

        files = (safe_image_path,) if safe_image_path else ()

        if session_id:
            result = await _s()._chat_service.send_session(
                SessionMessageRequest(
                    session_id=session_id,
                    message=message,
                    files=files,
                    learning_mode=learning_mode,
                    thinking_level=thinking_level,
                    prepare_client=True,
                    include_temporary=False,
                    fallback_empty_thinking_level=True,
                    cleanup_strategy=CleanupStrategy.RESPONSE_THEN_SESSION,
                    cleanup_source="skill_chat:session",
                    retain_chat=retain_chat,
                    delete_after_seconds=delete_after_seconds,
                )
            )
            if not result.ok or result.data is None:
                return domain_text(
                    result,
                    (f"SESSION_NOT_FOUND: Invalid session: {session_id}"
                     if result.error and result.error.code is DomainErrorCode.SESSION_NOT_FOUND else domain_failure_text(result)),
                )
        else:
            result = await _s()._chat_service.generate(
                ChatRequest(
                    message=message,
                    model=model,
                    thinking_level=thinking_level,
                    learning_mode=learning_mode,
                    files=files,
                    retain_chat=bool(retain_chat),
                    delete_after_seconds=delete_after_seconds,
                    cleanup_source="skill_chat",
                    include_gem_argument=False,
                    include_temporary_argument=False,
                )
            )

        if not result.ok or result.data is None:
            return domain_text(result, domain_failure_text(result))

        return attach_domain_result(
            _s()._format_response(result.data.response),
            result,
            data=(
                {
                    "session_id": session_id,
                    "model": result.data.requested_model,
                    "lifecycle": result.data.lifecycle,
                }
                if session_id
                else {
                    "model": result.data.normalized_model,
                    "resolved_model": result.data.effective_model,
                    "lifecycle": result.data.lifecycle,
                }
            ),
        )

    except Exception as e:
        return exception_text(
            e,
            logger=logger,
            operation="chat",
            preserve_message=True,
        )


async def _history_list_text(client: object, limit: int, offset: int) -> list[TextContent]:
    chats = client.list_chats() if hasattr(client, "list_chats") else []
    chats = chats or []
    result = _s()._list_chats_result(chats, limit, offset, max_limit=50)
    assert result.data is not None
    page = result.data["items"]
    if not page:
        return domain_text(result, "No chats", use_result_data=True)
    lines = []
    for i, item in enumerate(page, result.data["offset"] + 1):
        lines.append(f"{i}. {item['title']} ({item['id']})")
    if result.data["has_more"]:
        lines.append(f"next_offset={result.data['next_offset']}")
    return domain_text(result, "\n".join(lines), use_result_data=True)


async def _history_search_text(
    client: object,
    query: Optional[str],
    limit: int,
    offset: int,
    scan_turns: bool,
) -> list[TextContent]:
    needle = (query or "").strip()
    if not needle or (scan_turns and not hasattr(client, "read_chat")):
        result = await _s()._search_chats_result(
            client,
            [],
            needle,
            limit,
            offset,
            scan_turns=scan_turns,
        )
        fallback = "query required" if not needle else "read_chat unavailable"
        return domain_text(result, fallback)
    chats = client.list_chats() if hasattr(client, "list_chats") else []
    chats = chats or []
    result = await _s()._search_chats_result(
        client,
        chats,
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


async def _history_read_text(client: object, chat_id: Optional[str], limit: int) -> list[TextContent]:
    result = await _s()._read_chat_result(client, chat_id or "", limit, 2000, max_limit=50)
    if not result.ok:
        if result.error_code == DomainErrorCode.INVALID_ARGUMENT.value:
            return domain_text(result, "chat_id required")
        return domain_text(result, "read_chat unavailable")
    assert result.data is not None
    if not result.data["turns"]:
        return domain_text(result, "No turns", use_result_data=True)
    lines = [f"{turn['role']}: {turn['text']}" for turn in result.data["turns"]]
    return domain_text(result, "\n\n".join(lines), use_result_data=True)


async def _history_export_text(client: object, chat_id: Optional[str], limit: int) -> list[TextContent]:
    async def _load_export_metadata() -> list[object]:
        if not hasattr(client, "list_chats"):
            return []
        return list(client.list_chats() or [])

    result = await _s()._export_chat_result(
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
    return domain_text(
        result,
        _s()._format_chat_export_markdown(result.data),
        use_result_data=True,
    )


async def _history_delete_text(client: object, chat_id: Optional[str]) -> list[TextContent]:
    result = await _s()._delete_chat_result(client, chat_id or "", reconcile_owned_cleanup=True)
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
    if result.data["deleted"] is True:
        text = f"Deleted and verified absent: {result.data['chat_id']}"
    else:
        text = f"Delete requested: {result.data['chat_id']} (not independently verified)"
    return domain_text(result, text, use_result_data=True)


@_tool_if("history", annotations=DESTRUCTIVE_REMOTE)
async def history(
    action: Literal["list", "search", "read", "export", "delete"],
    chat_id: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 10,
    offset: int = 0,
    scan_turns: bool = False,
) -> list[TextContent]:
    """Manage remote Gemini Web chat history."""
    if action in {"read", "export", "delete"} and not str(chat_id or "").strip():
        result: DomainResult[Any] = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "chat_id is required.")
        return domain_text(result, "chat_id required")
    if action == "search" and not str(query or "").strip():
        result = DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, "query is required.")
        return domain_text(result, "query required")
    owner = _s().current_account_key()
    try:
        await _s().initialize_client()
        current_owner = _s().current_account_key()
        if not current_owner or (owner and owner != current_owner):
            result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
            return domain_text(result, "Gemini account changed or is unavailable.")
        owner = current_owner
        with _s().account_read_scope(owner):
            client = _s().bind_account_read_client(_s().get_gemini_client())
            output = await _history_dispatch(client, action, chat_id, query, limit, offset, scan_turns)
            _s().check_account_read()
            return output
    except PermissionError:
        result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
        return domain_text(result, "Gemini account changed or is unavailable.")
    except Exception as e:
        if owner and _s().current_account_key() != owner:
            result = DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, "Gemini account changed or is unavailable.")
            return domain_text(result, "Gemini account changed or is unavailable.")
        return _error_text(e, "History")


async def _history_dispatch(client: object, action: str, chat_id: Optional[str], query: Optional[str],
                            limit: int, offset: int, scan_turns: bool) -> list[TextContent]:
        if action == "list":
            return await _history_list_text(client, limit, offset)
        if action == "search":
            return await _history_search_text(client, query, limit, offset, scan_turns)
        if action == "read":
            return await _history_read_text(client, chat_id, limit)
        if action == "export":
            return await _history_export_text(client, chat_id, limit)
        if action == "delete":
            return await _history_delete_text(client, chat_id)

        return [TextContent(type="text", text="Invalid action")]



async def _account_capabilities() -> list[TextContent]:
    return [
        TextContent(
            type="text",
            text=_s()._format_web_capabilities_markdown(_s()._web_capabilities_payload()),
        )
    ]


async def _account_manifest() -> list[TextContent]:
    return [
        TextContent(
            type="text",
            text=_s()._format_tool_manifest_markdown(_s()._tool_manifest_payload("all")),
        )
    ]


async def _account_models(client: Any) -> list[TextContent]:
    models = client.list_models() if hasattr(client, "list_models") else []
    if not models:
        return [TextContent(type="text", text="No models")]
    lines = []
    for model in models:
        display = getattr(model, "display_name", "") or "Unnamed"
        name = getattr(model, "model_name", "") or "unknown"
        available = "available" if getattr(model, "is_available", True) else "unavailable"
        lines.append(f"{display}: {name} ({available})")
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_features(client: Any) -> list[TextContent]:
    if not hasattr(client, "_batch_execute"):
        return [TextContent(type="text", text="feature probes unavailable")]

    async def _probe_one(probe: dict[str, str]) -> str:
        try:
            response = await client._batch_execute(
                [_RawRPCData(probe["rpcid"], probe["payload"])],
                source_path=probe["source_path"],
                close_on_error=False,
            )
            summary = _s()._summarize_probe_response(response.text, probe["rpcid"])
            ok = response.status_code == 200 and summary.get("reject_code") is None
            status = "ok" if ok else f"reject={summary.get('reject_code')}"
            return f"{probe['surface']}.{probe['name']}: {status}"
        except Exception as e:
            return f"{probe['surface']}.{probe['name']}: {type(e).__name__}"

    # Probe concurrently; gather preserves the WEB_FEATURE_PROBES order.
    lines = await asyncio.gather(*(_probe_one(probe) for probe in WEB_FEATURE_PROBES))
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_links(client: Any) -> list[TextContent]:
    probe = _s()._get_probe("sharing", "public_links_index")
    response = await _s()._execute_observed_rpc(client, probe)
    bodies = _s()._extract_rpc_bodies(response.text, probe["rpcid"])
    entries = bodies[0] if bodies and isinstance(bodies[0], list) else []
    links = [_s()._parse_public_link_entry(item) for item in entries[:20]]
    if not links:
        return [TextContent(type="text", text="No public links")]
    lines = [
        f"{item.get('title') or '(untitled)'} ({item.get('id', '')}) {item.get('url', '')}".strip()
        for item in links
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_usage(client: Any) -> list[TextContent]:
    async def _probe_one(probe_name: str) -> list[str]:
        probe = _s()._get_probe("usage", probe_name)
        response = await _s()._execute_observed_rpc(client, probe)
        bodies = _s()._extract_rpc_bodies(response.text, probe["rpcid"])
        entries: list[dict[str, Any]] = []
        if bodies and isinstance(bodies[0], list) and bodies[0]:
            first = bodies[0][0]
            if isinstance(first, list):
                entries = [_s()._parse_usage_entry(item) for item in first]
        return [
            f"{probe_name}: key={item.get('key')} limit={item.get('limit_value')} "
            f"remaining={item.get('remaining_value')}"
            for item in entries
        ]

    # Probe concurrently; gather preserves the ("usage_quota", "usage_model_state") order.
    per_probe_lines = await asyncio.gather(
        *(_probe_one(name) for name in ("usage_quota", "usage_model_state"))
    )
    lines: list[str] = []
    for chunk in per_probe_lines:
        lines.extend(chunk)
    return [TextContent(type="text", text="\n".join(lines) or "No usage entries")]


async def _account_library(client: Any) -> list[TextContent]:
    probe = _s()._get_probe("library", "library_locale_capabilities")
    response = await _s()._execute_observed_rpc(client, probe)
    bodies = _s()._extract_rpc_bodies(response.text, probe["rpcid"])
    entries = []
    if bodies and isinstance(bodies[0], list) and bodies[0]:
        first = bodies[0][0]
        if isinstance(first, list):
            entries = [_s()._parse_library_capability(item) for item in first]
    if not entries:
        return [TextContent(type="text", text="No library capabilities")]
    lines = [
        f"{item.get('name') or ', '.join(item.get('aliases', []))}: {item.get('description', '')}".strip()
        for item in entries
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_notebooks(client: Any) -> list[TextContent]:
    notebooks, _diagnostic = await _s()._fetch_native_notebooks(client)
    if not notebooks:
        return [TextContent(type="text", text="No native Gemini notebooks")]
    lines = [
        f"{item.get('title') or '(untitled)'} ({item.get('id', '')}) sources={item.get('source_count', 0)}".strip()
        for item in notebooks[:30]
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_scheduled(client: Any) -> list[TextContent]:
    probe = _s()._get_probe("scheduled", "scheduled_actions_registry")
    response = await _s()._execute_observed_rpc(client, probe)
    bodies = _s()._extract_rpc_bodies(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    entries = [_s()._parse_scheduled_action_task_entry(item, 500) for item in raw_entries[:20]]
    lines = []
    for item in entries:
        label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
        lines.append(f"{item.get('title') or '(untitled)'} ({item.get('id', '')}){label}".strip())
    return [TextContent(type="text", text="\n".join(lines) or "No scheduled actions")]


async def _account_modes(client: Any) -> list[TextContent]:
    probe = _s()._get_probe("tool_modes", "tool_mode_status")
    response = await _s()._execute_observed_rpc(client, probe)
    bodies = _s()._extract_rpc_bodies(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    entries = []
    if isinstance(body, list) and len(body) > 1 and isinstance(body[1], list):
        entries = [_s()._parse_tool_mode_entry(item) for item in body[1]]
    if not entries:
        return [TextContent(type="text", text="No mode status entries")]
    lines = [
        f"mode_id={item.get('mode_id')} available={item.get('available')} "
        f"quota={item.get('quota_value')} state={item.get('state')}"
        for item in entries
    ]
    return [TextContent(type="text", text="\n".join(lines))]


async def _account_status(client: Any) -> list[TextContent]:
    from .services.account import inspect_account_status_compat

    status = await inspect_account_status_compat(client)
    if status is None:
        return [TextContent(type="text", text="account inspection unavailable")]
    summary = status.get("summary", {})
    if not summary:
        return [TextContent(type="text", text="Account status loaded")]
    lines = [f"{key}: {value}" for key, value in summary.items()]
    return [TextContent(type="text", text="\n".join(lines))]


# Auth-free actions (no client initialization needed).
_ACCOUNT_AUTH_FREE_ACTIONS: dict[str, Callable[[], Awaitable[list[TextContent]]]] = {
    "capabilities": _account_capabilities,
    "manifest": _account_manifest,
}

# Client-based actions; unknown action falls back to status.
_ACCOUNT_CLIENT_ACTIONS: dict[str, Callable[[Any], Awaitable[list[TextContent]]]] = {
    "models": _account_models,
    "features": _account_features,
    "links": _account_links,
    "usage": _account_usage,
    "library": _account_library,
    "notebooks": _account_notebooks,
    "scheduled": _account_scheduled,
    "modes": _account_modes,
    "status": _account_status,
}


@_tool_if("account", annotations=READS_PRIVATE_REMOTE)

async def account(
    action: Literal[
        "status",
        "models",
        "manifest",
        "capabilities",
        "features",
        "links",
        "usage",
        "library",
        "notebooks",
        "scheduled",
        "modes",
    ] = "status",
) -> list[TextContent]:
    """Inspect Gemini account status and available models."""
    try:
        auth_free_handler = _ACCOUNT_AUTH_FREE_ACTIONS.get(action)
        if auth_free_handler is not None:
            return await auth_free_handler()

        client = _s().get_gemini_client()
        await _s().initialize_client()
        handler = _ACCOUNT_CLIENT_ACTIONS.get(action, _account_status)
        return await handler(client)
    except Exception as e:
        return _error_text(e, "Account")


async def _scheduled_list(client: Any) -> list[TextContent]:
    entries, diagnostic = await _s()._fetch_scheduled_registry(client, 500)
    lines: list[str] = []
    for item in entries[:20]:
        label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
        lines.append(f"{item.get('title') or '(untitled)'} ({item.get('id', '')}){label}".strip())
    if not lines and diagnostic.get("empty_hint"):
        lines.append("No scheduled actions")
        lines.append(f"Diagnostic: {diagnostic['empty_hint']}")
    return [TextContent(type="text", text="\n".join(lines) or "No scheduled actions")]


async def _scheduled_get(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    item, diagnostic = await _s()._fetch_scheduled_task_by_id(client, clean_id, 500)
    if not item:
        status = "not_found_or_wrong_account"
        if diagnostic.get("matched_task") is False:
            status = "not_readable_by_id"
        return [TextContent(type="text", text=f"Get: {clean_id} ({status})")]
    enabled = item.get("enabled")
    enabled_text = "enabled" if enabled is True else "disabled" if enabled is False else "unknown"
    state = f" state={item.get('task_state')}" if item.get("task_state") else ""
    title = item.get("title") or "(untitled)"
    label = f" {item.get('schedule_label')}" if item.get("schedule_label") else ""
    return [TextContent(type="text", text=f"Get: {title} ({item.get('id', clean_id)}) [{enabled_text}{state}]{label}")]


async def _scheduled_create(
    client: Any,
    title: str,
    instructions: str,
    hour: int,
    timezone_name: str,
) -> list[TextContent]:
    clean_title = title.strip()
    clean_instructions = instructions.strip()
    clean_timezone = timezone_name.strip()
    if not clean_title:
        return [TextContent(type="text", text="title required")]
    if not clean_instructions:
        return [TextContent(type="text", text="instructions required")]
    if hour < 0 or hour > 23:
        return [TextContent(type="text", text="hour must be 0..23")]
    result = await _s()._create_daily_action_service(
        client,
        title=clean_title,
        instructions=clean_instructions,
        hour=hour,
        timezone_name=clean_timezone or "Asia/Shanghai",
        locale="zh-CN",
        max_chars=200,
        fetch_registry=_s()._fetch_scheduled_registry,
        fetch_by_id=_s()._fetch_scheduled_task_by_id,
        extract_bodies=_s()._extract_rpc_bodies,
        parse_create=_s()._parse_scheduled_action_create_body,
        payload_builder=_s()._scheduled_daily_payload,
    )
    created_id = result.get("id", "")
    visible = bool(result.get("visible_in_registry"))
    verification_status = result.get("verification_status", "not_attempted")
    suffix = "" if visible else f" ({verification_status}; verify account context)"
    return [TextContent(type="text", text=f"Created: {created_id or clean_title}{suffix}")]


async def _scheduled_delete(client: Any, action_id: str) -> list[TextContent]:
    clean_id = action_id.strip()
    if not clean_id:
        return [TextContent(type="text", text="action_id required")]
    result = await _s()._delete_scheduled_action_service(
        client,
        action_id=clean_id,
        max_chars=200,
        fetch_registry=_s()._fetch_scheduled_registry,
        fetch_by_id=_s()._fetch_scheduled_task_by_id,
        extract_bodies=_s()._extract_rpc_bodies,
    )
    verification_status = result.get("verification_status", "not_attempted")
    return [TextContent(type="text", text=f"Delete requested: {clean_id} ({verification_status})")]


@_tool_if("scheduled", annotations=DESTRUCTIVE_REMOTE)
async def scheduled(
    action: Literal["list", "get", "create", "delete"] = "list",
    title: str = "",
    instructions: str = "",
    action_id: str = "",
    hour: int = 9,
    timezone_name: str = "Asia/Shanghai",
) -> list[TextContent]:
    """List, get by id, create daily, or delete Gemini Web scheduled actions."""
    try:
        client = _s().get_gemini_client()
        await _s().initialize_client()
        if not hasattr(client, "_batch_execute"):
            return [TextContent(type="text", text="scheduled actions unavailable")]

        if action == "list":
            return await _scheduled_list(client)
        if action == "get":
            return await _scheduled_get(client, action_id)
        if action == "create":
            return await _scheduled_create(client, title, instructions, hour, timezone_name)
        if action == "delete":
            return await _scheduled_delete(client, action_id)
        return [TextContent(type="text", text="Invalid action")]
    except Exception as e:
        return _error_text(e, "Scheduled action")


