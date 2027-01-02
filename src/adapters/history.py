"""Compact history presentation with the original typed state preserved."""

from copy import deepcopy
import json

from .mcp_sdk import TextContent
from gemini_web_core.services.history import compact_history_payload


def compact_history_content(action: str, content: list[TextContent]) -> list[TextContent]:
    if not content:
        return content
    first = content[0]
    meta = deepcopy(first.meta or {})
    result = meta.get("domain_result")
    if not isinstance(result, dict) or result.get("ok") is not True or not isinstance(result.get("data"), dict):
        return content
    original = result["data"]
    payload = compact_history_payload(action, deepcopy(original))
    for key in ("total_count_is_exact", "turn_read"):
        if key in original:
            payload[key] = deepcopy(original[key])
    diagnostic = original.get("diagnostic")
    if isinstance(diagnostic, dict) and isinstance(payload.get("coverage"), dict):
        for key in ("coverage_complete", "coverage_scope", "metadata_conflict_count", "remote_more_unreachable",
                    "turn_scan", "snippet_projection_unverified_count"):
            if key in diagnostic:
                payload["coverage"][key] = deepcopy(diagnostic[key])
    items_key = "matches" if action == "search" else "items"
    if action in {"list", "search"} and isinstance(payload.get(items_key), list) and isinstance(original.get(items_key), list):
        # Bind extra observations by exact ID, not a position in a potentially
        # different compact projection. Never share mutable source records.
        by_id = {item["id"]: item for item in original[items_key] if isinstance(item, dict) and isinstance(item.get("id"), str)}
        for compact in payload[items_key]:
            if not isinstance(compact, dict) or not isinstance(compact.get("id"), str):
                continue
            full = by_id.get(compact["id"], {})
            for key in ("metadata_conflicts", "title_observed", "metadata_kind"):
                if key in full:
                    compact[key] = deepcopy(full[key])
    meta["domain_result"] = {**result, "data": payload}
    return [first.model_copy(update={"text": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                                     "meta": meta}), *content[1:]]
