"""History scan helpers and registration for manage_history."""

from __future__ import annotations

import logging
from typing import Any

from gemini_web_core.infrastructure.rpc_contracts import (
    RawRPCData as _RawRPCData,
    get_contract,
)
from gemini_web_core.services.history import (
    clamp_int,
)
from ..services.notebooks import (
    fetch_notebook_chats as fetch_notebook_chats_service,
)
from .manage_common import _m

logger = logging.getLogger(__name__)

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

async def _fetch_conversation_metadata_source(
    client,
    source_name: str,
    filter_payload: list[Any],
    max_items: int,
    page_size: int = 100,
    max_pages: int = 50,
) -> dict[str, Any]:
    contract = get_contract("history.page")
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
            [_RawRPCData(contract.rpc_id, _m()._conversation_history_payload(filter_payload, safe_page_size, next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = _m()._extract_rpc_bodies(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = body[2] if isinstance(body, list) and len(body) > 2 and isinstance(body[2], list) else []
        parsed_entries = [_m()._parse_conversation_metadata(item) for item in raw_entries]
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
        pages.append(
            {
                "page": page_index + 1,
                "raw_count": len(raw_entries),
                "new_unique_count": new_unique_count,
                "unique_so_far": len(items),
                "next_page_token_present": bool(next_page_token),
                "response_length": len(response_text),
                "first_id": parsed_entries[0].get("id") if parsed_entries else "",
                "last_id": parsed_entries[-1].get("id") if parsed_entries else "",
                "last_title": parsed_entries[-1].get("title") if parsed_entries else "",
            }
        )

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

    return {
        "name": source_name,
        "rpcid": contract.rpc_id,
        "filter_payload": filter_payload,
        "items": items,
        "diagnostic": {
            "source_rpc": contract.rpc_id,
            "contract_key": contract.key,
            "observed": contract.observed,
            "filter_name": source_name,
            "filter_payload": filter_payload,
            "page_size": safe_page_size,
            "max_pages": safe_max_pages,
            "max_items": safe_max_items,
            "page_count": len(pages),
            "fetched_count": len(items),
            "response_length": response_length,
            "next_page_token_present": bool(next_page_token),
            "stopped_reason": stopped_reason,
            "pages": pages,
        },
    }


async def _collect_notebook_chat_sources(
    client: object,
    safe_max_items: int,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """Fetch every native notebook's chat list as extra deep-scan sources."""
    summary: list[dict[str, Any]] = []
    diagnostic: dict[str, Any] | None = None
    source_blocks: list[dict[str, Any]] = []
    notebooks, diagnostic = await _m()._fetch_native_notebooks(client)
    for notebook in notebooks:
        notebook_id = notebook.get("id", "")
        if not notebook_id:
            continue
        notebook_items: list[dict[str, Any]] = []
        notebook_pages: list[dict[str, Any]] = []
        next_offset = 0
        while len(notebook_items) < safe_max_items:
            batch_limit = min(100, safe_max_items - len(notebook_items))
            page_items, page_payload = await _m()._fetch_notebook_chats(client, notebook_id, batch_limit, next_offset)
            source_name = f"notebook:{notebook.get('title') or notebook_id}"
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
                "name": f"notebook:{notebook.get('title') or notebook_id}",
                "rpcid": get_contract("notebooks.chats").rpc_id,
                "items": notebook_items,
                "diagnostic": {
                    "source_rpc": get_contract("notebooks.chats").rpc_id,
                    "observed": get_contract("notebooks.chats").observed,
                    "notebook_id": notebook_id,
                    "notebook_title": notebook.get("title", ""),
                    "fetched_count": len(notebook_items),
                    "pages": notebook_pages,
                },
            }
        )
    return summary, diagnostic, source_blocks


def _summarize_scan_sources(source_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    source_diagnostics = [
        {
            "name": block.get("name"),
            "rpcid": block.get("rpcid"),
            "fetched_count": len(block.get("items", [])),
            "diagnostic": block.get("diagnostic", {}),
        }
        for block in source_blocks
    ]
    coverage_warnings = []
    for block in source_diagnostics:
        stopped_reason = block.get("diagnostic", {}).get("stopped_reason")
        if stopped_reason in {"max_items", "max_pages"}:
            coverage_warnings.append(
                {
                    "source": block.get("name"),
                    "stopped_reason": stopped_reason,
                    "message": "This source may have more remote items than this scan fetched.",
                }
            )
    return source_diagnostics, coverage_warnings


def _format_scan_history_markdown(payload: dict[str, Any], page: list[dict[str, Any]]) -> str:
    lines = [
        "## Gemini 历史对话深度扫描",
        f"合并唯一对话: {payload['total_count']}；当前 offset={payload['offset']} count={payload['count']}",
        "",
        "### 来源计数",
    ]
    for name, count in payload["source_counts"].items():
        lines.append(f"- {name}: {count}")
    if payload["coverage_warnings"]:
        lines.extend(["", "### 覆盖警告"])
        for warning in payload["coverage_warnings"]:
            lines.append(f"- {warning['source']}: {warning['stopped_reason']}")
    lines.extend(["", "### 当前页"])
    for idx, item in enumerate(page, payload["offset"] + 1):
        pin = " 📌" if item.get("is_pinned") else ""
        time_text = f" · {item['time']}" if item.get("time") else ""
        sources = ", ".join(item.get("sources", []))
        lines.append(f"{idx}. {item.get('title') or '(untitled)'}{pin} (ID: {item.get('id', '')}){time_text}")
        if sources:
            lines.append(f"   sources: {sources}")
        if item.get("project_id"):
            lines.append(f"   project_id: {item['project_id']}")
    if payload["has_more"]:
        lines.append(f"\n下一页: offset={payload['next_offset']}")
    return "\n".join(lines)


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


def _merge_conversation_source_items(source_blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    by_id: dict[str, dict[str, Any]] = {}
    sources_by_id: dict[str, set[str]] = {}
    for block in source_blocks:
        source_name = str(block.get("name") or block.get("notebook_title") or block.get("source") or "unknown")
        for item in block.get("items", []):
            item_id = item.get("id")
            if not item_id:
                continue
            sources_set = sources_by_id.setdefault(item_id, set())
            sources_set.add(source_name)
            if item_id not in by_id:
                merged_item = dict(item)
                by_id[item_id] = merged_item
                continue

            existing = by_id[item_id]
            if not existing.get("project_id") and item.get("project_id"):
                existing["project_id"] = item["project_id"]
            if not existing.get("bot_id") and item.get("bot_id"):
                existing["bot_id"] = item["bot_id"]
            if not existing.get("time") and item.get("time"):
                existing["time"] = item["time"]
                existing["timestamp"] = item.get("timestamp")

    # Materialize ordered source lists for the public output shape.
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
    safe_page_size = clamp_int(page_size, default=100, minimum=1, maximum=100)
    safe_max_pages = clamp_int(max_pages, default=50, minimum=1, maximum=200)
    safe_max_items = clamp_int(max_items, default=5000, minimum=1, maximum=10000)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    next_page_token: str | None = None
    pages: list[dict[str, Any]] = []
    response_length = 0
    stopped_reason = "max_pages"

    for page_index in range(safe_max_pages):
        response = await client._batch_execute(
            [_RawRPCData(contract.rpc_id, contract.build_payload(page_size=safe_page_size, next_page_token=next_page_token))],
            source_path=contract.source_path,
            close_on_error=False,
        )
        response_text = getattr(response, "text", "") or ""
        response_length += len(response_text)
        bodies = _m()._extract_rpc_bodies(response_text, contract.rpc_id)
        body = bodies[0] if bodies else []
        raw_entries = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else []
        parsed_entries = [_m()._parse_remy_goal_entry(item) for item in raw_entries]
        new_unique_count = 0
        for item in parsed_entries:
            item_id = item.get("id")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            item["history_source"] = "remy_goals"
            items.append(item)
            new_unique_count += 1
            if len(items) >= safe_max_items:
                break

        next_page_token = body[1] if isinstance(body, list) and len(body) > 1 and isinstance(body[1], str) else None
        pages.append(
            {
                "page": page_index + 1,
                "raw_count": len(raw_entries),
                "new_unique_count": new_unique_count,
                "unique_so_far": len(items),
                "next_page_token_present": bool(next_page_token),
                "response_length": len(response_text),
            }
        )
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

    return {
        "name": "remy_goals",
        "rpcid": contract.rpc_id,
        "items": items,
        "diagnostic": {
            "source_rpc": contract.rpc_id,
            "contract_key": contract.key,
            "observed": contract.observed,
            "page_size": safe_page_size,
            "max_pages": safe_max_pages,
            "max_items": safe_max_items,
            "page_count": len(pages),
            "fetched_count": len(items),
            "response_length": response_length,
            "next_page_token_present": bool(next_page_token),
            "stopped_reason": stopped_reason,
            "pages": pages,
        },
    }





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
    return str(_m()._conversation_history_payload([pinned, None, True], page_size, next_page_token))




def _register_history_scan_tools(*args, **kwargs):
    return None
