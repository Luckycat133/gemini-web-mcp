"""
会话和 Gem 管理 MCP 工具
"""

from collections.abc import Coroutine
from functools import wraps
import inspect
import json
import logging
from typing import Any, Callable, Literal, Optional, TypeVar, cast

from gemini_webapi.exceptions import APIError

from ..adapters import attach_domain_result, domain_text, exception_text
from ..adapters.mcp_sdk import MCPServer, TextContent
from ..client_manager import ClientAuthenticationRequired, ClientRateLimited
from ..client_wrapper import get_gemini_client, initialize_client
from ..domain import DomainErrorCode, DomainResult
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.rpc_contracts import RawRPCData as _RawRPCData, get_contract
from ..infrastructure.rpc_parsers import (
    extract_rpc_bodies as extract_registered_rpc_bodies,
    parse_conversation_metadata as parse_registered_conversation_metadata,
    parse_library_capability as parse_registered_library_capability,
    parse_native_notebook as parse_registered_native_notebook,
    parse_notebook_category as parse_registered_notebook_category,
    parse_public_link_entry as parse_registered_public_link_entry,
    parse_remy_goal_entry as parse_registered_remy_goal,
    parse_scheduled_action_create_body as parse_registered_scheduled_create,
    parse_scheduled_action_task_entry as parse_registered_scheduled_task,
    parse_tool_mode_entry as parse_registered_tool_mode,
    parse_usage_entry as parse_registered_usage,
    scheduled_entry_from_body,
    scheduled_task_state as registered_scheduled_task_state,
    summarize_rpc_response as summarize_registered_rpc_response,
)
from ..services.account import (
    fetch_library_capability_entries,
    fetch_public_link_entries,
    fetch_tool_mode_entries,
    fetch_usage_probe_entries,
    inspect_account_status_compat,
    probe_single_web_feature,
)
from ..services.cleanup import (
    cleanup_test_artifacts_payload as cleanup_test_artifacts_payload_service,
    format_cleanup_markdown,
    marker_hits,
    split_cleanup_markers,
)
from ..services.compatibility import sanitized_error_code, sanitized_error_type
from ..services.gems import (
    GemMutationNotVerified,
    _find_gem_by_id as registered_find_gem_by_id,
    _gem_field as registered_gem_field,
    create_gem as create_gem_service,
    delete_gem as delete_gem_service,
    iter_gem_values as registered_iter_gems,
    read_custom_gems,
    update_gem as update_gem_service,
)
from ..services.history import (
    account_read_scope,
    bind_account_read_client,
    chat_to_dict,
    check_account_read,
    clamp_int,
    conversation_history_payload as registered_conversation_history_payload,
    delete_chat_result,
    export_chat_result,
    format_chat_export_markdown,
    list_chats_result,
    paginate_items,
    read_chat_result,
    search_chats_result,
)
from ..services.manifest import (
    format_tool_manifest_markdown as format_registered_tool_manifest,
    format_web_capabilities_markdown as format_registered_web_capabilities,
    resolve_manage_tool_names,
    tool_manifest_payload as registered_tool_manifest_payload,
    web_capabilities_payload as registered_web_capabilities_payload,
)
from ..services.notebooks import (
    NotebookChatReadError,
    fetch_native_notebooks as fetch_native_notebooks_service,
    fetch_notebook_chats as fetch_notebook_chats_service,
    find_notebook as _find_notebook,
    move_chat_to_notebook as move_chat_to_notebook_service,
    move_chat_to_notebook_payload as registered_move_chat_payload,
    native_notebooks_payload as registered_notebooks_payload,
    notebook_chats_payload as registered_notebook_chats_payload,
)
from ..services.scheduled import (
    create_daily_action as create_daily_action_service,
    delete_action as delete_action_service,
    scheduled_daily_payload as registered_scheduled_daily_payload,
)
from .annotations import (
    DESTRUCTIVE_REMOTE,
    MUTATES_REMOTE,
    READ_ONLY_LOCAL,
    READ_ONLY_REMOTE,
    READS_PRIVATE_REMOTE,
)
from .manage_formatters import (
    format_account_inspection_markdown,
    format_chat_list_markdown,
    format_chat_read_markdown,
    format_chat_search_markdown,
    format_delete_chat_outcome,
    format_feature_probes_markdown,
    format_gems_list_markdown,
    format_library_capabilities_markdown,
    format_move_chat_to_notebook_text,
    format_native_notebooks_markdown,
    format_notebook_chats_markdown,
    format_public_links_markdown,
    format_runtime_models_markdown,
    format_scan_history_markdown as _format_scan_history_markdown,
    format_scheduled_create_text,
    format_scheduled_delete_text,
    format_scheduled_get_markdown,
    format_scheduled_list_markdown,
    format_tool_modes_markdown,
    format_usage_limits_markdown,
    summarize_scan_sources as _summarize_scan_sources,
)
from .manifest_data import WEB_FEATURE_PROBES

# TypeVar for the @_tool decorator: preserves the wrapped function's declared
# signature so in-process callers retain the annotated return type.
_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)

_ACCOUNT_CHANGED_MESSAGE = "Gemini account changed or is unavailable."
_AUTH_REQUIRED_MESSAGE = "Gemini authentication is required."

ResponseFormat = Literal["markdown", "json"]
HistoryResponseFormat = Literal["compact", "markdown", "json"]
FeatureSurface = Literal[
    "all",
    "history",
    "library",
    "notebooks",
    "remy",
    "sharing",
    "usage",
    "personalization",
    "import",
    "scheduled",
    "tool_modes",
]
UsageScope = Literal["quota", "model_state", "all"]
ScheduledScope = Literal["active", "inactive", "all"]
HistoryAction = Literal["list", "scan", "search", "read", "export"]
NotebookAction = Literal["list", "chats"]
NotebookSource = Literal["gemini", "notebooklm"]
AccountInventorySurface = Literal[
    "capabilities",
    "status",
    "features",
    "links",
    "usage",
    "library",
    "notebooks",
    "notebook_chats",
    "scheduled",
    "modes",
    "models",
]
ManifestScope = Literal[
    "all",
    "chat",
    "core",
    "history",
    "account",
    "notebooks",
    "scheduled",
    "media",
    "files",
    "research",
    "gems",
    "cookie",
    "prompts",
]
DoctorStatus = Literal["ok", "warn", "error", "skip"]
CleanupTarget = Literal["all", "chats", "scheduled"]
CONVERSATION_HISTORY_FILTERS: tuple[dict[str, Any], ...] = (
    {
        "name": "ui_recent",
        "filter": [False, None, True],
        "description": "Main Gemini Web recent conversation history bucket.",
    },
    {
        "name": "ui_pinned",
        "filter": [True, None, True],
        "description": "Main Gemini Web pinned conversation history bucket.",
    },
    {
        "name": "recent_p3_true",
        "filter": [False, None, True, None, True],
        "description": "Recent bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "pinned_p3_true",
        "filter": [True, None, True, None, True],
        "description": "Pinned bucket with the frontend P3 metadata flag set true.",
    },
    {
        "name": "recent_p3_false",
        "filter": [False, None, True, None, False],
        "description": "Recent bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "pinned_p3_false",
        "filter": [True, None, True, None, False],
        "description": "Pinned bucket variant used by frontend refill paths after history mutations.",
    },
    {
        "name": "recent_field3_false_p3_true",
        "filter": [False, None, False, None, True],
        "description": "Recent bucket with the frontend field-3 boolean disabled and P3 set true.",
    },
)


def _text_response(text: str) -> list[TextContent]:
    return [TextContent(type="text", text=text)]


