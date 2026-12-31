"""Compact history presentation with the original typed state preserved."""

import json

from .mcp_sdk import TextContent
from gemini_web_core.services.history import compact_history_payload


def compact_history_content(action: str, content: list[TextContent]) -> list[TextContent]:
    if not content:
        return content
    first = content[0]
    meta = dict(first.meta or {})
    result = meta.get("domain_result")
    if not isinstance(result, dict) or result.get("ok") is not True or not isinstance(result.get("data"), dict):
        return content
    original = result["data"]
    payload = compact_history_payload(action, original)
    if "total_count_is_exact" in original:
        payload["total_count_is_exact"] = original["total_count_is_exact"]
    diagnostic = original.get("diagnostic")
    if isinstance(diagnostic, dict) and isinstance(payload.get("coverage"), dict):
        for key in ("coverage_complete", "coverage_scope", "metadata_conflict_count", "remote_more_unreachable", "turn_scan"):
            if key in diagnostic:
                payload["coverage"][key] = diagnostic[key]
    items_key = "matches" if action == "search" else "items"
    if isinstance(payload.get(items_key), list) and isinstance(original.get(items_key), list):
        for compact, full in zip(payload[items_key], original[items_key]):
            if isinstance(compact, dict) and isinstance(full, dict) and full.get("metadata_conflicts"):
                compact["metadata_conflicts"] = full["metadata_conflicts"]
    meta["domain_result"] = {**result, "data": payload}
    return [first.model_copy(update={"text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                                     "meta": meta}), *content[1:]]