def _json_response(payload: Any) -> list[TextContent]:
    """Serialize payload as a single JSON TextContent (for response_format='json')."""
    return _text_response(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _json_or_markdown(
    payload: Any,
    response_format: ResponseFormat,
    render_markdown: Callable[[], str],
    *,
    domain_result: DomainResult[Any] | None = None,
) -> list[TextContent]:
    if response_format == "json":
        content = _json_response(payload)
        return attach_domain_result(content, domain_result, use_result_data=True) if domain_result is not None else content
    text = render_markdown()
    return domain_text(domain_result, text, use_result_data=True) if domain_result is not None else _text_response(text)


def _auth_failure_response(message: str = _ACCOUNT_CHANGED_MESSAGE) -> list[TextContent]:
    return domain_text(DomainResult.failure(DomainErrorCode.AUTH_REQUIRED, message), message)


def _invalid_arg_response(domain_message: str, display_message: Optional[str] = None) -> list[TextContent]:
    return domain_text(
        DomainResult.failure(DomainErrorCode.INVALID_ARGUMENT, domain_message),
        display_message if display_message is not None else domain_message,
    )


def _logged_manage_error(log_prefix: str, user_prefix: str, exc: Exception) -> list[TextContent]:
    logger.error(f"{log_prefix}: {exc}")
    return _text_response(f"{user_prefix}: {str(exc)}")


async def _ensure_manage_client(operation: str) -> Optional[list[TextContent]]:
    """Initialize the client for manage tools, turning auth/rate-limit bounds into structured errors."""
    try:
        await initialize_client()
    except (ClientAuthenticationRequired, ClientRateLimited) as error:
        return exception_text(error, logger=logger, operation=operation)
    return None


async def _prepare_manage_client(
    operation: str,
    *,
    unsupported_rpc_message: str | None = None,
    bind_read_scope: bool = False,
) -> tuple[Any, Optional[list[TextContent]]]:
    """Initialize and return a ready client (or structured error content)."""
    if bind_read_scope:
        if (init_err := await _ensure_manage_client(operation)) is not None:
            return None, init_err
        client = bind_account_read_client(get_gemini_client())
    else:
        client = get_gemini_client()
        if (init_err := await _ensure_manage_client(operation)) is not None:
            return None, init_err
    if unsupported_rpc_message and not hasattr(client, "_batch_execute"):
        return None, _text_response(unsupported_rpc_message)
    return client, None


async def _prepare_fenced_manage_client(
    operation: str,
    *,
    unsupported_rpc_message: str | None = None,
) -> tuple[Any, str, Optional[list[TextContent]]]:
    """Initialize client and verify account-owner continuity before remote mutations."""
    initial_owner = current_account_key()
    client = get_gemini_client()
    if (init_err := await _ensure_manage_client(operation)) is not None:
        return None, "", init_err
    current_owner = current_account_key()
    if not current_owner or (initial_owner and current_owner != initial_owner):
        return None, "", _auth_failure_response()
    if unsupported_rpc_message and not hasattr(client, "_batch_execute"):
        return None, "", _text_response(unsupported_rpc_message)
    return client, current_owner, None


def _get_probe(surface: str, name: str) -> dict[str, str]:
    for probe in WEB_FEATURE_PROBES:
        if probe["surface"] == surface and probe["name"] == name:
            return probe
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def _execute_observed_rpc(client, probe: dict[str, str]):
    return await client._batch_execute(
        [_RawRPCData(probe["rpcid"], probe["payload"])],
        source_path=probe["source_path"],
        close_on_error=False,
    )


def _client_rpc_context_diagnostic(client: Any) -> dict[str, Any]:
    return {
        "client_language": getattr(client, "language", None),
        "client_build_label": getattr(client, "build_label", None),
        "has_session_id": bool(getattr(client, "session_id", None)),
        "account_status": str(getattr(client, "account_status", "")),
    }


async def _fetch_scheduled_registry(client, max_chars: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    probe = _get_probe("scheduled", "scheduled_actions_registry")
    response = await _execute_observed_rpc(client, probe)
    bodies = _extract_rpc_bodies(response.text, probe["rpcid"])
    body = bodies[0] if bodies else []
    raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
    entries = [_parse_scheduled_action_task_entry(item, max_chars) for item in raw_entries]
    diagnostic = {
        "source_rpc": probe["rpcid"],
        "observed": probe["observed"],
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_entry_count": len(raw_entries),
        **_client_rpc_context_diagnostic(client),
    }
    if not entries:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session returned an empty scheduled-actions registry. "
            "If the Gemini Web UI shows scheduled actions, refresh cookies from the same signed-in "
            "Chrome profile or check Google multi-account context."
        )
    return entries, diagnostic


_get_scheduled_task_entry_from_body = scheduled_entry_from_body


async def _fetch_scheduled_task_by_id(
    client,
    action_id: str,
    max_chars: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    contract = get_contract("scheduled.get")
    response = await client._batch_execute(
        [_RawRPCData(contract.rpc_id, contract.build_payload(action_id=action_id))],
        source_path=contract.source_path,
        close_on_error=False,
    )
    bodies = _extract_rpc_bodies(response.text, contract.rpc_id)
    body = bodies[0] if bodies else []
    raw_entry = _get_scheduled_task_entry_from_body(body)
    entry = _parse_scheduled_action_task_entry(raw_entry, max_chars) if raw_entry is not None else None
    matched_task = bool(entry and entry.get("id") == action_id)
    diagnostic = {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        "status_code": getattr(response, "status_code", None),
        "response_length": len(getattr(response, "text", "") or ""),
        "body_present": bool(bodies),
        "raw_body_type": type(body).__name__,
        "raw_top_level_count": len(body) if isinstance(body, list) else None,
        "matched_task": matched_task,
        **_client_rpc_context_diagnostic(client),
    }
    if entry and not matched_task:
        diagnostic["returned_id"] = entry.get("id", "")
    if not matched_task:
        diagnostic["empty_hint"] = (
            "The current Gemini cookie/session did not return this scheduled action by id. "
            "Check that the id belongs to the same Gemini account/profile context."
        )
    return (entry if matched_task else None), diagnostic


async def _fetch_native_notebooks(client, locale: str = "zh-CN") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return await fetch_native_notebooks_service(client, locale)


async def _crawl_paginated_rpc_source(
    client: Any,
    *,
    contract_key: str,
    source_name: str,
    max_items: int,
    page_size: int,
    max_pages: int,
    build_payload: Callable[[int, str | None], str],
    entries_index: int,
    parse_entry: Callable[[Any], dict[str, Any]],
    include_edge_item_meta: bool = False,
    extra_diagnostic: dict[str, Any] | None = None,
    extra_top_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared bounded pagination loop for conversation metadata and Remy goal sources."""
    contract = get_contract(contract_key)
    safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
    safe_max_pages = clamp_int(max_pages, default=50, minimum=1, maximum=200)
    safe_max_items = clamp_int(max_items, default=5000, minimum=1, maximum=10000)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_page_token: str | None = None
    response_length = 0
    pages: list[dict[str, Any]] = []
    stopped_reason = "max_pages"

    for page_index in range(safe_max_pages):
        response = await client._batch_execute(
            [_RawRPCData(contract.rpc_id, build_payload(safe_page_size, next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = _extract_rpc_bodies(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = (
            body[entries_index]
            if isinstance(body, list) and len(body) > entries_index and isinstance(body[entries_index], list)
            else []
        )
        parsed_entries = [parse_entry(item) for item in raw_entries]
        new_unique_count = 0
        for item in parsed_entries:
            item_id = item.get("id")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            item["history_source"] = source_name
            items.append(item)
            new_unique_count += 1
            if len(items) >= safe_max_items:
                break

        next_page_token = body[1] if isinstance(body, list) and len(body) > 1 and isinstance(body[1], str) else None
        page_record: dict[str, Any] = {
            "page": page_index + 1,
            "raw_count": len(raw_entries),
            "new_unique_count": new_unique_count,
            "unique_so_far": len(items),
            "next_page_token_present": bool(next_page_token),
            "response_length": len(response_text),
        }
        if include_edge_item_meta:
            page_record["first_id"] = parsed_entries[0].get("id") if parsed_entries else ""
            page_record["last_id"] = parsed_entries[-1].get("id") if parsed_entries else ""
            page_record["last_title"] = parsed_entries[-1].get("title") if parsed_entries else ""
        pages.append(page_record)

        if len(items) >= safe_max_items:
            stopped_reason = "max_items"
            break
        if not raw_entries:
            stopped_reason = "empty_page"
            break
        if not next_page_token:
            stopped_reason = "no_next_page_token"
            break
        if new_unique_count == 0:
            stopped_reason = "no_new_unique_items"
            break

    diagnostic: dict[str, Any] = {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        **(extra_diagnostic or {}),
        "page_size": safe_page_size,
        "max_pages": safe_max_pages,
        "max_items": safe_max_items,
        "page_count": len(pages),
        "fetched_count": len(items),
        "response_length": response_length,
        "next_page_token_present": bool(next_page_token),
        "stopped_reason": stopped_reason,
        "pages": pages,
    }
    return {
        "name": source_name,
        "rpcid": contract.rpc_id,
        **(extra_top_level or {}),
        "items": items,
        "diagnostic": diagnostic,
    }


async def _fetch_conversation_metadata_source(
    client,
    source_name: str,
    filter_payload: list[Any],
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    return await _crawl_paginated_rpc_source(
        client,
        contract_key="history.page",
        source_name=source_name,
        max_items=max_items,
        page_size=page_size,
        max_pages=max_pages,
        build_payload=lambda size, token: _conversation_history_payload(filter_payload, size, token),
        entries_index=2,
        parse_entry=_parse_conversation_metadata,
        include_edge_item_meta=True,
        extra_diagnostic={"filter_name": source_name, "filter_payload": filter_payload},
        extra_top_level={"filter_payload": filter_payload},
    )


async def _collect_notebook_chat_sources(
    client: object,
    safe_max_items: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch every native notebook's chat list as extra deep-scan sources."""
    summary: list[dict[str, Any]] = []
    diagnostic: dict[str, Any] | None = None
    source_blocks: list[dict[str, Any]] = []
    notebooks, diagnostic = await _fetch_native_notebooks(client)
    chats_contract = get_contract("notebooks.chats")
    for notebook in notebooks:
        notebook_id = notebook.get("id", "")
        if not notebook_id:
            continue
        notebook_items: list[dict[str, Any]] = []
        notebook_pages: list[dict[str, Any]] = []
        next_offset = 0
        source_name = f"notebook:{notebook.get('title') or notebook_id}"
        while len(notebook_items) < safe_max_items:
            batch_limit = min(100, safe_max_items - len(notebook_items))
            page_items, page_payload = await _fetch_notebook_chats(client, notebook_id, batch_limit, next_offset)
            for item in page_items:
                item["history_source"] = source_name
            notebook_items.extend(page_items)
            notebook_pages.append(
                {
                    "offset": next_offset,
                    "count": len(page_items),
                    "has_more": bool(page_payload.get("has_more")),
                    "next_offset": page_payload.get("next_offset"),
                }
            )
            if not page_payload.get("has_more") or not page_items:
                break
            new_offset = page_payload.get("next_offset")
            if not isinstance(new_offset, int) or new_offset <= next_offset:
                break
            next_offset = new_offset
        summary.append(
            {
                "notebook_id": notebook_id,
                "title": notebook.get("title", ""),
                "fetched_count": len(notebook_items),
                "pages": notebook_pages,
            }
        )
        source_blocks.append(
            {
                "name": source_name,
                "rpcid": chats_contract.rpc_id,
                "items": notebook_items,
                "diagnostic": {
                    "source_rpc": chats_contract.rpc_id,
                    "observed": chats_contract.observed,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook.get("title", ""),
                    "fetched_count": len(notebook_items),
                    "pages": notebook_pages,
                },
            }
        )
    return summary, diagnostic, source_blocks


async def _fetch_conversation_metadata_sources(
    client,
    filters: tuple[dict[str, Any], ...] = CONVERSATION_HISTORY_FILTERS,
    max_items_per_source: int = 5000,
    page_size: int = 100,
    max_pages_per_source: int = 50,
) -> list[dict[str, Any]]:
    sources: list[dict[str, Any]] = []
    for source in filters:
        sources.append(
            await _fetch_conversation_metadata_source(
                client,
                source["name"],
                list(source["filter"]),
                max_items=max_items_per_source,
                page_size=page_size,
                max_pages=max_pages_per_source,
            )
        )
    return sources


def _merge_conversation_source_items(
    source_blocks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    by_id: dict[str, dict[str, Any]] = {}
    sources_by_id: dict[str, set[str]] = {}
    for block in source_blocks:
        source_name = str(block.get("name") or block.get("notebook_title") or block.get("source") or "unknown")
        for item in block.get("items", []):
            item_id = item.get("id")
            if not item_id:
                continue
            sources_by_id.setdefault(item_id, set()).add(source_name)
            if item_id not in by_id:
                by_id[item_id] = dict(item)
                continue
            existing = by_id[item_id]
            for key in ("project_id", "bot_id"):
                if not existing.get(key) and item.get(key):
                    existing[key] = item[key]
            if not existing.get("time") and item.get("time"):
                existing["time"] = item["time"]
                existing["timestamp"] = item.get("timestamp")

    sources_output: dict[str, list[str]] = {
        item_id: sorted(sources) for item_id, sources in sources_by_id.items()
    }
    for item_id, merged in by_id.items():
        merged["sources"] = sources_output[item_id]

    return sorted(
        by_id.values(),
        key=lambda item: (float(item.get("timestamp") or 0), str(item.get("id") or "")),
        reverse=True,
    ), sources_output


async def _fetch_remy_goal_conversation_refs(
    client,
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    contract = get_contract("history.remy_goals")
    return await _crawl_paginated_rpc_source(
        client,
        contract_key="history.remy_goals",
        source_name="remy_goals",
        max_items=max_items,
        page_size=page_size,
        max_pages=max_pages,
        build_payload=lambda size, token: contract.build_payload(page_size=size, next_page_token=token),
        entries_index=0,
        parse_entry=_parse_remy_goal_entry,
    )


async def _fetch_notebook_chats(
    client,
    notebook_id: str,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compatibility seam over the shared evidence-checked reader."""
    return await fetch_notebook_chats_service(client, notebook_id, limit, offset)


def _conversation_metadata_payload(
    pinned: bool,
    page_size: int,
    next_page_token: str | None = None,
) -> str:
    return _conversation_history_payload([pinned, None, True], page_size, next_page_token)


async def _fetch_recent_conversation_metadata(
    client,
    target_count: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = get_contract("history.page")
    safe_target = clamp_int(target_count, default=50, minimum=1, maximum=5000)
    source_filters = tuple(
        source for source in CONVERSATION_HISTORY_FILTERS if source["name"] in {"ui_pinned", "ui_recent"}
    )
    sources = await _fetch_conversation_metadata_sources(
        client,
        source_filters,
        max_items_per_source=safe_target,
        page_size=min(max(safe_target, 10), 100),
        max_pages_per_source=100,
    )
    combined, _sources_by_id = _merge_conversation_source_items(sources)
    pinned_diag: dict[str, Any] = next((source["diagnostic"] for source in sources if source["name"] == "ui_pinned"), {})
    recent_diag: dict[str, Any] = next((source["diagnostic"] for source in sources if source["name"] == "ui_recent"), {})
    return combined, {
        "source_rpc": contract.rpc_id,
        "contract_key": contract.key,
        "observed": contract.observed,
        "target_count_per_bucket": safe_target,
        "pinned": pinned_diag,
        "recent": recent_diag,
        "has_remote_more": bool(
            pinned_diag.get("next_page_token_present") or recent_diag.get("next_page_token_present")
        ),
    }


_split_cleanup_markers = split_cleanup_markers
_marker_hits = marker_hits


async def _cleanup_test_artifacts_payload(
    client: object,
    markers: str = "codex-,Cleanup Verification Marker",
    target: CleanupTarget = "all",
    dry_run: bool = True,
    max_chats: int = 25,
    scan_turns: bool = False,
) -> dict[str, Any]:
    """Compatibility adapter over the shared cleanup service."""
    return await cleanup_test_artifacts_payload_service(
        client,
        markers=markers,
        target=target,
        dry_run=dry_run,
        max_chats=max_chats,
        scan_turns=scan_turns,
        fetch_registry=_fetch_scheduled_registry,
        fetch_by_id=_fetch_scheduled_task_by_id,
        extract_bodies=_extract_rpc_bodies,
    )


_format_cleanup_markdown = format_cleanup_markdown

# Central contract/parser implementations are rebound at the compatibility
# boundary so existing tests and in-process imports retain their historical
# private names while both MCP adapters execute the same pure code.
_summarize_probe_response = summarize_registered_rpc_response  # type: ignore[assignment]
_extract_rpc_bodies = extract_registered_rpc_bodies  # type: ignore[assignment]
_parse_public_link_entry = parse_registered_public_link_entry
_parse_usage_entry = parse_registered_usage
_parse_library_capability = parse_registered_library_capability
_parse_native_notebook = parse_registered_native_notebook
_parse_notebook_category = parse_registered_notebook_category
_parse_conversation_metadata = parse_registered_conversation_metadata
_parse_remy_goal_entry = parse_registered_remy_goal
_parse_scheduled_action_create_body = parse_registered_scheduled_create
_scheduled_task_state = registered_scheduled_task_state
_parse_scheduled_action_task_entry = parse_registered_scheduled_task
_parse_tool_mode_entry = parse_registered_tool_mode
_native_notebooks_payload = registered_notebooks_payload
_conversation_history_payload = registered_conversation_history_payload
_notebook_chats_payload = registered_notebook_chats_payload
_move_chat_to_notebook_payload = registered_move_chat_payload
_scheduled_daily_payload = registered_scheduled_daily_payload
_tool_manifest_payload = registered_tool_manifest_payload
_format_tool_manifest_markdown = format_registered_tool_manifest
_web_capabilities_payload = registered_web_capabilities_payload
_format_web_capabilities_markdown = format_registered_web_capabilities
_iter_gem_values = registered_iter_gems
_find_gem_by_id = registered_find_gem_by_id
_gem_field = registered_gem_field


_SCOPED_ACCOUNT_READ_TOOLS = {
    "gemini_history", "gemini_list_chats", "gemini_scan_chat_history_sources",
    "gemini_read_chat", "gemini_search_chats", "gemini_export_chat",
    "gemini_notebooks", "gemini_list_notebooks", "gemini_list_notebook_chats",
}


def _conditional_tool_decorator(mcp: MCPServer, enabled_tool_names: set[str]):
    """Register selected tools; fence history/Notebook reads to the starting account."""
    def _tool(tool_name: str, annotations) -> Callable[[_F], _F]:
        def decorator(func: _F) -> _F:
            registered: Any = func
            if tool_name in _SCOPED_ACCOUNT_READ_TOOLS:
                @wraps(func)
                async def scoped(*args: Any, **kwargs: Any) -> Any:
                    bound = inspect.signature(func).bind_partial(*args, **kwargs)
                    bound.apply_defaults()
                    inputs = bound.arguments
                    if tool_name == "gemini_notebooks" and inputs.get("source") == "notebooklm":
                        # Its service validates inputs before initialization and owns its account fence.
                        return await func(*args, **kwargs)
                    action = inputs.get("action")
                    if ((tool_name in {"gemini_read_chat", "gemini_export_chat"} or
                         (tool_name == "gemini_history" and action in {"read", "export"}))
                            and not str(inputs.get("chat_id") or "").strip()):
                        text = "❌ 导出聊天需要提供 chat_id。" if tool_name == "gemini_export_chat" else "❌ 读取聊天需要提供 chat_id。"
                        return _invalid_arg_response("chat_id is required.", text)
                    if ((tool_name == "gemini_search_chats" or
                         (tool_name == "gemini_history" and action == "search"))
                            and not str(inputs.get("query") or "").strip()):
                        return _invalid_arg_response("query is required.")
                    original = current_account_key()
                    try:
                        await initialize_client()
                    except ClientRateLimited as e:
                        return exception_text(e, logger=logger, operation=tool_name)
                    except PermissionError:
                        return _auth_failure_response(_AUTH_REQUIRED_MESSAGE)
                    owner = current_account_key()
                    if not owner or (original and owner != original):
                        return _auth_failure_response()
                    try:
                        with account_read_scope(owner):
                            output = await func(*args, **kwargs)
                            check_account_read()
                            return output
                    except PermissionError:
                        return _auth_failure_response()
                    except Exception:
                        if current_account_key() != owner:
                            return _auth_failure_response()
                        raise
                registered = scoped
            if tool_name in enabled_tool_names:
                mcp.tool(annotations=annotations)(registered)
            return cast(_F, registered)
        return decorator
    return _tool


def _register_cleanup_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_cleanup_test_artifacts", DESTRUCTIVE_REMOTE)
    async def gemini_cleanup_test_artifacts(
        markers: str = "codex-,Cleanup Verification Marker",
        target: CleanupTarget = "all",
        dry_run: bool = True,
        max_chats: int = 25,
        scan_turns: bool = False,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        查找并可选删除测试产物。

        默认 dry_run=true；只有显式 dry_run=false 才删除命中 marker 的聊天或定时任务。
        scan_turns=true 会读取最近聊天正文，仅在需要清理正文 marker 时使用。
        """
        client, err = await _prepare_manage_client("gemini_cleanup_test_artifacts")
        if err is not None:
            return err
        payload = await _cleanup_test_artifacts_payload(
            client,
            markers=markers,
            target=target,
            dry_run=dry_run,
            max_chats=max_chats,
            scan_turns=scan_turns,
        )
        return _json_or_markdown(payload, response_format, lambda: _format_cleanup_markdown(payload))


def _register_history_scan_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_chats", READS_PRIVATE_REMOTE)
    async def gemini_list_chats(
        limit: int = 10,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini 历史对话记录元数据，支持分页。"""
        client, err = await _prepare_manage_client("gemini_list_chats", bind_read_scope=True)
        if err is not None:
            return err

        try:
            if hasattr(client, "_batch_execute"):
                target_count = clamp_int(limit, default=10, minimum=1, maximum=50) + clamp_int(
                    offset, default=0, minimum=0, maximum=5000
                )
                items, diagnostic = await _fetch_recent_conversation_metadata(client, target_count)
            else:
                items = list(client.list_chats() or [])
                diagnostic = {"source": "client_cache", "fetched_count": len(items), "has_remote_more": False}
            result = list_chats_result(items, limit, offset, diagnostic=diagnostic, max_limit=50)
            assert result.data is not None
            payload = result.data
            page = payload["items"]
            if not page:
                return domain_text(result, "暂无历史对话。", use_result_data=True)
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_list_markdown(payload, page),
                domain_result=result,
            )
        except Exception as e:
            return exception_text(
                e,
                logger=logger,
                operation="gemini_list_chats",
                prefix="❌ 获取失败",
                preserve_message=True,
            )

    @_tool("gemini_scan_chat_history_sources", READS_PRIVATE_REMOTE)
    async def gemini_scan_chat_history_sources(
        limit: int = 50,
        offset: int = 0,
        max_items_per_source: int = 5000,
        page_size: int = 100,
        max_pages_per_source: int = 50,
        include_notebook_chats: bool = True,
        include_remy_goals: bool = True,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        深度枚举 Gemini Web 历史对话元数据来源。

        只读：合并前端已观测的 ListConversations 过滤器、原生 notebook 对话列表，
        以及 Remy goals 中携带的 conversationId 引用。不读取 turn 正文，不删除或移动聊天。
        """
        client, err = await _prepare_manage_client(
            "gemini_scan_chat_history_sources",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Web RPC 深度扫描。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        try:
            safe_max_items = clamp_int(max_items_per_source, default=5000, minimum=1, maximum=10000)
            safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
            safe_max_pages = clamp_int(max_pages_per_source, default=50, minimum=1, maximum=200)
            source_blocks = await _fetch_conversation_metadata_sources(
                client,
                CONVERSATION_HISTORY_FILTERS,
                max_items_per_source=safe_max_items,
                page_size=safe_page_size,
                max_pages_per_source=safe_max_pages,
            )

            notebook_summary: list[dict[str, Any]] = []
            notebook_diagnostic: dict[str, Any] | None = None
            if include_notebook_chats:
                notebook_summary, notebook_diagnostic, notebook_blocks = await _collect_notebook_chat_sources(
                    client,
                    safe_max_items,
                )
                source_blocks.extend(notebook_blocks)

            if include_remy_goals:
                source_blocks.append(
                    await _fetch_remy_goal_conversation_refs(
                        client,
                        max_items=safe_max_items,
                        page_size=safe_page_size,
                        max_pages=safe_max_pages,
                    )
                )

            merged_items, _sources_by_id = _merge_conversation_source_items(source_blocks)
            page, page_info = paginate_items(merged_items, limit, offset, max_limit=500)
            source_diagnostics, coverage_warnings = _summarize_scan_sources(source_blocks)

            payload = {
                "ok": True,
                **page_info,
                "items": page,
                "source_rpc": get_contract("history.page").rpc_id,
                "observed": "2026-07-04 Pro UI / deep conversation history metadata scan",
                "scan_parameters": {
                    "max_items_per_source": safe_max_items,
                    "page_size": safe_page_size,
                    "max_pages_per_source": safe_max_pages,
                    "include_notebook_chats": include_notebook_chats,
                    "include_remy_goals": include_remy_goals,
                },
                "source_counts": {str(block.get("name")): len(block.get("items", [])) for block in source_blocks},
                "source_diagnostics": source_diagnostics,
                "notebooks": {
                    "included": include_notebook_chats,
                    "diagnostic": notebook_diagnostic,
                    "items": notebook_summary,
                },
                "coverage_warnings": coverage_warnings,
                "note": "This is metadata-only and does not read chat turns. Use read/export tools only for selected chat IDs.",
            }
            return _json_or_markdown(payload, response_format, lambda: _format_scan_history_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("深度扫描聊天历史失败", "❌ 深度扫描失败", e)

    tool_functions.update(
        gemini_list_chats=gemini_list_chats,
        gemini_scan_chat_history_sources=gemini_scan_chat_history_sources,
    )


def _register_history_read_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_read_chat", READS_PRIVATE_REMOTE)
    async def gemini_read_chat(
        chat_id: str,
        limit: int = 20,
        response_format: ResponseFormat = "markdown",
        max_chars_per_turn: int = 4000,
    ) -> list[TextContent]:
        """读取指定 Gemini 历史对话内容。会返回私人聊天文本，请只在用户需要时调用。"""
        client, err = await _prepare_manage_client("gemini_read_chat", bind_read_scope=True)
        if err is not None:
            return err

        try:
            safe_chars = min(max(max_chars_per_turn, 200), 20000)
            result = await read_chat_result(client, chat_id, limit, safe_chars, max_limit=100)
            if not result.ok:
                fallback = (
                    "❌ 读取聊天需要提供 chat_id。"
                    if result.error_code == "INVALID_ARGUMENT"
                    else "❌ 当前 gemini-webapi 不支持 read_chat。"
                )
                return domain_text(result, fallback)
            assert result.data is not None
            payload = result.data
            if not result.meta.details.get("found"):
                return domain_text(result, f"未找到聊天: {chat_id}", use_result_data=True)
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_read_markdown(payload),
                domain_result=result,
            )
        except Exception as e:
            return exception_text(
                e,
                logger=logger,
                operation="gemini_read_chat",
                prefix="❌ 读取失败",
                preserve_message=True,
            )

    @_tool("gemini_search_chats", READS_PRIVATE_REMOTE)
    async def gemini_search_chats(
        query: str,
        limit: int = 10,
        offset: int = 0,
        scan_turns: bool = False,
        turns_per_chat: int = 20,
        max_chars_per_turn: int = 1000,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        搜索 Gemini Web 历史对话。

        默认只搜索标题/ID；只有 scan_turns=true 时才读取聊天正文进行内容匹配。
        """
        client, err = await _prepare_manage_client("gemini_search_chats", bind_read_scope=True)
        if err is not None:
            return err

        needle = (query or "").strip()
        if not needle or (scan_turns and not hasattr(client, "read_chat")):
            result = await search_chats_result(
                client,
                [],
                needle,
                limit,
                offset,
                scan_turns=scan_turns,
                turns_per_chat=turns_per_chat,
                max_chars_per_turn=max_chars_per_turn,
            )
            fallback = (
                "❌ 搜索聊天需要提供 query。"
                if not needle
                else "❌ 当前 gemini-webapi 不支持正文搜索需要的 read_chat。"
            )
            return domain_text(result, fallback)

        try:
            safe_limit = clamp_int(limit, default=10, minimum=1, maximum=50)
            safe_offset = clamp_int(offset, default=0, minimum=0, maximum=5000)
            if hasattr(client, "_batch_execute"):
                chats, diagnostic = await _fetch_recent_conversation_metadata(client, safe_limit + safe_offset)
            else:
                chats = [chat_to_dict(chat) for chat in client.list_chats() or []]
                diagnostic = {"source": "client_cache", "fetched_count": len(chats), "has_remote_more": False}
            safe_turn_limit = clamp_int(turns_per_chat, default=20, minimum=1, maximum=50)
            safe_chars = clamp_int(max_chars_per_turn, default=1000, minimum=100, maximum=4000)
            result = await search_chats_result(
                client,
                chats,
                needle,
                safe_limit,
                safe_offset,
                scan_turns=scan_turns,
                turns_per_chat=safe_turn_limit,
                max_chars_per_turn=safe_chars,
                diagnostic=diagnostic,
                max_limit=50,
            )
            assert result.data is not None
            payload = result.data
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_search_markdown(payload, needle=needle, scan_turns=scan_turns),
                domain_result=result,
            )
        except Exception as e:
            return _logged_manage_error("搜索聊天失败", "❌ 搜索失败", e)

    @_tool("gemini_export_chat", READS_PRIVATE_REMOTE)
    async def gemini_export_chat(
        chat_id: str,
        response_format: ResponseFormat = "markdown",
        limit: int = 100,
        max_chars_per_turn: int = 20000,
        include_metadata: bool = True,
    ) -> list[TextContent]:
        """导出指定 Gemini Web 历史对话为 Markdown 或 JSON。会返回私人聊天文本。"""
        client, err = await _prepare_manage_client("gemini_export_chat", bind_read_scope=True)
        if err is not None:
            return err

        try:
            async def _load_export_metadata() -> list[object]:
                if hasattr(client, "_batch_execute"):
                    chats, _diagnostic = await _fetch_recent_conversation_metadata(client, 500)
                    return list(chats)
                if hasattr(client, "list_chats"):
                    return list(client.list_chats() or [])
                return []

            result = await export_chat_result(
                client,
                chat_id,
                limit,
                max_chars_per_turn,
                include_metadata=include_metadata,
                metadata_loader=_load_export_metadata,
                max_limit=200,
            )
            if not result.ok:
                fallback = (
                    "❌ 导出聊天需要提供 chat_id。"
                    if result.error_code == "INVALID_ARGUMENT"
                    else "❌ 当前 gemini-webapi 不支持 read_chat。"
                )
                return domain_text(result, fallback)
            assert result.data is not None
            if not result.meta.details.get("found"):
                return domain_text(result, f"未找到聊天: {chat_id}", use_result_data=True)
            payload = result.data
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_chat_export_markdown(payload),
                domain_result=result,
            )
        except Exception as e:
            return _logged_manage_error("导出聊天失败", "❌ 导出失败", e)

    tool_functions.update(
        gemini_search_chats=gemini_search_chats,
        gemini_read_chat=gemini_read_chat,
        gemini_export_chat=gemini_export_chat,
    )


def _register_history_facade_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
    *,
    default_response_format: HistoryResponseFormat = "markdown",
    default_max_chars_per_turn: int = 4000,
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_history", READS_PRIVATE_REMOTE)
    async def gemini_history(
        action: HistoryAction = "list",
        chat_id: str = "",
        query: str = "",
        limit: int = 10,
        offset: int = 0,
        scan_turns: bool = False,
        turns_per_chat: int = 20,
        max_chars_per_turn: int = default_max_chars_per_turn,
        max_items_per_source: int = 5000,
        page_size: int = 100,
        max_pages_per_source: int = 50,
        include_notebook_chats: bool = True,
        include_remy_goals: bool = True,
        include_metadata: bool = True,
        response_format: HistoryResponseFormat = default_response_format,
    ) -> list[TextContent]:
        """
        Read, scan, search, or export Gemini Web chat history through action=list/scan/search/read/export.

        This read-only entrypoint never deletes or moves chats. Use it for narrow history agents.
        compact preserves identities and pagination with concise JSON; read full text only when requested.
        """
        from ..adapters.history import compact_history_content

        transport_format = "json" if response_format == "compact" else response_format

        def present(content: list[TextContent]) -> list[TextContent]:
            return compact_history_content(action, content) if response_format == "compact" else content

        if action == "list":
            return present(await tool_functions["gemini_list_chats"](limit=limit, offset=offset, response_format=transport_format))
        if action == "scan":
            return present(await tool_functions["gemini_scan_chat_history_sources"](
                limit=limit,
                offset=offset,
                max_items_per_source=max_items_per_source,
                page_size=page_size,
                max_pages_per_source=max_pages_per_source,
                include_notebook_chats=include_notebook_chats,
                include_remy_goals=include_remy_goals,
                response_format=transport_format,
            ))
        if action == "search":
            return present(await tool_functions["gemini_search_chats"](
                query=query,
                limit=limit,
                offset=offset,
                scan_turns=scan_turns,
                turns_per_chat=turns_per_chat,
                max_chars_per_turn=max_chars_per_turn,
                response_format=transport_format,
            ))
        if action == "read":
            return present(await tool_functions["gemini_read_chat"](
                chat_id=chat_id,
                limit=limit,
                response_format=transport_format,
                max_chars_per_turn=max_chars_per_turn,
            ))
        if action == "export":
            return present(await tool_functions["gemini_export_chat"](
                chat_id=chat_id,
                response_format=transport_format,
                limit=limit,
                max_chars_per_turn=max_chars_per_turn,
                include_metadata=include_metadata,
            ))
        return _text_response(f"❌ 不支持的 history action: {action}")

    @_tool("gemini_delete_chat", DESTRUCTIVE_REMOTE)
    async def gemini_delete_chat(chat_id: str) -> list[TextContent]:
        """删除指定 Gemini 历史对话。该操作会修改远端聊天记录。"""
        client, owner, err = await _prepare_fenced_manage_client("gemini_delete_chat")
        if err is not None:
            return err

        try:
            result = await delete_chat_result(client, chat_id, expected_account=owner, reconcile_owned_cleanup=True)
            text, use_data = format_delete_chat_outcome(result)
            return domain_text(result, text, use_result_data=use_data)
        except Exception as e:
            if current_account_key() != owner:
                return _auth_failure_response()
            return exception_text(
                e,
                logger=logger,
                operation="gemini_delete_chat",
                prefix="❌ 删除失败",
                preserve_message=True,
            )


def _register_account_probe_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_inspect_account", READS_PRIVATE_REMOTE)
    async def gemini_inspect_account(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """检查当前 Gemini 账号可用能力和 Web RPC 状态。"""
        client, err = await _prepare_manage_client("gemini_inspect_account")
        if err is not None:
            return err

        try:
            sanitized = await inspect_account_status_compat(client)
            if sanitized is None:
                return _text_response("❌ 当前 gemini-webapi 不支持 inspect_account_status。")
            return _json_or_markdown(sanitized, response_format, lambda: format_account_inspection_markdown(sanitized))
        except Exception as e:
            return _logged_manage_error("账号状态检查失败", "❌ 检查失败", e)

    @_tool("gemini_probe_web_features", READ_ONLY_REMOTE)
    async def gemini_probe_web_features(
        surface: FeatureSurface = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        探测新版 Gemini Web Pro 页面入口背后的只读 RPC 是否可达。

        这个工具只返回 HTTP/RPC 状态和 reject code，不返回响应正文或账号内容。
        """
        client, err = await _prepare_manage_client(
            "gemini_probe_web_features",
            unsupported_rpc_message="❌ 当前客户端不支持底层 batch RPC 探测。",
        )
        if err is not None:
            return err

        selected = [
            probe
            for probe in WEB_FEATURE_PROBES
            if surface == "all" or probe["surface"] == surface
        ]
        results = []
        for probe in selected:
            base_meta = {
                "surface": probe["surface"],
                "name": probe["name"],
                "rpcid": probe["rpcid"],
                "source_path": probe["source_path"],
                "observed": probe["observed"],
            }
            try:
                status = await probe_single_web_feature(client, probe, summarize_fn=_summarize_probe_response)
                results.append({**base_meta, **status})
            except Exception as e:
                results.append(
                    {
                        **base_meta,
                        "ok": False,
                        "error_code": sanitized_error_code(e),
                        "error_type": sanitized_error_type(e),
                    }
                )

        payload = {
            "surface": surface,
            "count": len(results),
            "ok_count": sum(1 for item in results if item.get("ok")),
            "results": results,
            "note": "Probe output intentionally omits raw response bodies and account content.",
        }
        return _json_or_markdown(payload, response_format, lambda: format_feature_probes_markdown(payload, surface))

    tool_functions.update(
        gemini_inspect_account=gemini_inspect_account,
        gemini_probe_web_features=gemini_probe_web_features,
    )


def _register_manifest_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_get_web_capabilities", READ_ONLY_REMOTE)
    async def gemini_get_web_capabilities(
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回基于 Gemini Web Pro 实测 UI 的模型、工具菜单、设置入口和 MCP 覆盖清单。

        这是只读静态清单；实时 RPC 可达性请配合 gemini_probe_web_features 使用。
        """
        payload = _web_capabilities_payload()
        return _json_or_markdown(payload, response_format, lambda: _format_web_capabilities_markdown(payload))

    @_tool("gemini_get_tool_manifest", READ_ONLY_LOCAL)
    async def gemini_get_tool_manifest(
        scope: ManifestScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        返回面向 agent 的 Gemini MCP 工具清单，包含能力、隐私、分页和安全提示。

        这是静态只读清单，不访问账号内容。
        """
        payload = _tool_manifest_payload(scope)
        return _json_or_markdown(payload, response_format, lambda: _format_tool_manifest_markdown(payload))

    tool_functions.update(
        gemini_get_web_capabilities=gemini_get_web_capabilities,
    )


def _register_account_inventory_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_account_inventory", READS_PRIVATE_REMOTE)
    async def gemini_account_inventory(
        surface: AccountInventorySurface = "capabilities",
        feature_surface: FeatureSurface = "all",
        usage_scope: UsageScope = "all",
        scheduled_scope: ScheduledScope = "all",
        notebook_action: NotebookAction = "list",
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        Read Gemini Web account inventory by surface.

        Supports capabilities, status, features, links, usage, library, notebooks, scheduled, modes, and models
        without mutating account data.
        """
        try:
            if surface == "capabilities":
                return await tool_functions["gemini_get_web_capabilities"](response_format=response_format)
            if surface == "status":
                return await tool_functions["gemini_inspect_account"](response_format=response_format)
            if surface == "features":
                return await tool_functions["gemini_probe_web_features"](surface=feature_surface, response_format=response_format)
            if surface == "links":
                return await tool_functions["gemini_list_public_links"](limit=limit, offset=offset, response_format=response_format)
            if surface == "usage":
                return await tool_functions["gemini_get_usage_limits"](scope=usage_scope, response_format=response_format)
            if surface == "library":
                return await tool_functions["gemini_list_library_capabilities"](limit=limit, offset=offset, response_format=response_format)
            if surface in {"notebooks", "notebook_chats"}:
                return await tool_functions["gemini_notebooks"](
                    action="chats" if surface == "notebook_chats" else notebook_action,
                    notebook_id=notebook_id,
                    notebook_title=notebook_title,
                    limit=limit,
                    offset=offset,
                    locale=locale,
                    response_format=response_format,
                )
            if surface == "scheduled":
                return await tool_functions["gemini_list_scheduled_actions"](
                    scope=scheduled_scope,
                    limit=limit,
                    offset=offset,
                    response_format=response_format,
                )
            if surface == "modes":
                return await tool_functions["gemini_get_tool_mode_status"](limit=limit, offset=offset, response_format=response_format)
            if surface == "models":
                return await tool_functions["gemini_list_models"]()
            return _text_response(f"❌ 不支持的 account inventory surface: {surface}")
        except Exception as e:
            return exception_text(e, logger=logger, operation="gemini_account_inventory")

    @_tool("gemini_list_public_links", READS_PRIVATE_REMOTE)
    async def gemini_list_public_links(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web “你的公开链接”页面返回的公开链接条目。"""
        client, err = await _prepare_manage_client(
            "gemini_list_public_links",
            unsupported_rpc_message="❌ 当前客户端不支持公开链接 RPC。",
        )
        if err is not None:
            return err

        try:
            probe, parsed_links = await fetch_public_link_entries(
                client,
                get_probe_fn=_get_probe,
                execute_rpc_fn=_execute_observed_rpc,
                extract_bodies_fn=_extract_rpc_bodies,
                parse_entry_fn=_parse_public_link_entry,
            )
            links, page_info = paginate_items(parsed_links, limit, offset)
            payload = {
                **page_info,
                "items": links,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            return _json_or_markdown(payload, response_format, lambda: format_public_links_markdown(payload, links))
        except Exception as e:
            return _logged_manage_error("公开链接列表读取失败", "❌ 读取公开链接失败", e)

    @_tool("gemini_get_usage_limits", READS_PRIVATE_REMOTE)
    async def gemini_get_usage_limits(
        scope: UsageScope = "all",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """读取 Gemini Web 用量限额页面返回的限额/模型状态结构。"""
        client, err = await _prepare_manage_client(
            "gemini_get_usage_limits",
            unsupported_rpc_message="❌ 当前客户端不支持用量限额 RPC。",
        )
        if err is not None:
            return err

        probe_names = []
        if scope in {"quota", "all"}:
            probe_names.append("usage_quota")
        if scope in {"model_state", "all"}:
            probe_names.append("usage_model_state")

        results: list[dict[str, Any]] = []
        try:
            for name in probe_names:
                probe, entries = await fetch_usage_probe_entries(
                    client,
                    name,
                    get_probe_fn=_get_probe,
                    execute_rpc_fn=_execute_observed_rpc,
                    extract_bodies_fn=_extract_rpc_bodies,
                    parse_entry_fn=_parse_usage_entry,
                )
                results.append(
                    {
                        "name": name,
                        "source_rpc": probe["rpcid"],
                        "observed": probe["observed"],
                        "entries": entries,
                    }
                )

            usage_info: dict[str, Any] | None = None
            quota_formatter: Callable[[dict[str, Any]], str] | None = None
            try:
                from gemini_webapi.constants import GRPC
                from gemini_webapi.types import RPCData

                from ..services.quota import format_quota_markdown, parse_usage_info_bodies

                quota_formatter = format_quota_markdown
                usage_resp = await client._batch_execute(
                    [RPCData(rpcid=GRPC.GET_USAGE_INFO, payload="[]")],
                    source_path="/usage",
                )
                usage_bodies = list(client._parse_rpc_results(usage_resp.text, GRPC.GET_USAGE_INFO))
                usage_info = parse_usage_info_bodies(usage_bodies)
            except Exception:
                usage_info = None

            payload: dict[str, Any] = {"scope": scope, "count": len(results), "results": results}
            if usage_info is not None:
                payload["usage_info"] = usage_info
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_usage_limits_markdown(scope, results, usage_info, quota_formatter),
            )
        except Exception as e:
            return _logged_manage_error("用量限额读取失败", "❌ 读取用量限额失败", e)

    @_tool("gemini_list_library_capabilities", READ_ONLY_REMOTE)
    async def gemini_list_library_capabilities(
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Web Library 页面暴露的本地化能力/模板条目。"""
        client, err = await _prepare_manage_client(
            "gemini_list_library_capabilities",
            unsupported_rpc_message="❌ 当前客户端不支持 Library RPC。",
        )
        if err is not None:
            return err

        try:
            probe, entries = await fetch_library_capability_entries(
                client,
                get_probe_fn=_get_probe,
                execute_rpc_fn=_execute_observed_rpc,
                extract_bodies_fn=_extract_rpc_bodies,
                parse_entry_fn=_parse_library_capability,
            )
            page, page_info = paginate_items(entries, limit, offset)
            payload = {
                **page_info,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
            }
            return _json_or_markdown(payload, response_format, lambda: format_library_capabilities_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("Library 能力读取失败", "❌ 读取 Library 能力失败", e)

    tool_functions.update(
        gemini_list_public_links=gemini_list_public_links,
        gemini_get_usage_limits=gemini_get_usage_limits,
        gemini_list_library_capabilities=gemini_list_library_capabilities,
    )


def _register_notebook_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
    *,
    default_source: NotebookSource = "gemini",
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_notebooks", READS_PRIVATE_REMOTE)
    async def gemini_list_notebooks(
        limit: int = 50,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出 Gemini Notebook 项目视图中的笔记本元数据。只读。"""
        client, err = await _prepare_manage_client(
            "gemini_list_notebooks",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        try:
            notebooks, diagnostic = await _fetch_native_notebooks(client, locale)
            page, page_info = paginate_items(notebooks, limit, offset, max_limit=100)
            payload = {
                "ok": True,
                **page_info,
                "items": page,
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                "diagnostic": diagnostic,
                "note": "This is the Gemini Notebook project metadata view; source-picker metadata is available with source=notebooklm.",
            }
            return _json_or_markdown(payload, response_format, lambda: format_native_notebooks_markdown(payload, page))
        except Exception as e:
            return _logged_manage_error("Gemini Notebooks 列表读取失败", "❌ 读取 Gemini Notebooks 失败", e)

    @_tool("gemini_list_notebook_chats", READS_PRIVATE_REMOTE)
    async def gemini_list_notebook_chats(
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """列出某个 Gemini 原生笔记本内的最近对话元数据。"""
        client, err = await _prepare_manage_client(
            "gemini_list_notebook_chats",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
            bind_read_scope=True,
        )
        if err is not None:
            return err

        try:
            notebooks, diagnostic = await _fetch_native_notebooks(client, locale)
            notebook = _find_notebook(notebooks, notebook_id, notebook_title)
            if not notebook:
                available = [item.get("title", "") for item in notebooks if item.get("title")]
                missing_payload: dict[str, Any] = {
                    "ok": False,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook_title,
                    "available_titles": available,
                    "diagnostic": diagnostic,
                }
                return _json_or_markdown(
                    missing_payload,
                    response_format,
                    lambda: f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}",
                )

            items, page_payload = await _fetch_notebook_chats(client, notebook["id"], limit, offset)
            chats_contract = get_contract("notebooks.chats")
            payload = {
                "ok": True,
                "notebook": notebook,
                **page_payload,
                "items": items,
                "source_rpc": chats_contract.rpc_id,
                "observed": chats_contract.observed,
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_notebook_chats_markdown(notebook, payload, items),
            )
        except NotebookChatReadError as e:
            if response_format == "json":
                return _json_response({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": e.status},
                })
            return _text_response(f"❌ Notebook 对话读取未验证: {e.status}")
        except Exception as e:
            logger.error(f"Gemini Notebook 对话读取失败: {e}")
            if response_format == "json":
                return _json_response({
                    "ok": False,
                    "verification_status": "read_back_unverified",
                    "diagnostic": {"parser_status": "read_error"},
                })
            return _text_response(f"❌ 读取 Gemini Notebook 对话失败: {str(e)}")

    @_tool("gemini_notebooks", READS_PRIVATE_REMOTE)
    async def gemini_notebooks(
        action: NotebookAction = "list",
        notebook_id: str = "",
        notebook_title: str = "",
        limit: int = 20,
        offset: int = 0,
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
        source: NotebookSource = default_source,
        query: str = "",
    ) -> list[TextContent]:
        """
        List NotebookLM/Gemini Notebook source metadata, or the legacy Gemini project catalog.

        source=notebooklm returns compact IDs, titles, source counts and pagination.
        Pass returned IDs as notebook_ids when asking Gemini or running a Task.
        source=gemini retains project listing and recent project-chat reads.
        This read-only entrypoint never edits notebook contents or moves chats.
        """
        if source == "notebooklm":
            from ..services.notebooklm import NotebookLMService, NotebookLMServiceDependencies, fetch_typed_notebooks

            result: DomainResult[Any]
            if action != "list":
                result = DomainResult.failure(
                    DomainErrorCode.CAPABILITY_UNAVAILABLE,
                    "Notebook source chats are not the legacy project-chat catalog.",
                )
            else:
                result = await NotebookLMService(
                    NotebookLMServiceDependencies(
                        client_initializer=initialize_client,
                        client_provider=get_gemini_client,
                        fetch_notebooks=fetch_typed_notebooks,
                    )
                ).list_notebooks(query=query, limit=limit, offset=offset)
            text = (
                json.dumps(result.to_dict()["data"], ensure_ascii=False, separators=(",", ":"))
                if result.ok
                else "Notebook metadata could not be verified."
            )
            return domain_text(result, text, use_result_data=True)
        if action == "list":
            return await tool_functions["gemini_list_notebooks"](
                limit=limit,
                offset=offset,
                locale=locale,
                response_format=response_format,
            )
        if action == "chats":
            return await tool_functions["gemini_list_notebook_chats"](
                notebook_id=notebook_id,
                notebook_title=notebook_title,
                limit=limit,
                offset=offset,
                locale=locale,
                response_format=response_format,
            )
        return _text_response(f"❌ 不支持的 notebook action: {action}")

    @_tool("gemini_move_chat_to_notebook", MUTATES_REMOTE)
    async def gemini_move_chat_to_notebook(
        chat_id: str,
        notebook_id: str = "",
        notebook_title: str = "",
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """把已有 Gemini Web 对话移动到 Gemini 原生笔记本。该操作修改远端聊天元数据，但不删除聊天。"""
        clean_chat_id = chat_id.strip()
        if not clean_chat_id:
            return _invalid_arg_response("chat_id 不能为空。", "❌ chat_id 不能为空。")
        if not notebook_id.strip() and not notebook_title.strip():
            return _invalid_arg_response("需要提供 notebook_id 或 notebook_title。", "❌ 需要提供 notebook_id 或 notebook_title。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_move_chat_to_notebook",
            unsupported_rpc_message="❌ 当前客户端不支持 Gemini Notebooks RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await move_chat_to_notebook_service(
                client,
                chat_id=clean_chat_id,
                notebook_id=notebook_id,
                notebook_title=notebook_title,
                locale=locale,
                fetch_notebooks=_fetch_native_notebooks,
                fetch_chats=_fetch_notebook_chats,
                extract_bodies=_extract_rpc_bodies,
                expected_account=owner,
            )
            if not payload.get("notebook"):
                available = payload.get("available_titles", [])
                return _json_or_markdown(
                    payload,
                    response_format,
                    lambda: f"未找到匹配的 Gemini 原生笔记本。可用标题: {', '.join(available)}",
                )
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_move_chat_to_notebook_text(clean_chat_id, payload),
            )
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Gemini Notebook move outcome could not be verified")
            return _text_response("❌ 移动结果未验证；请先检查目标笔记本，不要直接重试。")

    tool_functions.update(
        gemini_notebooks=gemini_notebooks,
        gemini_list_notebooks=gemini_list_notebooks,
        gemini_list_notebook_chats=gemini_list_notebook_chats,
    )


def _register_scheduled_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_scheduled_actions", READS_PRIVATE_REMOTE)
    async def gemini_list_scheduled_actions(
        scope: ScheduledScope = "all",
        limit: int = 20,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """列出 Gemini Web 定时操作页面返回的定时任务条目。只读，不创建/修改/删除任务。"""
        client, err = await _prepare_manage_client(
            "gemini_list_scheduled_actions",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        try:
            entries, diagnostic = await _fetch_scheduled_registry(client, safe_chars)
            if scope == "active":
                entries = [item for item in entries if item.get("enabled") is True]
            elif scope == "inactive":
                entries = [item for item in entries if item.get("enabled") is False]

            page, page_info = paginate_items(entries, limit, offset)
            result = {
                "name": "scheduled_actions_registry",
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                **page_info,
                "diagnostic": diagnostic,
                "items": page,
            }
            payload = {"scope": scope, "count": 1, "results": [result]}
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_scheduled_list_markdown(scope, result, diagnostic),
            )
        except Exception as e:
            return _logged_manage_error("定时操作读取失败", "❌ 读取定时操作失败", e)

    @_tool("gemini_get_scheduled_action", READS_PRIVATE_REMOTE)
    async def gemini_get_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
        max_chars_per_field: int = 500,
    ) -> list[TextContent]:
        """按 id 读取单个 Gemini Web 定时操作。只读，不修改任务状态。"""
        clean_id = action_id.strip()
        if not clean_id:
            return _invalid_arg_response("action_id 不能为空。", "❌ action_id 不能为空。")

        client, err = await _prepare_manage_client(
            "gemini_get_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        safe_chars = min(max(max_chars_per_field, 40), 4000)
        try:
            item, diagnostic = await _fetch_scheduled_task_by_id(client, clean_id, safe_chars)
            payload = {
                "ok": item is not None,
                "id": clean_id,
                "source_rpc": diagnostic["source_rpc"],
                "observed": diagnostic["observed"],
                "diagnostic": diagnostic,
                "item": item,
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_scheduled_get_markdown(clean_id, item, diagnostic),
            )
        except Exception as e:
            return _logged_manage_error("定时操作按 ID 读取失败", "❌ 读取定时操作失败", e)

    @_tool("gemini_create_scheduled_action", MUTATES_REMOTE)
    async def gemini_create_scheduled_action(
        title: str,
        instructions: str,
        hour: int = 9,
        timezone_name: str = "Asia/Shanghai",
        locale: str = "zh-CN",
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        创建 Gemini Web 每日定时操作。

        目前只开放已验证的 daily schedule 契约：每天在指定小时触发。edit/toggle/weekly
        等变体等待稳定 RPC 证据后再开放。
        """
        clean_title = title.strip()
        clean_instructions = instructions.strip()
        clean_timezone = timezone_name.strip()
        clean_locale = locale.strip() or "zh-CN"
        if not clean_title:
            return _text_response("❌ title 不能为空。")
        if not clean_instructions:
            return _text_response("❌ instructions 不能为空。")
        if hour < 0 or hour > 23:
            return _text_response("❌ hour 必须在 0 到 23 之间。")
        if not clean_timezone:
            return _text_response("❌ timezone_name 不能为空。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_create_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await create_daily_action_service(
                client,
                title=clean_title,
                instructions=clean_instructions,
                hour=hour,
                timezone_name=clean_timezone,
                locale=clean_locale,
                max_chars=400,
                fetch_registry=_fetch_scheduled_registry,
                fetch_by_id=_fetch_scheduled_task_by_id,
                extract_bodies=_extract_rpc_bodies,
                parse_create=_parse_scheduled_action_create_body,
                payload_builder=_scheduled_daily_payload,
                expected_account=owner,
            )
            return _json_or_markdown(payload, response_format, lambda: format_scheduled_create_text(payload))
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Scheduled action creation outcome could not be verified")
            return _text_response("❌ 创建结果未验证，请先检查计划列表，不要直接重试。")

    @_tool("gemini_delete_scheduled_action", DESTRUCTIVE_REMOTE)
    async def gemini_delete_scheduled_action(
        action_id: str,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """按 id 删除 Gemini Web 定时操作。不会删除由该定时操作产生的历史对话。"""
        clean_id = action_id.strip()
        if not clean_id:
            return _invalid_arg_response("action_id 不能为空。", "❌ action_id 不能为空。")

        client, owner, err = await _prepare_fenced_manage_client(
            "gemini_delete_scheduled_action",
            unsupported_rpc_message="❌ 当前客户端不支持定时操作 RPC。",
        )
        if err is not None:
            return err

        try:
            payload = await delete_action_service(
                client,
                action_id=clean_id,
                max_chars=400,
                fetch_registry=_fetch_scheduled_registry,
                fetch_by_id=_fetch_scheduled_task_by_id,
                extract_bodies=_extract_rpc_bodies,
                expected_account=owner,
            )
            return _json_or_markdown(payload, response_format, lambda: format_scheduled_delete_text(clean_id, payload))
        except PermissionError:
            return _auth_failure_response()
        except Exception:
            logger.warning("Scheduled action deletion outcome could not be verified")
            return _text_response("❌ 删除结果未验证，请先检查计划状态，不要直接重试。")

    tool_functions.update(
        gemini_list_scheduled_actions=gemini_list_scheduled_actions,
    )


def _register_tool_mode_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_get_tool_mode_status", READ_ONLY_REMOTE)
    async def gemini_get_tool_mode_status(
        limit: int = 50,
        offset: int = 0,
        response_format: ResponseFormat = "markdown",
    ) -> list[TextContent]:
        """
        读取 Gemini Web 工具/模式状态枚举。

        返回 mode_id、available、quota/state 等结构化字段；这些数字枚举来自 Web RPC，
        部分语义尚未稳定命名，因此不会伪装成完整模式 CRUD。
        """
        client, err = await _prepare_manage_client(
            "gemini_get_tool_mode_status",
            unsupported_rpc_message="❌ 当前客户端不支持工具模式状态 RPC。",
        )
        if err is not None:
            return err

        try:
            probe, leading_enabled, entries = await fetch_tool_mode_entries(
                client,
                get_probe_fn=_get_probe,
                execute_rpc_fn=_execute_observed_rpc,
                extract_bodies_fn=_extract_rpc_bodies,
                parse_entry_fn=_parse_tool_mode_entry,
            )
            page, page_info = paginate_items(entries, limit, offset, max_limit=100)
            payload = {
                **page_info,
                "leading_enabled": leading_enabled,
                "items": page,
                "source_rpc": probe["rpcid"],
                "observed": probe["observed"],
                "note": "mode_id semantics are Web-internal and may drift; use this as a read-only availability/status surface.",
            }
            return _json_or_markdown(
                payload,
                response_format,
                lambda: format_tool_modes_markdown(payload, page, leading_enabled),
            )
        except Exception as e:
            return _logged_manage_error("工具模式状态读取失败", "❌ 读取工具模式状态失败", e)

    tool_functions.update(
        gemini_get_tool_mode_status=gemini_get_tool_mode_status,
    )


def _register_model_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str],
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]],
) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_list_models", READS_PRIVATE_REMOTE)
    async def gemini_list_models() -> list[TextContent]:
        """列出所有可用模型及其说明"""
        try:
            client = get_gemini_client()
            await initialize_client()
            models = client.list_models() if hasattr(client, "list_models") else None
        except Exception as e:
            logger.warning(f"运行时模型发现失败: {e}")
            models = None
        return _text_response(format_runtime_models_markdown(models))

    tool_functions.update(
        gemini_list_models=gemini_list_models,
    )


def _register_gem_tools(mcp: MCPServer, enabled_tool_names: set[str]) -> None:
    _tool = _conditional_tool_decorator(mcp, enabled_tool_names)

    @_tool("gemini_manage_gems", DESTRUCTIVE_REMOTE)
    async def gemini_manage_gems(
        action: Literal["list", "create", "update", "delete"],
        gem_id: Optional[str] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        instructions: Optional[str] = None,
    ) -> list[TextContent]:
        """
        管理用户自建 Gemini Gems。list 只返回自建 Gem 元数据，不含预置项或指令正文。
        创建、修改和删除只有独立读回核验后才报告成功。

        参数:
        - action: list, create, update, delete
        - gem_id: 需要时指定 Gem ID
        - name: 创建/更新时 Gem 名称
        - description: 创建/更新时描述
        - instructions: 创建/更新时系统指令
        """
        client, owner, err = await _prepare_fenced_manage_client("gemini_manage_gems")
        if err is not None:
            return err

        try:
            if action == "list":
                gems = await read_custom_gems(client)
                if current_account_key() != owner:
                    raise PermissionError
                if not gems:
                    return _text_response("暂无保存的 Gems。")
                return _text_response(format_gems_list_markdown(_iter_gem_values(gems)))

            if action == "create":
                if not name:
                    return _text_response("❌ 创建 Gem 需要提供名称。")
                payload = await create_gem_service(
                    client,
                    name=name,
                    description=description,
                    instructions=instructions or "",
                    expected_account=owner,
                )
                return _text_response(
                    f"✅ Gem 创建成功！\nID: {payload['id']}\n名称: {name}\n读回校验: {payload['verification_status']}"
                )

            if action == "update":
                if not gem_id:
                    return _text_response("❌ 更新 Gem 需要提供 gem_id。")
                payload = await update_gem_service(
                    client,
                    gem_id=gem_id,
                    name=name,
                    description=description,
                    instructions=instructions,
                    expected_account=owner,
                )
                if payload.get("verification_status") == "target_not_found":
                    return _text_response(
                        "❌ 局部更新 Gem 前需要读取现有 Gem，但未找到该 gem_id。请提供完整 name、instructions 和 description 后重试。"
                    )
                if not payload.get("ok"):
                    missing_fields = payload.get("missing_fields", [])
                    return _text_response(
                        f"❌ 局部更新 Gem 缺少现有字段: {', '.join(missing_fields)}。请显式提供这些字段后重试。"
                    )
                return _text_response(f"✅ Gem {gem_id} 更新成功。读回校验: {payload['verification_status']}")

            if action == "delete":
                if not gem_id:
                    return _text_response("❌ 删除 Gem 需要提供 gem_id。")
                payload = await delete_gem_service(client, gem_id=gem_id, expected_account=owner)
                return _text_response(f"✅ Gem {gem_id} 删除成功。读回校验: {payload['verification_status']}")

            return _text_response("❌ 无效的 action。")

        except ClientRateLimited as e:
            return exception_text(e, logger=logger, operation="gemini_manage_gems")
        except Exception as e:
            if current_account_key() != owner or isinstance(e, PermissionError):
                return _auth_failure_response()
            logger.warning("Gem operation could not be verified: %s", type(e).__name__)
            if action in {"create", "update"} and isinstance(e, APIError):
                return domain_text(
                    DomainResult.failure(
                        DomainErrorCode.CAPABILITY_UNAVAILABLE,
                        (
                            "Custom Gem creation/editing has been migrated to Gemini Skills on this Gemini 4 account. "
                            "Existing Gems remain usable via gem_id; create or edit custom instructions with "
                            "gemini-web-cli skills create."
                        ),
                        suggested_action=(
                            "Use gemini-web-cli skills create to create custom instructions, "
                            "or gemini-web-cli gems list + gemini_ask(gem_id=...) for existing Gems."
                        ),
                    ),
                    "❌ 当前 Gemini 4 账号已将新建/编辑 Gem 迁移至 Gemini Skills；"
                    "已有 Gem 仍可通过 gem_id 调用，新建自定义指令请使用 gemini-web-cli skills create。",
                )
            if isinstance(e, GemMutationNotVerified) or (
                type(e) is ValueError
                and str(e) in {
                    "Gem name must not be empty.",
                    "Gem name must not be blank when provided.",
                    "Gem ID must not be empty.",
                }
            ):
                return _text_response(f"❌ 失败: {str(e)}")
            return _text_response("❌ Gem 操作结果未验证；请先检查列表，不要直接重试。")


def register_history_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None, *, compact: bool = False) -> None:
    """注册历史相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_history_scan_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_read_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_facade_tools(
        mcp,
        enabled_tool_names,
        tool_functions,
        default_response_format="compact" if compact else "markdown",
        default_max_chars_per_turn=800 if compact else 4000,
    )


def register_account_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None) -> None:
    """注册账号相关工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_account_probe_tools(mcp, enabled_tool_names, tool_functions)
    _register_manifest_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_inventory_tools(mcp, enabled_tool_names, tool_functions)
    _register_tool_mode_tools(mcp, enabled_tool_names, tool_functions)
    _register_model_tools(mcp, enabled_tool_names, tool_functions)
    # The account facade delegates to these read-only handlers even when their
    # standalone tool groups are not exposed. Register implementation closures
    # without publishing any additional tools or mutation capabilities.
    _register_notebook_tools(mcp, set(), tool_functions)
    _register_scheduled_tools(mcp, set(), tool_functions)


def register_scheduled_tools(mcp: MCPServer, enabled_tool_names: set[str] | None = None) -> None:
    """注册定时任务工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_scheduled_tools(mcp, enabled_tool_names, tool_functions)


def register_notebook_tools(
    mcp: MCPServer,
    enabled_tool_names: set[str] | None = None,
    *,
    default_source: NotebookSource = "gemini",
) -> None:
    """注册笔记本工具（按需加载）。"""
    if enabled_tool_names is None:
        enabled_tool_names = set()
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list[TextContent]]]] = {}
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions, default_source=default_source)


def register_manage_tools(mcp: MCPServer, layers: list[str] | set[str] | tuple[str, ...] | None = None):
    enabled_tool_names = resolve_manage_tool_names(layers)
    tool_functions: dict[str, Callable[..., Coroutine[Any, Any, list["TextContent"]]]] = {}

    _register_cleanup_tools(mcp, enabled_tool_names)
    _register_history_scan_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_read_tools(mcp, enabled_tool_names, tool_functions)
    _register_history_facade_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_probe_tools(mcp, enabled_tool_names, tool_functions)
    _register_manifest_tools(mcp, enabled_tool_names, tool_functions)
    _register_account_inventory_tools(mcp, enabled_tool_names, tool_functions)
    _register_notebook_tools(mcp, enabled_tool_names, tool_functions)
    _register_scheduled_tools(mcp, enabled_tool_names, tool_functions)
    _register_tool_mode_tools(mcp, enabled_tool_names, tool_functions)
    _register_model_tools(mcp, enabled_tool_names, tool_functions)
    _register_gem_tools(mcp, enabled_tool_names)
